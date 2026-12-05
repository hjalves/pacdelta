"""pacdelta-client: update pacman sync databases by downloading only changed buckets."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
import time
from compression import zstd
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import __version__
from .db import (
    UnsupportedDatabase,
    assemble_tar,
    content_id,
    gzip_compress,
    gzip_decompress,
    make_buckets,
    sha256,
    split_tar,
)
from .manifest import (
    FormatError,
    Index,
    Manifest,
    decode_hot,
    dict_path,
    hot_path,
    manifest_path,
    object_path,
    patch_path,
)
from .patch import PatchError, apply_patch, normalize, read_header

DEFAULT_SERVER = "https://delta.archpkg.org"
DEFAULT_DBPATH = Path("/var/lib/pacman/sync")
DEFAULT_CACHE = Path("/var/cache/pacdelta")
MIRRORLIST = Path("/etc/pacman.d/mirrorlist")
ARCH = "x86_64"
USER_AGENT = f"pacdelta-client/{__version__}"
PARALLEL = 32


class FetchError(RuntimeError):
    pass


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def human(n: float) -> str:
    for unit in ("B", "KiB", "MiB"):
        if n < 1024 or unit == "MiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    raise AssertionError


# --- HTTP via curl -----------------------------------------------------------
#
# curl (a pacman dependency) is used for all transfers: it multiplexes many
# requests over one HTTP/2 connection, which matters a lot on high-latency
# links, and it honours the usual proxy settings.


def _curl(args: list[str], stdin: bytes | None = None) -> bytes:
    cmd = ["curl", "--fail", "--silent", "--show-error", "--location", "--retry", "2", "-A", USER_AGENT, *args]
    result = subprocess.run(cmd, input=stdin, capture_output=True)
    if result.returncode != 0:
        raise FetchError(result.stderr.decode(errors="replace").strip() or f"curl exit {result.returncode}")
    return result.stdout


def fetch(url: str) -> bytes:
    return _curl(["--compressed", url])


def fetch_many(items: list[tuple[str, Path]]) -> None:
    """Download many URLs to files in parallel (multiplexed over HTTP/2 when possible)."""
    if not items:
        return

    def quote(s: str) -> str:
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'

    config = "".join(f"url = {quote(url)}\noutput = {quote(str(path))}\n" for url, path in items)
    _curl(["--parallel", "--parallel-max", str(PARALLEL), "--config", "-"], stdin=config.encode())


def fetch_to_file(url: str, path: Path) -> None:
    # --remote-time keeps the server's Last-Modified, which pacman relies on.
    _curl(["--remote-time", "--output", str(path), url])


# --- helpers -----------------------------------------------------------------


def first_mirror(mirrorlist: Path = MIRRORLIST) -> str | None:
    try:
        text = mirrorlist.read_text()
    except OSError:
        return None
    for line in text.splitlines():
        m = re.match(r"\s*Server\s*=\s*(\S+)", line)
        if m:
            return m.group(1)
    return None


@contextmanager
def pacman_lock(dbpath: Path):
    """Hold pacman's database lock while replacing sync databases."""
    lock = dbpath.parent / "db.lck"
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        raise SystemExit(f"error: {lock} exists; is pacman running? (remove it if not)")
    os.close(fd)
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def write_db(path: Path, data: bytes, mtime: int | None) -> None:
    tmp = path.with_name(f".{path.name}.pacdelta")
    tmp.write_bytes(data)
    os.chmod(tmp, 0o644)
    if mtime is not None:
        os.utime(tmp, (mtime, mtime))
    os.replace(tmp, path)


@dataclass
class Result:
    repo: str
    status: str  # "current", "patch", "delta", "mirror"
    downloaded: int = 0
    requests: int = 0
    size: int = 0


class Client:
    def __init__(self, server: str, dbpath: Path, mirror: str | None, cache: Path = DEFAULT_CACHE):
        self.server = server.rstrip("/")
        self.dbpath = dbpath
        self.mirror = mirror
        self.cache = cache
        self._local_buckets: dict[tuple, dict[str, bytes]] = {}

    def url(self, path: str) -> str:
        return f"{self.server}/{path}"

    def fetch_index(self) -> tuple[Index, int]:
        data = fetch(self.url("index.json"))
        index = Index.from_bytes(data)
        if index.arch != ARCH:
            raise FormatError(f"server publishes {index.arch}, expected {ARCH}")
        return index, len(data)

    def local_sha256(self, repo: str) -> str | None:
        try:
            return sha256((self.dbpath / f"{repo}.db").read_bytes())
        except FileNotFoundError:
            return None

    def try_patch(self, repo: str, target: str) -> Result | None:
        """Update with a single patch from our exact version, if the server has one."""
        local = (self.dbpath / f"{repo}.db").read_bytes()
        try:
            data = fetch(self.url(patch_path(repo, sha256(local), target)))
        except FetchError:
            return None  # no patch for our version (e.g. too old): use the buckets
        try:
            header, frame = read_header(data)
            if header.from_sha256 != sha256(local) or header.to_sha256 != target:
                raise PatchError("patch is for other versions")
            db = gzip_compress(apply_patch(normalize(gzip_decompress(local)), header, frame), header.gzip_level)
            if len(db) != header.to_size or sha256(db) != target:
                raise PatchError("patched database does not match the official checksum")
        except (PatchError, OSError, EOFError) as e:
            log(f"{repo}: patch failed ({e}), using buckets")
            return None
        write_db(self.dbpath / f"{repo}.db", db, header.last_modified)
        return Result(repo, "patch", len(data), 1, len(db))

    def cached(self, path: str) -> tuple[bytes, int]:
        """Fetch an immutable file through the local cache. Returns (data, bytes downloaded)."""
        local = self.cache / path
        if local.exists():
            try:
                os.utime(local)  # mark as recently used, see prune_cache
            except OSError:
                pass
            return local.read_bytes(), 0
        data = fetch(self.url(path))
        try:
            local.parent.mkdir(parents=True, exist_ok=True)
            tmp = local.with_name(f".{local.name}.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, local)
        except OSError as e:
            log(f"warning: cannot write cache {local}: {e}")
        return data, len(data)

    def prune_cache(self, keep: int = 3) -> None:
        """Remove all but the `keep` most recently used dictionaries and hot lists."""
        for sub in ("dicts", "hot"):
            files = sorted((self.cache / sub).glob("[!.]*"), key=lambda p: p.stat().st_mtime, reverse=True)
            for path in files[keep:]:
                path.unlink(missing_ok=True)

    def local_buckets(self, manifest: Manifest, hot: frozenset[bytes]) -> dict[str, bytes]:
        """Buckets we already have, taken from every local sync database."""
        key = (manifest.cut_below, manifest.families, manifest.hot)
        if key not in self._local_buckets:
            chunking = manifest.chunking(hot)
            found: dict[str, bytes] = {}
            for path in sorted(self.dbpath.glob("*.db")):
                try:
                    split = split_tar(gzip_decompress(path.read_bytes()))
                except (UnsupportedDatabase, OSError, EOFError):
                    continue
                for bucket in make_buckets(split.packages, chunking):
                    found[content_id(bucket)] = bucket
            self._local_buckets[key] = found
        return self._local_buckets[key]

    def build(self, manifest_id: str) -> tuple[bytes, Manifest, int, int]:
        """Rebuild a database from its manifest. Returns (db, manifest, bytes, requests)."""
        data = fetch(self.url(manifest_path(manifest_id)))
        manifest = Manifest.from_compressed(manifest_id, data)
        downloaded, requests = len(data), 1

        raw_dict, n = self.cached(dict_path(manifest.zstd_dict))
        downloaded, requests = downloaded + n, requests + (n > 0)
        if content_id(raw_dict) != manifest.zstd_dict:
            (self.cache / dict_path(manifest.zstd_dict)).unlink(missing_ok=True)
            raise FormatError("dictionary checksum mismatch")
        zdict = zstd.ZstdDict(raw_dict)
        hot: frozenset[bytes] = frozenset()
        if manifest.hot:
            raw_hot, n = self.cached(hot_path(manifest.hot))
            downloaded, requests = downloaded + n, requests + (n > 0)
            try:
                hot = decode_hot(manifest.hot, raw_hot)
            except FormatError:
                (self.cache / hot_path(manifest.hot)).unlink(missing_ok=True)
                raise

        have = self.local_buckets(manifest, hot)
        missing = sorted({i for i in manifest.objects if i not in have})
        buckets = dict(have)
        with tempfile.TemporaryDirectory(prefix="pacdelta-") as tmp:
            files = [(self.url(object_path(manifest.zstd_dict, i)), Path(tmp) / f"{i}.zst") for i in missing]
            fetch_many(files)
            for object_id, (_, path) in zip(missing, files):
                compressed = path.read_bytes()
                downloaded += len(compressed)
                try:
                    bucket = zstd.decompress(compressed, zstd_dict=zdict)
                except zstd.ZstdError as e:
                    raise FormatError(f"object {object_id} is corrupt: {e}") from e
                if content_id(bucket) != object_id:
                    raise FormatError(f"object {object_id} is corrupt")
                buckets[object_id] = bucket
        requests += len(missing)

        tar = assemble_tar((buckets[i] for i in manifest.objects), bytes.fromhex(manifest.owner), manifest.tar_size)
        db = gzip_compress(tar, manifest.gzip_level)
        if len(db) != manifest.size or sha256(db) != manifest.sha256:
            raise UnsupportedDatabase("rebuilt database does not match the official checksum")
        return db, manifest, downloaded, requests

    def from_mirror(self, repo: str) -> Result:
        if not self.mirror:
            raise SystemExit(f"error: {repo}: cannot build delta and no mirror configured (use --mirror)")
        url = self.mirror.replace("$repo", repo).replace("$arch", ARCH).rstrip("/") + f"/{repo}.db"
        path = self.dbpath / f"{repo}.db"
        tmp = path.with_name(f".{path.name}.pacdelta")
        fetch_to_file(url, tmp)
        os.chmod(tmp, 0o644)
        size = tmp.stat().st_size
        os.replace(tmp, path)
        return Result(repo, "mirror", size, 1, size)

    def sync_repo(self, repo: str, index: Index) -> Result:
        state = index.repos[repo]
        if self.local_sha256(repo) == state.sha256:
            return Result(repo, "current", size=state.size)
        if state.manifest is None or not (self.dbpath / f"{repo}.db").exists():
            # Nothing to build on (or the server could not split this snapshot):
            # one request for the full file is cheaper than every bucket.
            return self.from_mirror(repo)
        patched = self.try_patch(repo, state.sha256)
        if patched is not None:
            return patched
        try:
            db, manifest, downloaded, requests = self.build(state.manifest)
        except (UnsupportedDatabase, FormatError, FetchError) as e:
            log(f"{repo}: delta failed ({e}), falling back to the mirror")
            return self.from_mirror(repo)
        write_db(self.dbpath / f"{repo}.db", db, manifest.last_modified)
        return Result(repo, "delta", downloaded, requests + 1, len(db))  # + the missing patch


def select_repos(index: Index, dbpath: Path, requested: list[str] | None) -> list[str]:
    if requested:
        unknown = [r for r in requested if r not in index.repos]
        if unknown:
            raise SystemExit(f"error: server does not publish: {', '.join(unknown)}")
        return requested
    repos = [r for r in sorted(index.repos) if (dbpath / f"{r}.db").exists()]
    if not repos:
        raise SystemExit(f"error: no published repository found in {dbpath}; use --repo")
    return repos


def cmd_sync(args) -> int:
    start = time.monotonic()
    client = Client(args.server, args.dbpath, args.mirror or first_mirror(), args.cache)
    index, index_size = client.fetch_index()
    repos = select_repos(index, args.dbpath, args.repo)
    total, requests = index_size, 1
    with pacman_lock(args.dbpath):
        for repo in repos:
            r = client.sync_repo(repo, index)
            total += r.downloaded
            requests += r.requests
            if r.status == "current":
                print(f" {repo} is up to date")
            else:
                via = {"patch": "patch", "delta": "buckets", "mirror": "mirror"}[r.status]
                print(f" {repo}: {human(r.downloaded)} via {via} ({r.requests} requests), db {human(r.size)}")
    client.prune_cache()
    log(f"total {human(total)} in {requests} requests, {time.monotonic() - start:.1f}s")
    return 0


def cmd_check(args) -> int:
    client = Client(args.server, args.dbpath, None)
    index, _ = client.fetch_index()
    repos = select_repos(index, args.dbpath, args.repo)
    outdated = [r for r in repos if client.local_sha256(r) != index.repos[r].sha256]
    for repo in repos:
        print(f" {repo}: {'update available' if repo in outdated else 'up to date'}")
    return 0 if outdated else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pacdelta-client", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name, func, help_ in (
        ("sync", cmd_sync, "update sync databases (like pacman -Sy)"),
        ("check", cmd_check, "only report which databases are outdated (exit 0 if any, 1 if none)"),
    ):
        p = sub.add_parser(name, help=help_)
        p.add_argument(
            "--server",
            default=os.environ.get("PACDELTA_SERVER", DEFAULT_SERVER),
            help="pacdelta server base URL (default: $PACDELTA_SERVER or %(default)s)",
        )
        p.add_argument("--dbpath", type=Path, default=DEFAULT_DBPATH, help="sync database directory (default: %(default)s)")
        p.add_argument("--repo", action="append", help="repository to update (repeatable; default: all present locally)")
        if name == "sync":
            p.add_argument("--mirror", help="fallback mirror URL with $repo/$arch (default: first Server in the mirrorlist)")
            p.add_argument("--cache", type=Path, default=DEFAULT_CACHE, help="cache for dictionaries (default: %(default)s)")
        p.set_defaults(func=func)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (FetchError, FormatError) as e:
        log(f"error: {e}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
