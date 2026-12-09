#!/usr/bin/env python3
"""Write status.json for the pacdelta status page (delta-status.archpkg.org).

Reads a pacdelta-server store without locking it (every file the server
writes is replaced atomically) and writes one JSON file for index.html:

    status.py /srv/www/pacdelta /srv/www/delta-status \
        --cache /var/lib/pacdelta-status/cache.json \
        --mirror 'https://mirror.example/archlinux/$repo/os/$arch'

What it costs is cached in --cache: package counts (one parse per database
version), and per version the bytes a client already on the previous version
downloads to get it (the patch when there was one, else the new buckets).
With --mirror it also checks each database's Last-Modified upstream, so the
page can tell when the server is behind.
"""

from __future__ import annotations

import argparse
import email.utils
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from pacdelta import __version__
from pacdelta.db import UnsupportedDatabase, gzip_decompress, split_tar
from pacdelta.manifest import FormatError, Manifest, manifest_path, object_path, patch_path

DAY = 86400
DAYS = 30  # days of daily activity on the page
RECENT = 40  # versions in the "recent versions" list
CACHE_FORMAT = 1
# Top-level directories of the store, as the page groups them.
AREAS = {
    "objects": "Buckets (objects/)",
    "manifests": "Manifests",
    "history": "Public history",
    "patches": "Patches",
    "raw": "Raw databases",
    "dicts": "Dictionary",
    "hot": "Hot list",
    ".pacdelta": "Server state (private)",
}


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text())
    except OSError, ValueError:
        return default


def write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_bytes(data)
    tmp.chmod(0o644)
    os.replace(tmp, path)


def archive_log(root: Path, repo: str, since: int | None) -> list[dict]:
    """Versions of a repo, oldest first, as Store.archive_log() sees them (not pruned by gc)."""
    versions: dict[tuple[int, str], dict] = {}
    path = root / ".pacdelta" / "archive" / f"{repo}.jsonl"
    for line in path.read_text().splitlines() if path.exists() else []:
        e = json.loads(line)
        e["when"] = e["time"] if e["time"] is not None else e["published"]
        key = (e["when"], e["sha256"])
        versions.pop(key, None)  # republished: keeps its place, newest manifest
        versions[key] = e
    return sorted((e for e in versions.values() if since is None or e["when"] >= since), key=lambda e: e["when"])


class Costs:
    """Manifest objects, object sizes and package counts, cached between runs."""

    def __init__(self, root: Path, cache: dict):
        self.root = root
        self.cache = cache
        self.cache.setdefault("packages", {})  # sha256 -> package count
        self.cache.setdefault("update", {})  # "<from sha256>-<to sha256>" -> [bytes, "patch"|"buckets"]
        self._manifests: dict[str, Manifest | None] = {}

    def manifest(self, manifest_id: str | None) -> Manifest | None:
        if manifest_id is None:
            return None
        if manifest_id not in self._manifests:
            try:
                data = (self.root / manifest_path(manifest_id)).read_bytes()
                self._manifests[manifest_id] = Manifest.from_compressed(manifest_id, data)
            except OSError, FormatError:
                self._manifests[manifest_id] = None
        return self._manifests[manifest_id]

    def manifest_size(self, manifest_id: str) -> int:
        try:
            return (self.root / manifest_path(manifest_id)).stat().st_size
        except OSError:
            return 0

    def packages(self, sha: str, db: Path) -> int | None:
        """Package count of the server's current copy of a database (cached by sha256)."""
        if sha in self.cache["packages"]:
            return self.cache["packages"][sha]
        try:
            count = len(split_tar(gzip_decompress(db.read_bytes())).packages)
        except OSError, EOFError, UnsupportedDatabase:
            count = 0 if db.exists() else None
        if count is not None:
            self.cache["packages"][sha] = count
        return count

    def update(self, repo: str, old: dict, new: dict) -> tuple[int, str] | None:
        """Bytes a client on `old` downloads to get `new`, and how ("patch" or "buckets").

        Patches only exist to the current version, so they're remembered the
        first time they are seen; otherwise it's the bucket path: the new
        manifest plus the objects the old version doesn't have.
        """
        key = f"{old['sha256']}-{new['sha256']}"
        cached = self.cache["update"].get(key)
        if cached and cached[1] == "patch":
            return tuple(cached)
        patch = self.root / patch_path(repo, old["sha256"], new["sha256"])
        if patch.exists():
            result = (patch.stat().st_size, "patch")
        elif cached:
            return tuple(cached)
        else:
            new_manifest = self.manifest(new.get("manifest"))
            if new_manifest is None:
                return None  # in raw/: clients download it whole
            old_manifest = self.manifest(old.get("manifest"))
            have = set(old_manifest.objects) if old_manifest else set()
            total = self.manifest_size(new["manifest"])
            for object_id in set(new_manifest.objects) - have:
                try:
                    total += (self.root / object_path(new_manifest.zstd_dict, object_id)).stat().st_size
                except OSError:
                    pass
            result = (total, "buckets")
        self.cache["update"][key] = list(result)
        return result


def upstream_last_modified(mirror: str, repo: str, arch: str) -> tuple[int | None, str | None]:
    url = mirror.replace("$repo", repo).replace("$arch", arch).rstrip("/") + f"/{repo}.db"
    request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": f"pacdelta-status/{__version__}"})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            value = response.headers.get("Last-Modified")
            return (int(email.utils.parsedate_to_datetime(value).timestamp()) if value else None), None
    except (urllib.error.URLError, OSError, ValueError) as e:
        return None, str(getattr(e, "reason", e))


def _systemctl_show(unit: str, props: list[str]) -> dict[str, object]:
    try:
        out = subprocess.run(
            ["systemctl", "show", "--timestamp=unix", unit, *(f"-p{p}" for p in props)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        ).stdout
    except OSError, subprocess.TimeoutExpired:
        return {}
    info: dict[str, object] = {}
    for line in out.splitlines():
        key, _, value = line.partition("=")
        if value.startswith("@"):
            info[key] = int(value[1:])
        elif value.isdigit():
            info[key] = int(value)
        elif value and value != "n/a":
            info[key] = value
    return info


def unit_info(unit: str) -> dict | None:
    """State of a oneshot service and of the timer that starts it (None without systemd)."""
    info = _systemctl_show(
        unit, ["ActiveState", "Result", "ExecMainStatus", "ExecMainStartTimestamp", "ExecMainExitTimestamp"]
    )
    if not info:
        return None
    # `systemctl show` prints timer times as text; list-timers has them in microseconds
    timer = unit.removesuffix(".service") + ".timer"
    try:
        out = subprocess.run(
            ["systemctl", "list-timers", "--all", "--output=json", timer],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        ).stdout
        timers = json.loads(out or "[]")
    except OSError, subprocess.TimeoutExpired, ValueError:
        timers = []
    for t in timers:
        if t.get("unit") == timer:
            for key, name in (("next", "next"), ("last", "last_trigger")):
                if t.get(key):
                    info[name] = t[key] // 1_000_000
    return info


def storage(root: Path) -> dict:
    areas = []
    for name, label in AREAS.items():
        files = apparent = disk = 0
        for dirpath, _, filenames in os.walk(root / name):
            for filename in filenames:
                try:
                    st = os.lstat(os.path.join(dirpath, filename))
                except OSError:
                    continue
                files += 1
                apparent += st.st_size
                disk += st.st_blocks * 512
        areas.append({"name": name, "label": label, "files": files, "bytes": apparent, "disk": disk})
    usage = shutil.disk_usage(root)
    return {"areas": areas, "filesystem": {"total": usage.total, "used": usage.used, "free": usage.free}}


def repo_status(root: Path, repo: str, entry: dict, state: dict, costs: Costs, now: int) -> tuple[dict, list[dict]]:
    rs = state["repos"].get(repo, {})
    log = archive_log(root, repo, rs.get("history_since"))
    current = log[-1] if log and log[-1]["sha256"] == entry["sha256"] else None
    manifest = costs.manifest(entry.get("manifest"))

    # bytes to update from the previous version, for every version of the last DAYS days
    versions = []
    for old, new in zip([None, *log], log):
        if new["when"] < now - (DAYS + 1) * DAY:
            continue
        update = costs.update(repo, old, new) if old else None
        versions.append(
            {
                "repo": repo,
                "time": new["time"],
                "published": new["published"],
                "sha256": new["sha256"],
                "size": new.get("size"),
                "update": update[0] if update else None,
                "via": update[1] if update else ("raw" if new.get("raw") else None),
                "reason": new.get("reason"),
            }
        )

    patches = list((root / "patches" / repo).glob("*.pdp"))
    raw = [
        {"sha256": e["sha256"], "time": e["when"], "reason": e.get("reason") or "unknown"} for e in log if e.get("raw")
    ]
    return {
        "repo": repo,
        "sha256": entry["sha256"],
        "size": entry["size"],
        "manifest": entry.get("manifest"),
        "packages": costs.packages(entry["sha256"], root / ".pacdelta" / f"{repo}.db"),
        "buckets": len(manifest.objects) if manifest else None,
        "last_modified": rs.get("last_modified"),
        "published": current["published"] if current else None,
        "versions": {
            "day": sum(e["when"] >= now - DAY for e in log),
            "week": sum(e["when"] >= now - 7 * DAY for e in log),
            "month": sum(e["when"] >= now - DAYS * DAY for e in log),
            "kept": len(log),
            "since": log[0]["when"] if log else None,
        },
        "patches": {"count": len(patches), "bytes": sum(p.stat().st_size for p in patches)},
        "latest_update": versions[-1]["update"] if versions and current else None,
        "latest_via": versions[-1]["via"] if versions and current else None,
        "raw": raw,
    }, versions


def build(root: Path, cache: dict, mirror: str | None, units: list[str]) -> dict:
    now = int(time.time())
    index = read_json(root / "index.json")
    state = read_json(root / ".pacdelta" / "state.json")
    if index is None or state is None:
        raise SystemExit(f"{root}: not a pacdelta-server store")
    costs = Costs(root, cache)

    repos, versions = [], []
    for repo, entry in index["repos"].items():
        status, repo_versions = repo_status(root, repo, entry, state, costs, now)
        if mirror:
            status["upstream"], status["upstream_error"] = upstream_last_modified(mirror, repo, index["arch"])
        repos.append(status)
        versions.extend(repo_versions)
    versions.sort(key=lambda v: (v["published"], v["repo"]))

    # daily activity (UTC days, oldest first)
    today = now - now % DAY
    days = []
    for i in range(DAYS - 1, -1, -1):
        start = today - i * DAY
        in_day = [v for v in versions if start <= (v["time"] or v["published"]) < start + DAY]
        by_repo: dict[str, int] = {}
        for v in in_day:
            by_repo[v["repo"]] = by_repo.get(v["repo"], 0) + 1
        days.append(
            {
                "day": time.strftime("%Y-%m-%d", time.gmtime(start)),
                "versions": by_repo,
                # what a client following every version downloads, vs whole databases
                "delta": sum(v["update"] if v["update"] is not None else (v["size"] or 0) for v in in_day),
                "full": sum(v["size"] or 0 for v in in_day),
            }
        )

    def file_time(path: Path) -> int | None:
        try:
            return int(path.stat().st_mtime)
        except OSError:
            return None

    return {
        "format": 1,
        "generated": now,
        "pacdelta": __version__,
        "arch": index["arch"],
        "index_updated": index.get("updated"),
        "mirror": mirror,
        "dict": {"id": state.get("dict"), "time": file_time(root / "dicts" / f"{state.get('dict')}.zdict")},
        "hot": {"id": state.get("hot"), "time": file_time(root / "hot" / f"{state.get('hot')}.zst")},
        "settings": state.get("settings", {}),
        "repos": repos,
        "days": days,
        "recent": versions[-RECENT:][::-1],
        "storage": storage(root),
        "units": {unit: unit_info(unit) for unit in units},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("store", type=Path, help="pacdelta-server directory")
    parser.add_argument("out", type=Path, help="directory to write status.json to")
    parser.add_argument("--cache", type=Path, help="cache file (default: <out>/.cache.json)")
    parser.add_argument("--mirror", help="mirror URL with $repo/$arch, to compare Last-Modified")
    parser.add_argument(
        "--unit",
        action="append",
        default=None,
        help="systemd unit to report (repeatable; default: pacdelta-update.service, pacdelta-train.service)",
    )
    args = parser.parse_args(argv)
    units = args.unit or ["pacdelta-update.service", "pacdelta-train.service"]
    cache_path = args.cache or args.out / ".cache.json"

    cache = read_json(cache_path, {})
    if cache.get("format") != CACHE_FORMAT:
        cache = {"format": CACHE_FORMAT}
    # The cache only grows by a few numbers per database version: no pruning.
    status = build(args.store, cache, args.mirror, units)

    args.out.mkdir(parents=True, exist_ok=True)
    write_atomic(args.out / "status.json", (json.dumps(status, separators=(",", ":")) + "\n").encode())
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(cache_path, json.dumps(cache, separators=(",", ":")).encode())
    return 0


if __name__ == "__main__":
    sys.exit(main())
