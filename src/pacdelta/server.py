"""pacdelta-server: split official repository databases into published buckets."""

from __future__ import annotations

import argparse
import email.utils
import json
import os
import sys
import time
import urllib.error
import urllib.request
from compression import zstd
from pathlib import Path

from . import __version__
from .db import (
    GZIP_LEVEL,
    UnsupportedDatabase,
    assemble_tar,
    content_id,
    gzip_compress,
    gzip_decompress,
    make_buckets,
    sha256,
    split_tar,
)
from .manifest import Index, Manifest, RepoState, manifest_path, object_path

DEFAULT_MIRROR = "https://geo.mirror.pkgbuild.com/$repo/os/$arch"
DEFAULT_REPOS = ("core", "extra", "multilib")
ARCH = "x86_64"
DEFAULT_BUCKETS = 1024
STATE_FILE = ".pacdelta-state.json"
OBJECT_LEVEL = 19


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


class Store:
    def __init__(self, root: Path):
        self.root = root
        self.state_path = root / STATE_FILE
        self.state = json.loads(self.state_path.read_text()) if self.state_path.exists() else {"repos": {}}
        index_path = root / "index.json"
        self.index = Index.from_bytes(index_path.read_bytes()) if index_path.exists() else Index(ARCH, 0)

    def repo_state(self, repo: str) -> dict:
        return self.state["repos"].setdefault(repo, {"last_modified": None, "history": []})

    def save(self) -> None:
        self.index.updated = int(time.time())
        write_atomic(self.root / "index.json", self.index.to_bytes())
        write_atomic(self.state_path, (json.dumps(self.state, indent=1) + "\n").encode())

    def publish(self, repo: str, raw: bytes, last_modified: int | None, bucket_count: int) -> RepoState:
        """Split one database snapshot and publish its manifest and new objects."""
        digest = sha256(raw)
        current = self.index.repos.get(repo)
        if current and current.sha256 == digest:
            log(f"{repo}: unchanged ({digest[:12]})")
            return current

        state = RepoState(digest, len(raw), None)
        try:
            tar = gzip_decompress(raw)
            split = split_tar(tar)
            buckets = make_buckets(split.packages, bucket_count)
            # Refuse to publish anything a client could not turn back into
            # exactly the official file.
            if gzip_compress(assemble_tar(buckets, split.owner, split.tar_size), GZIP_LEVEL) != raw:
                raise UnsupportedDatabase(f"not reproducible with gzip -{GZIP_LEVEL} -n")
        except (UnsupportedDatabase, OSError, EOFError) as e:
            log(f"{repo}: WARNING: publishing without delta, clients will use the mirror: {e}")
            self.index.repos[repo] = state
            return state

        ids = []
        new_objects = new_bytes = 0
        for bucket in buckets:
            if not bucket:
                ids.append("")
                continue
            object_id = content_id(bucket)
            ids.append(object_id)
            path = self.root / object_path(object_id)
            if not path.exists():
                data = zstd.compress(bucket, level=OBJECT_LEVEL)
                write_atomic(path, data)
                new_objects += 1
                new_bytes += len(data)

        manifest = Manifest(
            repo=repo,
            arch=ARCH,
            sha256=digest,
            size=len(raw),
            last_modified=last_modified,
            tar_size=split.tar_size,
            gzip_level=GZIP_LEVEL,
            owner=split.owner.hex(),
            bucket_count=bucket_count,
            objects=ids,
        )
        manifest_id, data = manifest.compressed()
        write_atomic(self.root / manifest_path(manifest_id), data)
        self.repo_state(repo)["history"].append(manifest_id)
        state.manifest = manifest_id
        self.index.repos[repo] = state
        log(
            f"{repo}: published {digest[:12]} ({len(split.packages)} packages), "
            f"{new_objects} new objects ({new_bytes / 1024:.1f} KiB), manifest {len(data) / 1024:.1f} KiB"
        )
        return state

    def gc(self, keep: int) -> None:
        """Keep the last `keep` manifests per repo and the objects they use."""
        live_manifests = set()
        live_objects = set()
        for repo, rs in self.state["repos"].items():
            rs["history"] = rs["history"][-keep:]
            for manifest_id in rs["history"]:
                path = self.root / manifest_path(manifest_id)
                if not path.exists():
                    continue
                live_manifests.add(path.name)
                manifest = Manifest.from_compressed(manifest_id, path.read_bytes())
                live_objects.update(f"{i}.zst" for i in manifest.objects if i)
        removed = 0
        for path in (self.root / "manifests").glob("*.json.zst"):
            if path.name not in live_manifests:
                path.unlink()
                removed += 1
        for path in (self.root / "objects").glob("*/*.zst"):
            if path.name not in live_objects:
                path.unlink()
                removed += 1
        log(f"gc: removed {removed} files")


def fetch_db(url: str, last_modified: int | None) -> tuple[bytes, int | None] | None:
    """Download a database, or return None if not modified since `last_modified`."""
    req = urllib.request.Request(url, headers={"User-Agent": f"pacdelta-server/{__version__}"})
    if last_modified is not None:
        req.add_header("If-Modified-Since", email.utils.formatdate(last_modified, usegmt=True))
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = resp.read()
            lm = resp.headers.get("Last-Modified")
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return None
        raise
    return data, int(email.utils.parsedate_to_datetime(lm).timestamp()) if lm else None


def cmd_update(args) -> int:
    store = Store(args.out)
    for repo in args.repos:
        url = args.mirror.replace("$repo", repo).replace("$arch", ARCH) + f"/{repo}.db"
        rs = store.repo_state(repo)
        result = fetch_db(url, rs["last_modified"] if repo in store.index.repos else None)
        if result is None:
            log(f"{repo}: not modified")
            continue
        raw, last_modified = result
        store.publish(repo, raw, last_modified, args.buckets)
        rs["last_modified"] = last_modified
    store.save()
    if args.keep:
        store.gc(args.keep)
        store.save()
    return 0


def cmd_import(args) -> int:
    store = Store(args.out)
    raw = args.file.read_bytes()
    mtime = args.mtime if args.mtime is not None else int(args.file.stat().st_mtime)
    store.publish(args.repo, raw, mtime, args.buckets)
    store.repo_state(args.repo)["last_modified"] = mtime
    store.save()
    return 0


def cmd_gc(args) -> int:
    store = Store(args.out)
    store.gc(args.keep)
    store.save()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pacdelta-server", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("update", help="fetch databases from a mirror and publish them")
    p.add_argument("out", type=Path, help="output directory (served as static files)")
    p.add_argument("--mirror", default=DEFAULT_MIRROR, help="mirror URL with $repo and $arch (default: %(default)s)")
    p.add_argument("--repos", default=",".join(DEFAULT_REPOS), type=lambda s: s.split(","))
    p.add_argument("--buckets", type=int, default=DEFAULT_BUCKETS)
    p.add_argument("--keep", type=int, default=0, help="after updating, garbage-collect all but the last N manifests per repo")
    p.set_defaults(func=cmd_update)

    p = sub.add_parser("import", help="publish a local database file")
    p.add_argument("out", type=Path)
    p.add_argument("repo")
    p.add_argument("file", type=Path)
    p.add_argument("--mtime", type=int, help="Last-Modified of the official file (default: the file's mtime)")
    p.add_argument("--buckets", type=int, default=DEFAULT_BUCKETS)
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("gc", help="remove manifests and objects no longer needed")
    p.add_argument("out", type=Path)
    p.add_argument("--keep", type=int, default=4)
    p.set_defaults(func=cmd_gc)

    args = parser.parse_args(argv)
    if getattr(args, "buckets", 1) < 1:
        parser.error("--buckets must be positive")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
