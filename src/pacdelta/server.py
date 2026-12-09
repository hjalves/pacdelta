"""pacdelta-server: split official repository databases into published buckets."""

from __future__ import annotations

import argparse
import email.utils
import fcntl
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from compression import zstd
from pathlib import Path
from typing import Self

from . import __version__
from .db import (
    GZIP_LEVEL,
    Chunking,
    EmptyDatabase,
    Package,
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
    HistoryMonth,
    Index,
    Manifest,
    RepoState,
    Version,
    dict_path,
    encode_hot,
    history_month_path,
    history_path,
    hot_path,
    manifest_path,
    object_path,
    patch_path,
    raw_path,
)
from .patch import PatchError, PatchHeader, make_patch, normalize

DEFAULT_MIRROR = "https://geo.mirror.pkgbuild.com/$repo/os/$arch"
DEFAULT_REPOS = ("core", "extra", "multilib")
ARCH = "x86_64"
PRIVATE_DIR = ".pacdelta"
OBJECT_LEVEL = 19
DICT_SIZE = 112 * 1024
HISTORY_DAYS = 120  # days of changed-base history kept for training
MANIFEST_HISTORY = 100  # manifest IDs remembered per repo (for gc)
EMPTY = "empty"  # reason a version is in raw/: the database has no packages
EXIT_UNREPRODUCIBLE = 3  # a non-empty version could not be rebuilt from buckets

# Defaults chosen on 40 days of extra.db history (see tools/layout_research.py).
DEFAULT_SETTINGS = {
    "avg_bases": 2.0,  # average pkgbases per chunk
    "families": True,  # also cut where the name prefix changes
    "hot_min": 2,  # bases that changed on >= hot_min distinct days ...
    "hot_days": 28,  # ... within the last hot_days days get their own chunk (hot_min=0: off)
    "patch_versions": 12,  # publish patches from this many previous versions (0: off)
}
# zstd level of patches. Measured on extra (2026-12): level 9 takes 0.4 s per
# patch; 19 saves ~2 KiB (6.5 -> 4.5 KiB) for 10 s; 17 is pathological (~87 KiB).
PATCH_LEVEL = 9
NORM_LEVEL = 1  # private copies of normalized archives: fast to write and read


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _month(timestamp: int) -> str:
    return time.strftime("%Y-%m", time.gmtime(timestamp))


def write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def base_digests(packages: list[Package]) -> dict[str, str]:
    """A digest of each pkgbase's packages, to detect which bases changed."""
    h: dict[bytes, hashlib._Hash] = {}
    for pkg in packages:
        h.setdefault(pkg.base, hashlib.sha256()).update(pkg.to_bytes())
    return {base.decode(errors="surrogateescape"): d.hexdigest()[:16] for base, d in h.items()}


class Store:
    """The published directory plus the server's private state in .pacdelta/."""

    def __init__(self, root: Path):
        self.root = root
        self.private = root / PRIVATE_DIR
        # (repo, sha256, reason) of non-empty versions published whole this run
        self.unreproducible: list[tuple[str, str, str]] = []
        self.state_path = self.private / "state.json"
        # One writer at a time (the update timer, a backfill, training...);
        # held until close(), or until the process exits.
        self.private.mkdir(parents=True, exist_ok=True)
        self._lock = (self.private / "lock").open("a")
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log(f"waiting for another pacdelta-server to finish with {root}")
            fcntl.flock(self._lock, fcntl.LOCK_EX)
        if self.state_path.exists():
            self.state = json.loads(self.state_path.read_text())
        else:
            self.state = {"settings": dict(DEFAULT_SETTINGS), "dict": None, "hot": None, "repos": {}}
        index_path = root / "index.json"
        self.index = Index.from_bytes(index_path.read_bytes()) if index_path.exists() else Index(ARCH, 0)

    def close(self) -> None:
        self._lock.close()  # releases the lock

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # --- state ---------------------------------------------------------------

    def repo_state(self, repo: str) -> dict:
        rs = self.state["repos"].setdefault(repo, {"last_modified": None, "manifests": [], "bases": {}, "changes": []})
        rs.setdefault("versions", [])  # recent versions kept for patches, oldest first
        return rs

    def save(self) -> None:
        self.index.updated = int(time.time())
        write_atomic(self.root / "index.json", self.index.to_bytes())
        write_atomic(self.state_path, (json.dumps(self.state, indent=1) + "\n").encode())

    def local_db(self, repo: str) -> Path:
        return self.private / f"{repo}.db"

    def history_db(self, repo: str, digest: str) -> Path:
        return self.private / "history" / repo / f"{digest[:16]}.db"

    def history_norm(self, repo: str, digest: str) -> Path:
        """The normalized archive of a history_db(), cached: normalizing takes ~0.5 s for extra."""
        return self.private / "history" / repo / f"{digest[:16]}.tar.zst"

    def normalized(self, repo: str, digest: str) -> bytes:
        """The normalized archive of a remembered version (from the cache, or made and cached)."""
        cached = self.history_norm(repo, digest)
        try:
            return zstd.decompress(cached.read_bytes())
        except OSError, zstd.ZstdError:
            pass
        norm = normalize(gzip_decompress(self.history_db(repo, digest).read_bytes()))
        write_atomic(cached, zstd.compress(norm, NORM_LEVEL))
        return norm

    @property
    def hot_bases(self) -> frozenset[bytes]:
        hot_id = self.state["hot"]
        if not hot_id:
            return frozenset()
        raw = zstd.decompress((self.root / hot_path(hot_id)).read_bytes())
        return frozenset(raw.split(b"\n")) if raw else frozenset()

    def chunking(self) -> Chunking:
        s = self.state["settings"]
        return Chunking.average(s["avg_bases"], families=s["families"], hot=self.hot_bases)

    def zstd_dict(self) -> zstd.ZstdDict:
        return zstd.ZstdDict((self.root / dict_path(self.state["dict"])).read_bytes())

    # --- training ------------------------------------------------------------

    def train_dict(self) -> None:
        """Train the zstd dictionary on the packages of all known databases."""
        samples = []
        for repo in self.state["repos"]:
            path = self.local_db(repo)
            if path.exists():
                samples += [p.to_bytes() for p in split_tar(gzip_decompress(path.read_bytes())).packages]
        if not samples:
            raise SystemExit("error: no database published yet, nothing to train on")
        data = zstd.train_dict(samples, DICT_SIZE).dict_content
        dict_id = content_id(data)
        write_atomic(self.root / dict_path(dict_id), data)
        log(f"dictionary {dict_id}: {len(data) // 1024} KiB from {len(samples)} packages")
        self.state["dict"] = dict_id

    def train_hot(self) -> None:
        """Recompute the hot list from the recorded change history."""
        s = self.state["settings"]
        hot: set[bytes] = set()
        if s["hot_min"] > 0:
            for rs in self.state["repos"].values():
                if not rs["changes"]:
                    continue
                since = rs["changes"][-1]["time"] - s["hot_days"] * 86400
                days = {(b, c["time"] // 86400) for c in rs["changes"] if c["time"] > since for b in c["bases"]}
                counts = Counter(b for b, _ in days)
                hot |= {b.encode(errors="surrogateescape") for b, c in counts.items() if c >= s["hot_min"]}
        if not hot:
            self.state["hot"] = None
            log("hot list: empty")
            return
        hot_id, data = encode_hot(frozenset(hot))
        write_atomic(self.root / hot_path(hot_id), data)
        self.state["hot"] = hot_id
        log(f"hot list {hot_id}: {len(hot)} bases")

    # --- publishing ----------------------------------------------------------

    def record(
        self,
        repo: str,
        digest: str,
        last_modified: int | None,
        manifest_id: str | None,
        raw: bytes,
        reason: str | None = None,
    ) -> None:
        """Append a version to the permanent archive log (.pacdelta/archive/<repo>.jsonl).

        Versions without a manifest (not reproducible, `reason` says why) are
        published whole in raw/, so every version of the database stays
        recoverable. Then the public history of the month is regenerated.
        """
        now = int(time.time())
        entry = {"time": last_modified, "published": now, "sha256": digest, "size": len(raw), "manifest": manifest_id}
        if manifest_id is None:
            path = self.root / raw_path(repo, digest)
            if not path.exists():
                write_atomic(path, raw)
            entry["raw"] = raw_path(repo, digest)
            entry["reason"] = reason
        log_path = self.private / "archive" / f"{repo}.jsonl"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a") as f:
            f.write(json.dumps(entry, separators=(",", ":")) + "\n")
        self.publish_history(repo, {_month(last_modified or now)})

    def archive_log(self, repo: str, pruned: bool = False) -> list[Version]:
        """Every version of a repository, oldest first, from the archive log.

        Unless `pruned`, without the versions gc() deleted.
        """
        since = None if pruned else self.state["repos"].get(repo, {}).get("history_since")
        path = self.private / "archive" / f"{repo}.jsonl"
        versions: dict[tuple[int, str], Version] = {}
        for line in path.read_text().splitlines() if path.exists() else []:
            e = json.loads(line)
            when = e["time"] if e["time"] is not None else e["published"]
            raw = e.get("raw")
            if raw is not None and not raw.startswith("raw/"):
                # kept privately by older versions (.pacdelta/archive/raw/...): publish it
                raw = raw_path(repo, e["sha256"])
                if not (self.root / raw).exists():
                    write_atomic(self.root / raw, (self.private / e["raw"]).read_bytes())
            # A version published again (e.g. after retraining) keeps its place
            # in time, with the newest manifest.
            versions.pop((when, e["sha256"]), None)
            versions[(when, e["sha256"])] = Version(when, e["sha256"], e.get("size"), e["manifest"], raw)
        return sorted((v for v in versions.values() if since is None or v.time >= since), key=lambda v: v.time)

    def fill_sizes(self, repo: str) -> None:
        """Add the database size to archive log entries written before it was recorded."""
        path = self.private / "archive" / f"{repo}.jsonl"
        if not path.exists():
            return
        entries = [json.loads(line) for line in path.read_text().splitlines()]
        missing = [e for e in entries if "size" not in e]
        for e in missing:
            if e["manifest"] is not None:
                manifest_file = self.root / manifest_path(e["manifest"])
                e["size"] = Manifest.from_compressed(e["manifest"], manifest_file.read_bytes()).size
            elif e.get("raw"):
                e["size"] = (
                    (self.root / e["raw"] if e["raw"].startswith("raw/") else self.private / e["raw"]).stat().st_size
                )
        if missing:
            text = "".join(json.dumps(e, separators=(",", ":")) + "\n" for e in entries)
            write_atomic(path, text.encode())

    def publish_history(self, repo: str, months: set[str] | None = None) -> None:
        """Write history/<repo>/<month>.json.zst (all months by default) and history/<repo>.json."""
        by_month: dict[str, list[Version]] = {}
        for version in self.archive_log(repo):
            by_month.setdefault(_month(version.time), []).append(version)
        for month in sorted(by_month if months is None else months & by_month.keys()):
            data = HistoryMonth(repo, month, by_month[month]).compressed()
            write_atomic(self.root / history_month_path(repo, month), data)
        if months is None:  # remove months gc() emptied
            for path in self.root.glob(f"history/{repo}/*.json.zst"):
                if path.name.removesuffix(".json.zst") not in by_month:
                    path.unlink()
        listing = {"repo": repo, "months": sorted(by_month), "format": 1}
        write_atomic(self.root / history_path(repo), (json.dumps(listing) + "\n").encode())

    def _unreproducible(
        self, repo: str, state: RepoState, last_modified: int | None, raw: bytes, reason: str
    ) -> RepoState:
        """Publish a version pacdelta can't rebuild: whole in raw/, and loudly."""
        log(f"{repo}: ERROR: {state.sha256[:12]} {reason}; kept whole in raw/, clients will use the mirror")
        self.index.repos[repo] = state
        self.record(repo, state.sha256, last_modified, None, raw, reason=reason)
        self.unreproducible.append((repo, state.sha256, reason))
        return state

    def raw_versions(self, repo: str) -> list[tuple[Version, str]]:
        """Versions in raw/ with the reason they are there ("empty" or an error)."""
        reasons = {}
        path = self.private / "archive" / f"{repo}.jsonl"
        for line in path.read_text().splitlines() if path.exists() else []:
            e = json.loads(line)
            if e.get("reason"):
                reasons[e["sha256"]] = e["reason"]
        found = []
        for version in self.archive_log(repo):
            if version.raw is None:
                continue
            reason = reasons.get(version.sha256)
            if reason is None:  # recorded before reasons were
                try:
                    split_tar(gzip_decompress((self.root / version.raw).read_bytes()))
                    reason = "unknown"
                except EmptyDatabase:
                    reason = EMPTY
                except (UnsupportedDatabase, OSError, EOFError) as e:
                    reason = f"unsupported database: {e}"
            found.append((version, reason))
        return found

    def publish(
        self, repo: str, raw: bytes, last_modified: int | None, *, force: bool = False, patches: bool = True
    ) -> RepoState:
        """Split one database snapshot and publish its manifest and new objects."""
        digest = sha256(raw)
        current = self.index.repos.get(repo)
        if current and current.sha256 == digest and not force:
            log(f"{repo}: unchanged ({digest[:12]})")
            return current

        rs = self.repo_state(repo)
        state = RepoState(digest, len(raw), None)
        try:
            tar = gzip_decompress(raw)
            split = split_tar(tar)
        except EmptyDatabase:
            log(f"{repo}: empty database, published whole ({digest[:12]})")
            self.index.repos[repo] = state
            self.record(repo, digest, last_modified, None, raw, reason=EMPTY)
            return state
        except (UnsupportedDatabase, OSError, EOFError) as e:
            return self._unreproducible(repo, state, last_modified, raw, f"unsupported database: {e}")

        # Record which bases changed (training data for the hot list).
        bases = base_digests(split.packages)
        if rs["bases"] and bases != rs["bases"]:
            when = last_modified if last_modified is not None else int(time.time())
            changed = sorted(b for b, d in bases.items() if rs["bases"].get(b) != d)
            rs["changes"] = [c for c in rs["changes"] if c["time"] > when - HISTORY_DAYS * 86400]
            rs["changes"].append({"time": when, "bases": changed})
        rs["bases"] = bases
        write_atomic(self.local_db(repo), raw)

        if self.state["dict"] is None:
            self.train_dict()

        chunking = self.chunking()
        buckets = make_buckets(split.packages, chunking)
        # Refuse to publish anything a client could not turn back into
        # exactly the official file.
        if gzip_compress(assemble_tar(buckets, split.owner, split.tar_size), GZIP_LEVEL) != raw:
            return self._unreproducible(
                repo, state, last_modified, raw, f"not reproducible with gzip -{GZIP_LEVEL} -n"
            )

        dict_id = self.state["dict"]
        zdict = self.zstd_dict()
        ids = []
        new_objects = new_bytes = 0
        for bucket in buckets:
            object_id = content_id(bucket)
            ids.append(object_id)
            path = self.root / object_path(dict_id, object_id)
            if not path.exists():
                data = zstd.compress(bucket, level=OBJECT_LEVEL, zstd_dict=zdict)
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
            cut_below=chunking.cut_below,
            families=chunking.families,
            hot=self.state["hot"],
            zstd_dict=dict_id,
            objects=ids,
        )
        manifest_id, data = manifest.compressed()
        write_atomic(self.root / manifest_path(manifest_id), data)
        rs["manifests"] = (rs["manifests"] + [manifest_id])[-MANIFEST_HISTORY:]
        state.manifest = manifest_id
        self.index.repos[repo] = state
        log(
            f"{repo}: published {digest[:12]} ({len(split.packages)} packages, {len(ids)} buckets), "
            f"{new_objects} new objects ({new_bytes / 1024:.1f} KiB), manifest {len(data) / 1024:.1f} KiB"
        )
        self.record(repo, digest, last_modified, manifest_id, raw)
        self.publish_patches(repo, raw, tar, manifest, manifest_id, len(data), make=patches)
        return state

    def bucket_cost(self, manifest: Manifest, manifest_size: int, old_manifest_id: str | None) -> int:
        """Bytes a client on the old version downloads via the bucket path."""
        have: set[str] = set()
        if old_manifest_id and (path := self.root / manifest_path(old_manifest_id)).exists():
            have = set(Manifest.from_compressed(old_manifest_id, path.read_bytes()).objects)
        return manifest_size + sum(
            (self.root / object_path(manifest.zstd_dict, i)).stat().st_size for i in set(manifest.objects) - have
        )

    def publish_patches(
        self,
        repo: str,
        raw: bytes,
        tar: bytes,
        manifest: Manifest,
        manifest_id: str,
        manifest_size: int,
        *,
        make: bool = True,
    ) -> None:
        """Publish patches to this version from recent versions, and remember this one.

        With make=False (bulk imports of history) the version is only remembered.
        """
        rs = self.repo_state(repo)
        keep = self.state["settings"]["patch_versions"]
        if keep <= 0:
            return
        previous = [v for v in rs["versions"] if v["sha256"] != manifest.sha256]
        written = skipped = total = 0
        new_norm = normalize(tar) if make else b""
        for version in reversed(previous[-keep:] if make else []):
            old_path = self.history_db(repo, version["sha256"])
            if not old_path.exists():
                continue
            header = PatchHeader(
                from_sha256=version["sha256"],
                to_sha256=manifest.sha256,
                to_size=manifest.size,
                owner=manifest.owner,
                gzip_level=manifest.gzip_level,
                last_modified=manifest.last_modified,
                window_log=0,
            )
            try:
                data = make_patch(self.normalized(repo, version["sha256"]), new_norm, header, PATCH_LEVEL)
            except (PatchError, OSError, EOFError) as e:
                log(f"{repo}: no patch from {version['sha256'][:12]}: {e}")
                continue
            if len(data) >= self.bucket_cost(manifest, manifest_size, version.get("manifest")):
                skipped += 1  # the bucket path is cheaper for clients this far behind
                continue
            write_atomic(self.root / patch_path(repo, version["sha256"], manifest.sha256), data)
            written += 1
            total += len(data)
        if written or skipped:
            log(f"{repo}: {written} patches ({total / 1024:.1f} KiB), {skipped} skipped as larger than buckets")
        # Only patches to the current version are useful; a client that read
        # the previous index.json just falls back to the buckets.
        current = f"-{manifest.sha256[:16]}.pdp"
        for path in (self.root / "patches" / repo).glob("*.pdp"):
            if not path.name.endswith(current):
                path.unlink(missing_ok=True)

        write_atomic(self.history_db(repo, manifest.sha256), raw)
        if make:
            write_atomic(self.history_norm(repo, manifest.sha256), zstd.compress(new_norm, NORM_LEVEL))
        rs["versions"] = previous + [{"sha256": manifest.sha256, "manifest": manifest_id}]
        for old in rs["versions"][:-keep]:
            self.history_db(repo, old["sha256"]).unlink(missing_ok=True)
            self.history_norm(repo, old["sha256"]).unlink(missing_ok=True)
        rs["versions"] = rs["versions"][-keep:]

    def republish(self) -> None:
        """Publish the current databases again, e.g. after retraining."""
        for repo, rs in self.state["repos"].items():
            path = self.local_db(repo)
            if path.exists():
                self.publish(repo, path.read_bytes(), rs["last_modified"], force=True)

    def gc(self, keep: int | None = None, days: float | None = None) -> None:
        """Delete versions older than `days` (or all but the last `keep` per repo).

        What stays: every version published in the last `days` days, plus the
        one that was current when that period began (so any time in it can be
        rebuilt), and the current version. Then everything those versions
        reference. The published history is pruned to match; the private
        archive log keeps a line for every version ever published.
        """
        cutoff = time.time() - days * 86400 if days is not None else None
        live: set[Path] = set()
        manifests: set[str] = set()
        live_objects: set[tuple[str, str]] = set()  # (dictionary, object id): far cheaper than paths
        for repo, rs in self.state["repos"].items():
            versions = self.archive_log(repo, pruned=True)
            if cutoff is not None:
                before = [v for v in versions if v.time < cutoff]
                kept = before[-1:] + [v for v in versions if v.time >= cutoff]
            else:
                kept = versions[-keep:] if keep else versions
            if kept:
                rs["history_since"] = kept[0].time
            manifests.update(v.manifest for v in kept if v.manifest)
            live.update(self.root / v.raw for v in kept if v.raw)
            current = self.index.repos.get(repo)
            if current and current.manifest:
                manifests.add(current.manifest)
            rs["manifests"] = [m for m in rs["manifests"] if m in manifests]
        for manifest_id in manifests:
            path = self.root / manifest_path(manifest_id)
            if not path.exists():
                continue
            live.add(path)
            m = Manifest.from_compressed(manifest_id, path.read_bytes())
            live.add(self.root / dict_path(m.zstd_dict))
            if m.hot:
                live.add(self.root / hot_path(m.hot))
            live_objects.update((m.zstd_dict, i) for i in m.objects)
        if self.state["dict"]:
            live.add(self.root / dict_path(self.state["dict"]))
        if self.state["hot"]:
            live.add(self.root / hot_path(self.state["hot"]))
        targets = {state.sha256[:16] for state in self.index.repos.values()}
        live.update(p for p in self.root.glob("patches/*/*.pdp") if p.stem.split("-")[-1] in targets)

        removed = freed = 0
        for pattern in ("manifests/*", "dicts/*", "hot/*", "objects/*/*/*", "patches/*/*", "raw/*/*"):
            for path in self.root.glob(pattern):
                if pattern.startswith("objects/"):
                    used = (path.parent.parent.name, path.name.removesuffix(".zst")) in live_objects
                else:
                    used = path in live
                if not used:
                    freed += path.stat().st_size
                    path.unlink()
                    removed += 1
        for top in ("objects", "raw", "patches"):
            for d in sorted(self.root.glob(f"{top}/**/"), reverse=True):
                if d != self.root / top and not any(d.iterdir()):
                    d.rmdir()
        for repo in self.state["repos"]:
            self.publish_history(repo)
        log(f"gc: removed {removed} files ({freed / 1024 / 1024:.1f} MiB)")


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
    store = _open_store(args.out)
    fetched = {}
    for repo in args.repos:
        url = args.mirror.replace("$repo", repo).replace("$arch", ARCH) + f"/{repo}.db"
        rs = store.repo_state(repo)
        result = fetch_db(url, rs["last_modified"] if repo in store.index.repos else None)
        if result is None:
            log(f"{repo}: not modified")
        else:
            fetched[repo] = result
    for repo, (raw, _) in fetched.items():
        write_atomic(store.local_db(repo), raw)  # so a first dictionary is trained on all repos
    for repo, (raw, last_modified) in fetched.items():
        store.publish(repo, raw, last_modified)
        store.repo_state(repo)["last_modified"] = last_modified
    store.save()
    if args.keep:
        store.gc(keep=args.keep)
        store.save()
    return _report_unreproducible(store)


def _report_unreproducible(store: Store) -> int:
    """Exit status 3 when a non-empty version could not be rebuilt from buckets.

    Such versions are still published (whole, in raw/), but it means the
    official database format or compression changed, which needs a look.
    """
    if not store.unreproducible:
        return 0
    log(f"ERROR: {len(store.unreproducible)} version(s) could not be reproduced (see `pacdelta-server raw`)")
    return EXIT_UNREPRODUCIBLE


def cmd_import(args) -> int:
    store = _open_store(args.out)
    if store.state["dict"] is None:
        for path in args.files:  # so a first dictionary is trained on all repos
            store.repo_state(path.name.removesuffix(".db"))
            write_atomic(store.local_db(path.name.removesuffix(".db")), path.read_bytes())
    for path in args.files:
        repo = path.name.removesuffix(".db")
        mtime = args.mtime if args.mtime is not None else int(path.stat().st_mtime)
        store.publish(repo, path.read_bytes(), mtime, patches=not args.no_patches)
        store.repo_state(repo)["last_modified"] = mtime
    store.save()
    return _report_unreproducible(store)


def cmd_config(args) -> int:
    store = _open_store(args.out)
    settings = store.state["settings"]
    for item in args.set or []:
        key, _, value = item.partition("=")
        if key not in DEFAULT_SETTINGS:
            raise SystemExit(f"error: unknown setting {key!r} (known: {', '.join(DEFAULT_SETTINGS)})")
        settings[key] = type(DEFAULT_SETTINGS[key])(json.loads(value))
    for key, value in settings.items():
        print(f"{key} = {json.dumps(value)}")
    if args.set:
        store.save()
    return 0


def cmd_train(args) -> int:
    store = _open_store(args.out)
    if args.dict:
        store.train_dict()
    if args.hot:
        store.train_hot()
    store.republish()
    store.save()
    return 0


def cmd_gc(args) -> int:
    if (args.keep is None) == (args.days is None):
        raise SystemExit("error: give one of --days or --keep")
    store = _open_store(args.out)
    store.gc(keep=args.keep, days=args.days)
    store.save()
    return 0


def cmd_history(args) -> int:
    store = _open_store(args.out)
    for repo in sorted(store.state["repos"]):
        store.fill_sizes(repo)
        store.publish_history(repo)
        log(f"{repo}: history of {len(store.archive_log(repo))} versions")
    return 0


def cmd_raw(args) -> int:
    """List versions kept whole in raw/; exit 3 if any is there for a reason other than being empty."""
    store = _open_store(args.out)
    bad = 0
    for repo in sorted(store.state["repos"]):
        for version, reason in store.raw_versions(repo):
            if reason == EMPTY and not args.all:
                continue
            bad += reason != EMPTY
            when = time.strftime("%Y-%m-%d %H:%M", time.gmtime(version.time))
            print(f"{repo:18} {when}  {version.sha256[:16]}  {reason}")
    if bad:
        log(f"{bad} version(s) not reproducible")
    return EXIT_UNREPRODUCIBLE if bad else 0


_stores: list[Store] = []


def _open_store(root: Path) -> Store:
    store = Store(root)
    _stores.append(store)  # closed by main()
    return store


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pacdelta-server", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("update", help="fetch databases from a mirror and publish them")
    p.add_argument("out", type=Path, help="output directory (served as static files)")
    p.add_argument("--mirror", default=DEFAULT_MIRROR, help="mirror URL with $repo and $arch (default: %(default)s)")
    p.add_argument("--repos", default=",".join(DEFAULT_REPOS), type=lambda s: s.split(","))
    p.add_argument(
        "--keep", type=int, default=0, help="after updating, garbage-collect all but the last N manifests per repo"
    )
    p.set_defaults(func=cmd_update)

    p = sub.add_parser("import", help="publish local database files (REPO.db), oldest first")
    p.add_argument("out", type=Path)
    p.add_argument("files", type=Path, nargs="+")
    p.add_argument("--mtime", type=int, help="Last-Modified of the official files (default: each file's mtime)")
    p.add_argument("--no-patches", action="store_true", help="don't build patches (bulk imports of history)")
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("config", help="show or change layout settings (applied on the next publish or train)")
    p.add_argument("out", type=Path)
    p.add_argument("--set", action="append", metavar="KEY=VALUE")
    p.set_defaults(func=cmd_config)

    p = sub.add_parser("train", help="retrain the dictionary and/or hot list and republish")
    p.add_argument("out", type=Path)
    p.add_argument("--dict", action="store_true", help="train a new zstd dictionary")
    p.add_argument("--hot", action="store_true", help="recompute the hot list from the change history")
    p.set_defaults(func=cmd_train)

    p = sub.add_parser("history", help="regenerate the published history from the archive log")
    p.add_argument("out", type=Path)
    p.set_defaults(func=cmd_history)

    p = sub.add_parser("raw", help="list versions kept whole because they could not be split (exit 3 if not empty)")
    p.add_argument("out", type=Path)
    p.add_argument("--all", action="store_true", help="also list empty databases")
    p.set_defaults(func=cmd_raw)

    p = sub.add_parser("gc", help="delete old versions and the files only they use")
    p.add_argument("out", type=Path)
    p.add_argument("--days", type=float, help="keep the versions of the last N days (e.g. 365)")
    p.add_argument("--keep", type=int, help="keep only the last N versions per repository")
    p.set_defaults(func=cmd_gc)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    finally:
        while _stores:
            _stores.pop().close()


if __name__ == "__main__":
    sys.exit(main())
