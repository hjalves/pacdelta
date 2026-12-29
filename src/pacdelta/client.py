"""pacdelta: update pacman sync databases by downloading only changed buckets."""

from __future__ import annotations

import argparse
import bisect
import datetime
import email.utils
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from compression import zstd
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

from . import __version__, diff
from .db import (
    EmptyDatabase,
    UnsupportedDatabase,
    assemble_tar,
    content_id,
    gzip_compress,
    gzip_decompress,
    make_buckets,
    parse_bucket,
    sha256,
    split_tar,
)
from .manifest import (
    FormatError,
    HistoryMonth,
    Index,
    Manifest,
    Version,
    decode_hot,
    dict_path,
    history_month_path,
    history_path,
    hot_path,
    manifest_path,
    object_path,
    patch_path,
)
from .patch import PatchError, apply_patch, normalize, read_header

DEFAULT_SERVER = "https://delta.archpkg.org"
DEFAULT_DBPATH = Path("/var/lib/pacman/sync")


def default_cache() -> Path:
    """/var/cache/pacdelta for root; the user's cache directory otherwise."""
    if os.geteuid() == 0:
        return Path("/var/cache/pacdelta")
    xdg = os.environ.get("XDG_CACHE_HOME")
    return (Path(xdg) if xdg else Path.home() / ".cache") / "pacdelta"


def default_seeds() -> list[Path]:
    """Other sync databases that we may reuse (see Client.sync_repo).

    These are checkupdates(8)'s copies (with sudo, also the one of the user who
    invoked it, which a previous `pacdelta-checkupdates` probably refreshed)
    and the system databases. They are only read: a copy is used as is only
    if its checksum is the one the server publishes.
    """
    seeds = []
    if os.environ.get("CHECKUPDATES_DB"):
        seeds.append(Path(os.environ["CHECKUPDATES_DB"]) / "sync")
    tmp = os.environ.get("TMPDIR") or "/tmp"
    for uid in (os.environ.get("SUDO_UID"), str(os.getuid())):
        if uid and uid.isdigit():
            seeds.append(Path(tmp) / f"checkup-db-{uid}" / "sync")
    seeds.append(DEFAULT_DBPATH)  # when syncing checkupdates' copy, the system databases
    return list(dict.fromkeys(seeds))


def read_regular(path: Path) -> bytes | None:
    """Read a regular file, refusing symlinks (seed directories can live in /tmp)."""
    try:
        if path.is_symlink() or not path.is_file():
            return None
        return path.read_bytes()
    except OSError:
        return None


MIRRORLIST = Path("/etc/pacman.d/mirrorlist")
ARCH = "x86_64"
USER_AGENT = f"pacdelta-client/{__version__}"
PARALLEL = 32  # transfers multiplexed over one HTTP/2 connection
CONNECT_TIMEOUT = 10  # seconds; a lost SYN otherwise stalls a transfer for ~2 minutes
PARALLEL_HTTP1 = 6  # connections to an HTTP/1.1 server (measured: 6-8 is best, 12 gets resets)


class FetchError(RuntimeError):
    pass


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def last_line(e: Exception) -> str:
    """The last line of an error message (curl also reports its retries)."""
    return (str(e).splitlines() or [type(e).__name__])[-1]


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


def _run_curl(args: list[str], stdin: bytes | None = None) -> subprocess.CompletedProcess:
    cmd = [
        "curl", "--fail", "--silent", "--show-error", "--location",
        "--connect-timeout", str(CONNECT_TIMEOUT), "--retry", "2", "-A", USER_AGENT, *args,
    ]  # fmt: skip
    result = subprocess.run(cmd, check=False, input=stdin, capture_output=True)
    if result.returncode != 0:
        raise FetchError(result.stderr.decode(errors="replace").strip() or f"curl exit {result.returncode}")
    return result


def _curl(args: list[str], stdin: bytes | None = None) -> bytes:
    return _run_curl(args, stdin).stdout


def fetch(url: str) -> bytes:
    return _curl(["--compressed", url])


def fetch_versioned(url: str) -> tuple[bytes, str]:
    """Like fetch(), also returning the HTTP version the server spoke ("2", "1.1", ...)."""
    result = _run_curl(["--compressed", "--write-out", "%{stderr}%{http_version}", url])
    return result.stdout, result.stderr.decode(errors="replace").strip()


def fetch_many(items: list[tuple[str, Path]], http2: bool = True) -> None:
    """Download many URLs to files in parallel.

    Over HTTP/2 they are multiplexed over one connection. Over HTTP/1.1, curl
    --parallel would wait for that and end up nearly sequential, so a few
    connections are opened right away instead (more get reset by some proxies).
    """
    if not items:
        return

    def quote(s: str) -> str:
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'

    config = "".join(f"url = {quote(url)}\noutput = {quote(str(path))}\n" for url, path in items)
    if http2:
        flags = ["--parallel", "--parallel-max", str(PARALLEL)]
    else:
        flags = ["--parallel", "--parallel-immediate", "--parallel-max", str(PARALLEL_HTTP1)]
    # Objects always exist, so any error (a reset connection, a TLS failure, a
    # connect timeout) is worth retrying instead of losing the whole delta.
    retry = ["--connect-timeout", "5", "--retry", "3", "--retry-all-errors", "--retry-delay", "1"]
    _curl([*flags, *retry, "--config", "-"], stdin=config.encode())
    missing = [url for url, path in items if not path.exists()]
    if missing:
        raise FetchError(f"{len(missing)} downloads failed, e.g. {missing[0]}")


def fetch_to_file(url: str, path: Path) -> None:
    # --remote-time keeps the server's Last-Modified, which pacman relies on.
    _curl(["--remote-time", "--output", str(path), url])


def last_modified(url: str) -> int:
    """The modification time of a file on a mirror (Last-Modified, or the mtime of a file:// URL)."""
    parts = urlsplit(url)
    if parts.scheme == "file":
        try:
            return int(os.stat(unquote(parts.path)).st_mtime)
        except OSError as e:
            raise FetchError(f"{url}: {e.strerror}") from None
    result = _run_curl(["--head", "--output", os.devnull, "--write-out", "%header{last-modified}", url])
    text = result.stdout.decode(errors="replace").strip()
    try:
        return int(email.utils.parsedate_to_datetime(text).timestamp())
    except TypeError, ValueError:
        raise FetchError(f"{url}: no valid Last-Modified header ({text!r})") from None


# --- helpers -----------------------------------------------------------------


def mirrorlist_servers(mirrorlist: Path | None = None) -> list[str]:
    """The Server lines of the mirrorlist, in order (URLs with $repo and $arch)."""
    try:
        text = (mirrorlist or MIRRORLIST).read_text()
    except OSError:
        return []
    return [m.group(1) for line in text.splitlines() if (m := re.match(r"\s*Server\s*=\s*(\S+)", line))]


def repo_servers(repo: str) -> list[str]:
    """The servers pacman uses for a repository, in order.

    pacman-conf knows about per-repository Server lines and Include files; the
    mirrorlist is only read directly when pacman-conf is not available.
    """
    if not shutil.which("pacman-conf"):
        return mirrorlist_servers()
    result = subprocess.run(["pacman-conf", "--repo", repo, "Server"], check=False, capture_output=True, text=True)
    return result.stdout.split() if result.returncode == 0 else []


def mirror_db_url(mirror: str, repo: str) -> str:
    return mirror.replace("$repo", repo).replace("$arch", ARCH).rstrip("/") + f"/{repo}.db"


@contextmanager
def pacman_lock(dbpath: Path):
    """Hold pacman's database lock while replacing sync databases."""
    lock = dbpath.parent / "db.lck"
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        raise SystemExit(f"error: {lock} exists; is pacman running? (remove it if not)") from None
    except PermissionError:
        raise SystemExit(cannot_write(dbpath)) from None
    os.close(fd)
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def cannot_write(dbpath: Path) -> str:
    return (
        f"error: no permission to update {dbpath}\n"
        f"Run it as root (sudo pacdelta sync), or use --dbpath with a directory you own."
    )


def check_writable(dbpath: Path) -> None:
    """Fail before downloading anything if we can't replace the databases or take the lock."""
    if not dbpath.is_dir():
        raise SystemExit(f"error: {dbpath} is not a directory")
    if not (os.access(dbpath, os.W_OK) and os.access(dbpath.parent, os.W_OK)):
        raise SystemExit(cannot_write(dbpath))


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
    status: str  # "current", "seeded", "patch", "delta", "mirror", "unreachable"
    downloaded: int = 0
    requests: int = 0
    size: int = 0
    note: str = ""  # why: shown to the user


@dataclass
class Target:
    """The version of a repository database to update to."""

    sha256: str
    manifest: str | None
    time: int | None = None  # None: the server's current version, whose time comes with it
    latest: bool = True  # the server's current version (patches only lead there)


class Client:
    def __init__(
        self,
        server: str,
        dbpath: Path,
        mirror: str | list[str] | None,
        cache: Path | None = None,
        seeds: list[Path] | None = None,
        match_mirror: bool = False,
        verbose: bool = False,
    ):
        """`mirror`: mirror URL(s) with $repo/$arch; None: pacman's servers for each repository.

        With `match_mirror`, a database is updated to the version the (first
        reachable) mirror has, not to the server's latest: pacman downloads
        packages from that mirror, which may not have the newest ones yet.
        """
        self.server = server.rstrip("/")
        self.dbpath = dbpath
        self.mirror = [mirror] if isinstance(mirror, str) else mirror
        self.match_mirror = match_mirror
        self.verbose = verbose
        self.cache = cache if cache is not None else default_cache()
        # Other sync database directories to reuse, never written to.
        self.seeds = [p for p in (seeds or []) if p.resolve() != dbpath.resolve()]
        self._local_buckets: dict[tuple, dict[str, bytes]] = {}
        self.http2 = True  # until fetch_index() tells

    def url(self, path: str) -> str:
        return f"{self.server}/{path}"

    def detail(self, repo: str, msg: str) -> None:
        """A step of an update, for --verbose."""
        if self.verbose:
            log(f"   {repo}: {msg}")

    def fetch_index(self) -> tuple[Index, int]:
        data, version = fetch_versioned(self.url("index.json"))
        # file:// URLs report "0": local reads, no need to limit them
        self.http2 = version != "1.1" and version != "1.0"
        index = Index.from_bytes(data)
        if index.arch != ARCH:
            raise FormatError(f"server publishes {index.arch}, expected {ARCH}")
        return index, len(data)

    def local_sha256(self, repo: str) -> str | None:
        try:
            return sha256((self.dbpath / f"{repo}.db").read_bytes())
        except FileNotFoundError:
            return None

    def versions(self, repo: str) -> list[tuple[Path, bytes]]:
        """Local copies of a repository database: seeds first (usually newer), then ours."""
        found: dict[str, tuple[Path, bytes]] = {}
        for directory in [*self.seeds, self.dbpath]:
            data = read_regular(directory / f"{repo}.db")
            if data is not None:
                found.setdefault(sha256(data), (directory / f"{repo}.db", data))
        return list(found.values())

    def try_patch(self, repo: str, local: bytes, target: str) -> Result | None:
        """Update with a single patch from the exact version `local`, if the server has one."""
        local_sha = sha256(local)
        try:
            data = fetch(self.url(patch_path(repo, local_sha, target)))
        except FetchError as e:
            # normally a 404, no patch for this version (e.g. too old): use the buckets
            self.detail(repo, f"no patch {local_sha[:12]} -> {target[:12]} ({last_line(e)})")
            return None
        try:
            header, frame = read_header(data)
            if header.from_sha256 != local_sha or header.to_sha256 != target:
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
            paths = [p for d in [self.dbpath, *self.seeds] for p in sorted(d.glob("*.db"))]
            for path in paths:
                data = read_regular(path)
                if data is None:
                    continue
                try:
                    split = split_tar(gzip_decompress(data))
                except UnsupportedDatabase, OSError, EOFError:
                    continue
                for bucket in make_buckets(split.packages, chunking):
                    found[content_id(bucket)] = bucket
            self._local_buckets[key] = found
        return self._local_buckets[key]

    def fetch_manifest(self, manifest_id: str) -> tuple[Manifest, int]:
        """A manifest and its compressed size."""
        data = fetch(self.url(manifest_path(manifest_id)))
        return Manifest.from_compressed(manifest_id, data), len(data)

    def fetch_objects(self, manifest: Manifest, ids: list[str], zdict: zstd.ZstdDict) -> tuple[dict[str, bytes], int]:
        """Download and check buckets of a manifest. Returns ({id: bucket}, bytes downloaded)."""
        buckets, downloaded = {}, 0
        with tempfile.TemporaryDirectory(prefix="pacdelta-") as tmp:
            files = [(self.url(object_path(manifest.zstd_dict, i)), Path(tmp) / f"{i}.zst") for i in ids]
            fetch_many(files, self.http2)
            for object_id, (_, path) in zip(ids, files):
                compressed = path.read_bytes()
                downloaded += len(compressed)
                try:
                    bucket = zstd.decompress(compressed, zstd_dict=zdict)
                except zstd.ZstdError as e:
                    raise FormatError(f"object {object_id} is corrupt: {e}") from e
                if content_id(bucket) != object_id:
                    raise FormatError(f"object {object_id} is corrupt")
                buckets[object_id] = bucket
        return buckets, downloaded

    def zstd_dict(self, manifest: Manifest) -> tuple[zstd.ZstdDict, int]:
        """The dictionary of a manifest's buckets (cached). Returns (dict, bytes downloaded)."""
        raw_dict, n = self.cached(dict_path(manifest.zstd_dict))
        if content_id(raw_dict) != manifest.zstd_dict:
            (self.cache / dict_path(manifest.zstd_dict)).unlink(missing_ok=True)
            raise FormatError("dictionary checksum mismatch")
        return zstd.ZstdDict(raw_dict), n

    def build(self, manifest_id: str) -> tuple[bytes, Manifest, int, int]:
        """Rebuild a database from its manifest. Returns (db, manifest, bytes, requests)."""
        manifest, downloaded = self.fetch_manifest(manifest_id)
        requests = 1

        zdict, n = self.zstd_dict(manifest)
        downloaded, requests = downloaded + n, requests + (n > 0)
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
        self.detail(
            manifest.repo,
            f"manifest {manifest_id}: {len(manifest.objects)} buckets, {len(missing)} not in the local databases",
        )
        fetched, n = self.fetch_objects(manifest, missing, zdict)
        buckets = {**have, **fetched}
        downloaded, requests = downloaded + n, requests + len(missing)

        tar = assemble_tar((buckets[i] for i in manifest.objects), bytes.fromhex(manifest.owner), manifest.tar_size)
        db = gzip_compress(tar, manifest.gzip_level)
        if len(db) != manifest.size or sha256(db) != manifest.sha256:
            raise UnsupportedDatabase("rebuilt database does not match the official checksum")
        return db, manifest, downloaded, requests

    def mirrors(self, repo: str) -> list[str]:
        return self.mirror if self.mirror is not None else repo_servers(repo)

    def from_mirror(self, repo: str, why: str) -> Result:
        """Download the whole database from the mirror; `why` no delta was possible."""
        mirrors = self.mirrors(repo)
        if not mirrors:
            raise SystemExit(f"error: {repo}: cannot build delta and no mirror configured (use --mirror)")
        path = self.dbpath / f"{repo}.db"
        tmp = path.with_name(f".{path.name}.pacdelta")
        for i, mirror in enumerate(mirrors):  # like pacman: the next server if one fails
            url = mirror_db_url(mirror, repo)
            self.detail(repo, f"downloading {url}")
            try:
                fetch_to_file(url, tmp)
                break
            except FetchError as e:
                self.detail(repo, f"failed: {last_line(e)}")
                if i == len(mirrors) - 1:
                    raise
        os.chmod(tmp, 0o644)
        size = tmp.stat().st_size
        os.replace(tmp, path)
        return Result(repo, "mirror", size, 1, size, why)

    def mirror_time(self, repo: str) -> int | None:
        """When the database on the first mirror that answers was published; None if none answers."""
        for mirror in self.mirrors(repo):
            url = mirror_db_url(mirror, repo)
            try:
                when = last_modified(url)
            except FetchError as e:
                log(f"warning: {repo}: {last_line(e)}")
                continue
            self.detail(repo, f"mirror has the version of {format_time(when)} ({url})")
            return when
        return None

    def local_mtime(self, repo: str) -> int | None:
        try:
            return int((self.dbpath / f"{repo}.db").stat().st_mtime)
        except FileNotFoundError:
            return None

    def published_at(self, repo: str, when: int) -> tuple[Version | None, str]:
        """The version the server saw published upstream at exactly `when`, or None and why not."""
        month = time.strftime("%Y-%m", time.gmtime(when))
        try:
            versions = HistoryMonth.from_compressed(fetch(self.url(history_month_path(repo, month)))).versions
        except FetchError as e:
            # no history that month (or an old server), or a network error
            return None, f"cannot get the server's list of versions for {month}: {last_line(e)}"
        found = next((v for v in versions if v.time == when), None)
        if found is not None:
            return found, ""
        mirror_has = f"your mirror has the version of {format_time(when)}"
        before = max((v.time for v in versions if v.time < when), default=None)
        after = min((v.time for v in versions if v.time > when), default=None)
        if after is None:
            newest = f"; its newest is of {format_time(before)}" if before is not None else ""
            return None, f"{mirror_has}, which the pacdelta server doesn't have yet{newest}"
        around = f"between {format_time(before)} and {format_time(after)}" if before else f"before {format_time(after)}"
        return None, f"{mirror_has}, which the pacdelta server never saw (it has none {around})"

    def sync_repo(self, repo: str, index: Index) -> Result:
        state = index.repos[repo]
        local_sha, local = self.local_sha256(repo), self.local_mtime(repo)
        if local_sha is None or local is None:
            self.detail(repo, f"no local database in {self.dbpath}")
        else:
            self.detail(repo, f"local database {local_sha[:12]}, of {format_time(local)}")
        self.detail(repo, f"server's latest is {state.sha256[:12]}, {human(state.size)}")
        if local_sha == state.sha256:
            return Result(repo, "current", size=state.size)
        target = Target(state.sha256, state.manifest)
        if self.match_mirror and self.mirrors(repo):
            when = self.mirror_time(repo)
            if when is None:
                return Result(repo, "unreachable", note="no mirror answered; database left as is")
            if local is not None and local >= when:
                # pacman would not download it either (If-Modified-Since).
                return Result(repo, "current", note="the server is ahead of your mirror")
            version, why = self.published_at(repo, when)
            if version is None:
                # The mirror has a version the server didn't see (yet): take it from there.
                return self.from_mirror(repo, why)
            if version.sha256 != state.sha256:
                self.detail(repo, f"updating to the mirror's version, {version.sha256[:12]}, not the server's latest")
                target = Target(version.sha256, version.manifest, version.time, latest=False)
                if local_sha == target.sha256:
                    os.utime(self.dbpath / f"{repo}.db", (version.time, version.time))
                    return Result(repo, "current", size=version.size or 0)
        return self.update_to(repo, target)

    def update_to(self, repo: str, target: Target) -> Result:
        versions = self.versions(repo)
        for path, data in versions:
            self.detail(repo, f"can start from {path} ({sha256(data)[:12]})")
        for path, data in versions:
            if path.parent != self.dbpath and sha256(data) == target.sha256:
                # A seed (e.g. checkupdates' copy) already has this version.
                mtime = target.time if target.time is not None else int(path.stat().st_mtime)
                write_db(self.dbpath / f"{repo}.db", data, mtime)
                return Result(repo, "seeded", size=len(data))
        # Nothing to build on (or the server could not split this snapshot):
        # one request for the full file is cheaper than every bucket.
        if not versions:
            return self.from_mirror(repo, "no local copy to start from")
        if target.manifest is None:
            return self.from_mirror(repo, "the pacdelta server has this version only as a whole file")
        requests = 0
        if target.latest:  # patches only lead to the server's current version
            for _, data in versions:
                patched = self.try_patch(repo, data, target.sha256)
                if patched is not None:
                    patched.requests += requests
                    return patched
                requests += 1
        try:
            db, manifest, downloaded, n = self.build(target.manifest)
        except (UnsupportedDatabase, FormatError, FetchError) as e:
            log(f"{repo}: delta failed ({e}), falling back to the mirror")
            return self.from_mirror(repo, "the delta failed")
        write_db(self.dbpath / f"{repo}.db", db, manifest.last_modified)
        return Result(repo, "delta", downloaded, n + requests, len(db))  # + missing patches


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
    seeds = args.seed if args.seed is not None else ([] if args.no_seed else default_seeds())
    check_writable(args.dbpath)
    mirror = [args.mirror] if args.mirror else None
    client = Client(args.server, args.dbpath, mirror, args.cache, seeds, not args.latest, args.verbose)
    index, index_size = client.fetch_index()
    if args.verbose:
        log(f"pacdelta {__version__}, server {client.server}, updated {format_time(index.updated)}")
    repos = select_repos(index, args.dbpath, args.repo)
    total, requests = index_size, 1
    say = (lambda msg: None) if args.quiet else print
    unreachable = []
    with pacman_lock(args.dbpath):
        for repo in repos:
            r = client.sync_repo(repo, index)
            total += r.downloaded
            requests += r.requests
            if r.status == "unreachable":
                unreachable.append(repo)
                log(f"error: {repo}: {r.note} (--latest follows the server instead)")
            elif r.status == "current":
                say(f" {repo} is up to date" + (f" ({r.note})" if r.note else ""))
            elif r.status == "seeded":
                say(f" {repo}: copied from checkupdates' database (no download), db {human(r.size)}")
            else:
                via = {"patch": "patch", "delta": "buckets", "mirror": "mirror"}[r.status]
                say(f" {repo}: {human(r.downloaded)} via {via} ({r.requests} requests), db {human(r.size)}")
                if r.status == "mirror":
                    say(f"   full download: {r.note}")
    client.prune_cache()
    if not args.quiet:
        log(f"total {human(total)} in {requests} requests, {time.monotonic() - start:.1f}s")
    return 1 if unreachable else 0


# --- history -------------------------------------------------------------------


def parse_time(text: str) -> int:
    """A date or date and time (ISO 8601; UTC unless an offset is given) as a timestamp."""
    try:
        when = datetime.datetime.fromisoformat(text)
    except ValueError:
        raise SystemExit(f"error: invalid date {text!r} (use e.g. 2026-12-01 or 2026-12-01T18:00)") from None
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.UTC)
    return int(when.timestamp())


def format_time(timestamp: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(timestamp))


def history_months(client: Client, repo: str) -> list[str]:
    try:
        listing = json.loads(fetch(client.url(history_path(repo))))
        return sorted(listing["months"])
    except FetchError:
        raise SystemExit(f"error: the server has no history for {repo}") from None
    except (ValueError, KeyError, TypeError) as e:
        raise FormatError(f"invalid history listing: {e}") from e


def history_month(client: Client, repo: str, month: str) -> list[Version]:
    return HistoryMonth.from_compressed(fetch(client.url(history_month_path(repo, month)))).versions


def version_at(client: Client, repo: str, at: int) -> Version:
    """The version that was current at `at`: the last one published at or before it."""
    months = history_months(client, repo)
    target = time.strftime("%Y-%m", time.gmtime(at))
    for month in reversed([m for m in months if m <= target]):
        earlier = [v for v in history_month(client, repo, month) if v.time <= at]
        if earlier:
            return earlier[-1]
    first = months[0] if months else "-"
    raise SystemExit(f"error: no version of {repo} at {format_time(at)} (history starts in {first})")


def cmd_history(args) -> int:
    client = Client(args.server, DEFAULT_DBPATH, None)
    since = parse_time(args.since) if args.since else None
    until = parse_time(args.until) if args.until else None
    for month in history_months(client, args.repo):
        if since is not None and month < time.strftime("%Y-%m", time.gmtime(since)):
            continue
        if until is not None and month > time.strftime("%Y-%m", time.gmtime(until)):
            break
        for v in history_month(client, args.repo, month):
            if (since is None or v.time >= since) and (until is None or v.time <= until):
                size = human(v.size) if v.size else "?"
                note = "" if v.manifest else "  (whole file only)"
                print(f"{format_time(v.time)}  {v.sha256[:16]}  {size:>9}{note}")
    return 0


def cmd_get(args) -> int:
    client = Client(args.server, args.dbpath, None, args.cache)
    client.fetch_index()  # also tells whether the server speaks HTTP/2
    version = version_at(client, args.repo, parse_time(args.at))
    stamp = time.strftime("%Y%m%d-%H%M", time.gmtime(version.time))
    out = args.output or Path(f"{args.repo}-{stamp}.db")
    if version.manifest is not None:
        db, _, downloaded, requests = client.build(version.manifest)
    else:
        db = fetch(client.url(version.raw))
        downloaded, requests = len(db), 1
    if sha256(db) != version.sha256:
        raise FormatError(f"{args.repo} {format_time(version.time)}: checksum mismatch")
    if str(out) == "-":
        sys.stdout.buffer.write(db)
    else:
        write_db(out, db, version.time)
    log(
        f"{args.repo} as of {format_time(version.time)} ({version.sha256[:16]}): "
        f"{human(downloaded)} in {requests} requests -> {out}"
    )
    return 0


# --- package diffs -------------------------------------------------------------


def month_of(timestamp: int) -> str:
    return time.strftime("%Y-%m", time.gmtime(timestamp))


def load_versions(client: Client, repo: str, since: int | None, until: int | None) -> list[Version]:
    """The versions from `since` to `until`, plus at least the one before `since` (oldest first)."""
    months = history_months(client, repo)
    lo = 0 if since is None else max(0, bisect.bisect_left(months, month_of(since)) - 1)
    hi = len(months) if until is None else bisect.bisect_right(months, month_of(until))
    versions = [v for month in months[lo:hi] for v in history_month(client, repo, month)]
    # the month before may have no version at all: look further back
    while lo > 0 and since is not None and not any(v.time < since for v in versions):
        lo -= 1
        versions += history_month(client, repo, months[lo])
    return sorted(versions, key=lambda v: v.time)


def versions_until(client: Client, repo: str, at: int | None, count: int) -> list[Version]:
    """The last `count` versions published at or before `at` (default: now), oldest first."""
    months = history_months(client, repo)
    if at is not None:
        months = months[: bisect.bisect_right(months, month_of(at))]
    found: list[Version] = []
    for month in reversed(months):
        found = [v for v in history_month(client, repo, month) if at is None or v.time <= at] + found
        if len(found) >= count:
            break
    return sorted(found, key=lambda v: v.time)[-count:]


def full_descs(client: Client, version: Version) -> tuple[dict[str, diff.Desc], int, int]:
    """Every package of a version. Returns (descs, bytes downloaded, requests)."""
    if version.manifest is not None:
        db, _, downloaded, requests = client.build(version.manifest)
    elif version.raw is not None:
        db = fetch(client.url(version.raw))
        downloaded, requests = len(db), 1
    else:
        raise FormatError(f"{format_time(version.time)}: neither a manifest nor the whole file")
    try:
        packages = split_tar(gzip_decompress(db)).packages
    except EmptyDatabase:
        packages = []
    return diff.descs(packages), downloaded, requests


def diff_versions(client: Client, repo: str, old: Version, new: Version, fmt: int = 2) -> tuple[bytes, str, int, int]:
    """The diff between two versions (JSON, not compressed), in format 2 or 1 (see diff.py).

    With manifests on both sides, only the buckets that are not in both are
    downloaded: a package in a shared bucket is the same in both versions.
    Returns (json, a summary of it, bytes downloaded, requests).
    """
    sizes = {}
    if old.manifest is not None and new.manifest is not None:
        m_old, n_old = client.fetch_manifest(old.manifest)
        m_new, n_new = client.fetch_manifest(new.manifest)
        sizes = {old.sha256: m_old.size, new.sha256: m_new.size}
        downloaded, requests = n_old + n_new, 2
        found = []
        for manifest, other in ((m_old, m_new), (m_new, m_old)):
            ids = sorted(set(manifest.objects) - set(other.objects))
            zdict, n = client.zstd_dict(manifest)
            buckets, m = client.fetch_objects(manifest, ids, zdict)
            downloaded, requests = downloaded + n + m, requests + (n > 0) + len(ids)
            found.append(diff.descs(p for b in buckets.values() for p in parse_bucket(b)))
        old_descs, new_descs = found
    else:
        old_descs, d1, r1 = full_descs(client, old)
        new_descs, d2, r2 = full_descs(client, new)
        downloaded, requests = d1 + d2, r1 + r2
    old_size, new_size = old.size or sizes.get(old.sha256, 0), new.size or sizes.get(new.sha256, 0)
    if fmt == 1:
        added, removed = diff.changes(old_descs, new_descs)
        text = diff.render(
            diff.side(old.time, old_size, old.sha256), diff.side(new.time, new_size, new.sha256), added, removed
        )
        summary = f"{len(added)} added, {len(removed)} removed"
    else:
        text = diff.render_v2(
            repo,
            ARCH,
            {"time": old.time, "sha256": old.sha256, "size": old_size},
            {"time": new.time, "sha256": new.sha256, "size": new_size},
            old_descs,
            new_descs,
        )
        counts = json.loads(text)["summary"]
        summary = f"{counts['added']} added, {counts['removed']} removed, {counts['updated']} updated"
    return text, summary, downloaded, requests


def diff_name(repo: str, version: Version, stamp: str = "%Y%m%d-%H%M%S") -> str:
    """The diff's file name, after the version's Last-Modified (UTC), to the second:
    two versions can land in the same minute. Before 2026-12-21 names went to the
    minute (stamp "%Y%m%d-%H%M"); those files are kept and still count."""
    return f"{time.strftime(stamp, time.gmtime(version.time))}.{repo}.{ARCH}.db.diff.json.zst"


LEGACY_STAMP = "%Y%m%d-%H%M"


def diff_target(path: Path) -> str | None:
    """The sha256 of the database a written diff leads to (format 1 or 2)."""
    try:
        doc = json.loads(zstd.decompress(path.read_bytes()))
    except (OSError, ValueError, zstd.ZstdError):
        return None
    return (doc.get("to") or {}).get("sha256") or (doc.get("current") or {}).get("sha256sum")


def cmd_diff(args) -> int:
    client = Client(args.server, args.dbpath, None, args.cache)
    client.fetch_index()  # also tells whether the server speaks HTTP/2
    if args.since or args.until:
        if args.from_ or args.to or args.output:
            raise SystemExit("error: --since/--until write one file per version to --dir; not with --from, --to, -o")
        since = parse_time(args.since) if args.since else None
        until = parse_time(args.until) if args.until else None
        versions = load_versions(client, args.repo, since, until)
        pairs = [
            (versions[i - 1], v)
            for i, v in enumerate(versions)
            if i and (since is None or v.time >= since) and (until is None or v.time <= until)
        ]
    else:
        to = parse_time(args.to) if args.to else None
        if args.from_:
            old = version_at(client, args.repo, parse_time(args.from_))
            new = (versions_until(client, args.repo, to, 1) or [None])[-1]
            if new is None or old.time >= new.time:
                raise SystemExit("error: the --from version must be older than the --to one")
        else:
            versions = versions_until(client, args.repo, to, 2)
            if len(versions) < 2:
                raise SystemExit(f"error: {args.repo} has no version before the one at that time")
            old, new = versions
        pairs = [(old, new)]

    single = not (args.since or args.until)
    status = 0
    for old, new in pairs:
        if single:
            out = args.output or Path(diff_name(args.repo, new))
        else:
            day = time.strftime("%Y-%m-%d", time.gmtime(new.time))
            out = args.dir / day / diff_name(args.repo, new)
        if str(out) != "-" and not args.force:
            # A diff of this version may be written already, under its name or,
            # in --dir, under the older to-the-minute name. A file there for
            # another version is a name clash: an error, never a silent skip.
            candidates = [out]
            if not single:
                candidates.append(out.with_name(diff_name(args.repo, new, LEGACY_STAMP)))
            done = clash = False
            for path in candidates:
                if not path.exists():
                    continue
                if diff_target(path) == new.sha256:
                    log(f"{path} exists, skipped (--force to replace)")
                    done = True
                    break
                if path == out:
                    clash = True
            if done:
                continue
            if clash:
                log(f"error: {out} exists for another version than {args.repo} {format_time(new.time)} "
                    f"({new.sha256[:12]}): name clash, not written")
                status = 1
                continue
        text, summary, downloaded, requests = diff_versions(client, args.repo, old, new, args.format)
        if str(out) == "-":
            sys.stdout.buffer.write(text)
        else:
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp = out.with_name(f".{out.name}.tmp")
            tmp.write_bytes(diff.compress(text))
            os.utime(tmp, (new.time, new.time))
            os.replace(tmp, out)
        log(
            f"{args.repo} {format_time(old.time)} -> {format_time(new.time)}: {summary} "
            f"({human(downloaded)} in {requests} requests) -> {out}"
        )
    return status


def cmd_repos(args) -> int:
    index, _ = Client(args.server, DEFAULT_DBPATH, None).fetch_index()
    for repo in sorted(index.repos):
        print(repo)
    return 0


def cmd_check(args) -> int:
    mirror = [args.mirror] if args.mirror else None
    client = Client(args.server, args.dbpath, mirror, match_mirror=not args.latest)
    index, _ = client.fetch_index()
    repos = select_repos(index, args.dbpath, args.repo)
    outdated = []
    for repo in repos:
        message = "up to date"
        if client.local_sha256(repo) != index.repos[repo].sha256:
            message = "update available"
            if client.match_mirror and client.mirrors(repo):
                when, local = client.mirror_time(repo), client.local_mtime(repo)
                if when is None:
                    message = "unknown (no mirror answered)"
                elif local is not None and local >= when:
                    message = "up to date (the server is ahead of your mirror)"
        if message == "update available":
            outdated.append(repo)
        print(f" {repo}: {message}")
    return 0 if outdated else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pacdelta", description=__doc__)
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
        p.add_argument(
            "--dbpath", type=Path, default=DEFAULT_DBPATH, help="sync database directory (default: %(default)s)"
        )
        p.add_argument(
            "--repo", action="append", help="repository to update (repeatable; default: all present locally)"
        )
        p.add_argument(
            "--mirror",
            help="the mirror to match and fall back to, a URL with $repo/$arch (default: pacman's servers)",
        )
        p.add_argument(
            "--latest",
            action="store_true",
            help="update to the server's latest version even if the mirror doesn't have it yet",
        )
        if name == "sync":
            p.add_argument(
                "--cache",
                type=Path,
                default=default_cache(),
                help="cache for dictionaries (default: %(default)s)",
            )
            p.add_argument(
                "--seed",
                type=Path,
                action="append",
                help="another sync database directory to reuse (repeatable; default: checkupdates' databases)",
            )
            p.add_argument("--no-seed", action="store_true", help="don't reuse other sync databases")
            output = p.add_mutually_exclusive_group()
            output.add_argument("-q", "--quiet", action="store_true", help="only print errors")
            output.add_argument("-v", "--verbose", action="store_true", help="explain every step (on stderr)")
        p.set_defaults(func=func)
    p = sub.add_parser("history", help="list the versions of a repository the server has")
    p.add_argument("repo")
    p.add_argument("--since", help="first date (e.g. 2026-12-01, or 2026-12-01T18:00; UTC)")
    p.add_argument("--until", help="last date")
    p.add_argument(
        "--server", default=os.environ.get("PACDELTA_SERVER", DEFAULT_SERVER), help="pacdelta server base URL"
    )
    p.set_defaults(func=cmd_history)

    p = sub.add_parser("get", help="download a repository database as it was at some time")
    p.add_argument("repo")
    p.add_argument("--at", required=True, help="date or date and time (e.g. 2026-12-01T18:00; UTC)")
    p.add_argument("-o", "--output", type=Path, help="output file, - for stdout (default: <repo>-<time>.db)")
    p.add_argument(
        "--dbpath",
        type=Path,
        default=DEFAULT_DBPATH,
        help="local databases to reuse buckets from (read only; default: %(default)s)",
    )
    p.add_argument("--cache", type=Path, default=default_cache(), help="cache for dictionaries")
    p.add_argument(
        "--server", default=os.environ.get("PACDELTA_SERVER", DEFAULT_SERVER), help="pacdelta server base URL"
    )
    p.set_defaults(func=cmd_get)

    p = sub.add_parser(
        "diff",
        help="the packages added, removed and updated between two versions",
        description="Write the packages added, removed and updated between two versions of a repository database "
        "(JSON, zstd-compressed), named like pub.archpkg.org's <time>.<repo>.<arch>.db.diff.json.zst. By default: "
        "the latest version against the one before it. Only the buckets the two versions don't share are "
        "downloaded.",
    )
    p.add_argument("repo")
    p.add_argument("--from", dest="from_", metavar="TIME", help="the older version: the one current at TIME")
    p.add_argument("--to", metavar="TIME", help="the newer version (default: the latest)")
    p.add_argument("-o", "--output", type=Path, help="output file, - for uncompressed JSON on stdout")
    p.add_argument("--since", metavar="TIME", help="one file per version from TIME (each against the one before)")
    p.add_argument("--until", metavar="TIME", help="... until TIME")
    p.add_argument(
        "--dir", type=Path, default=Path("."), help="where --since/--until write <YYYY-MM-DD>/<file> (default: .)"
    )
    p.add_argument("--force", action="store_true", help="replace existing files")
    p.add_argument(
        "--format",
        type=int,
        choices=(1, 2),
        default=2,
        help="2: by package name, updates with what changed (default); 1: pub.archpkg.org's (archpkgdb-fetcher)",
    )
    p.add_argument(
        "--dbpath",
        type=Path,
        default=DEFAULT_DBPATH,
        help="local databases to reuse buckets from (read only; default: %(default)s)",
    )
    p.add_argument("--cache", type=Path, default=default_cache(), help="cache for dictionaries")
    p.add_argument(
        "--server", default=os.environ.get("PACDELTA_SERVER", DEFAULT_SERVER), help="pacdelta server base URL"
    )
    p.set_defaults(func=cmd_diff)

    p = sub.add_parser("repos", help="list the repositories the server publishes")
    p.add_argument(
        "--server", default=os.environ.get("PACDELTA_SERVER", DEFAULT_SERVER), help="pacdelta server base URL"
    )
    p.set_defaults(func=cmd_repos)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (FetchError, FormatError) as e:
        log(f"error: {e}")
        return 2
    except OSError as e:  # the file system, not a bug: no traceback
        where = f": {e.filename}" if e.filename else ""
        log(f"error: {e.strerror or e}{where}")
        return 1
    except KeyboardInterrupt:
        log("interrupted")
        return 130


if __name__ == "__main__":
    sys.exit(main())
