#!/usr/bin/env python3
"""Usage statistics of a pacdelta server from its Caddy access log.

Reads Caddy's JSON access log (rotated files too, gzipped or not) and reports,
per day and in total, what pacdelta clients fetched: index checks, patch
updates (hits and misses, with how many versions behind the client was),
bucket updates, full downloads, and the bytes of each, plus crawler and
browser traffic. It answers "are patches worth computing?" with data.

    stats.py [--log FILE ...] [--store /srv/www/pacdelta] [--days 7] [--json]

--store lets it work out each patch's age (versions between the client's
database and the current one) from the store's history; it needs the
pacdelta package (run it with /opt/pacdelta/bin/python).

Clients are counted by (masked address, client version): the log keeps only
the /24 (IPv4) or /48 (IPv6) of an address, so machines behind one network
count as one client.
"""

from __future__ import annotations

import argparse
import collections
import datetime
import glob
import gzip
import json
import re
import sys
from pathlib import Path

DEFAULT_LOG = "/var/log/caddy/delta.archpkg.org.log"
CLIENT_UA = re.compile(r"^pacdelta-client/(\S+)")
BOT_UA = re.compile(r"bot|crawl|spider|slurp|fetch|scan|python-requests|go-http|curl|wget", re.IGNORECASE)
PATCH_URI = re.compile(r"^/patches/([^/]+)/([0-9a-f]{16})-([0-9a-f]{16})\.pdp$")
BOT_NAME = re.compile(r"([A-Za-z][\w.-]*(?:bot|crawler|spider|Slurp)[\w.-]*)", re.IGNORECASE)

# Kinds of client requests, by first path component.
KINDS = {
    "index.json": "index",
    "patches": "patch",
    "manifests": "manifest",
    "objects": "object",
    "dicts": "dict",
    "hot": "hot",
    "history": "history",
    "raw": "raw",
}


def log_files(patterns: list[str]) -> list[Path]:
    files: list[Path] = []
    for pattern in patterns:
        found = glob.glob(pattern)
        if pattern == DEFAULT_LOG or not found:
            # Caddy rolls <name>.log into <name>-<timestamp>.log[.gz]
            stem = pattern.removesuffix(".log")
            found += glob.glob(f"{glob.escape(stem)}-*.log*")
        files += [Path(f) for f in found]
    return sorted(set(files), key=lambda p: p.stat().st_mtime)


def entries(files: list[Path]):
    for path in files:
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", errors="replace") as f:
            for line in f:
                try:
                    e = json.loads(line)
                    r = e["request"]
                except (ValueError, KeyError):
                    continue
                yield e, r


def history_index(store: Path | None) -> dict[str, dict[str, int]]:
    """repo -> {sha256 prefix (16 hex) -> position in that repo's history}."""
    if store is None:
        return {}
    try:
        from pacdelta.manifest import HistoryMonth
    except ImportError:
        raise SystemExit("error: --store needs the pacdelta package: run it with /opt/pacdelta/bin/python") from None

    index: dict[str, dict[str, int]] = {}
    for repo_dir in sorted((store / "history").iterdir()):
        if not repo_dir.is_dir():
            continue
        versions = []
        for month in sorted(repo_dir.glob("*.json.zst")):
            versions += HistoryMonth.from_compressed(month.read_bytes()).versions
        versions.sort(key=lambda v: v.time)
        index[repo_dir.name] = {v.sha256[:16]: i for i, v in enumerate(versions)}
    return index


def new_day() -> dict:
    return {
        "clients": set(),
        "requests": collections.Counter(),  # kind -> count (clients only)
        "bytes": collections.Counter(),  # kind -> bytes (clients only)
        "patch_hit": 0,
        "patch_miss": 0,
        "patch_ages": collections.Counter(),  # age -> hits
        "miss_ages": collections.Counter(),  # age -> misses
        "versions": collections.Counter(),
        "bots": collections.Counter(),  # name -> requests
        "bot_bytes": 0,
        "other": 0,
        "other_bytes": 0,
    }


def collect(files: list[Path], history: dict, since: float | None) -> dict[str, dict]:
    days: dict[str, dict] = collections.defaultdict(new_day)
    for e, r in entries(files):
        ts = e.get("ts", 0)
        if since is not None and ts < since:
            continue
        day = days[datetime.datetime.fromtimestamp(ts, datetime.UTC).strftime("%Y-%m-%d")]
        ua = (r.get("headers", {}).get("User-Agent") or ["-"])[0]
        size = e.get("size", 0) or 0
        status = e.get("status", 0)
        m = CLIENT_UA.match(ua)
        if not m:
            if BOT_UA.search(ua):
                name = BOT_NAME.search(ua)
                day["bots"][name.group(1) if name else ua.split("/")[0][:40]] += 1
                day["bot_bytes"] += size
            else:
                day["other"] += 1
                day["other_bytes"] += size
            continue
        version = m.group(1)
        day["clients"].add((r.get("client_ip") or r.get("remote_ip"), version))
        day["versions"][version] += 1
        uri = r.get("uri", "").split("?")[0]
        kind = KINDS.get(uri.split("/")[1] if uri.count("/") else "", "other")
        day["requests"][kind] += 1
        day["bytes"][kind] += size
        if kind == "patch":
            pm = PATCH_URI.match(uri)
            age = None
            if pm and pm.group(1) in history:
                positions = history[pm.group(1)]
                if pm.group(2) in positions and pm.group(3) in positions:
                    age = positions[pm.group(3)] - positions[pm.group(2)]
            if status == 200:
                day["patch_hit"] += 1
                day["patch_ages"][age if age is not None else "?"] += 1
            else:
                day["patch_miss"] += 1
                day["miss_ages"][age if age is not None else "?"] += 1
    return days


def human(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    raise AssertionError


def merge(days: dict[str, dict]) -> dict:
    total = new_day()
    for d in days.values():
        for key, value in d.items():
            if isinstance(value, set):
                total[key] |= value
            elif isinstance(value, collections.Counter):
                total[key].update(value)
            else:
                total[key] += value
    return total


def ages_text(ages: collections.Counter) -> str:
    if not ages:
        return "-"
    known = sorted(k for k in ages if k != "?")
    parts = [f"{k}:{ages[k]}" for k in known]
    if "?" in ages:
        parts.append(f"?:{ages['?']}")
    return " ".join(parts)


def report(days: dict[str, dict]) -> None:
    print("Per day (pacdelta clients; bucket updates = manifest fetches)")
    header = f"{'day':10}  {'clients':>7}  {'index':>6}  {'patch':>9}  {'buckets':>7}  {'objects':>8}  {'raw':>4}  {'client bytes':>12}  {'bots':>6}  {'bot bytes':>9}"
    print(header)
    print("-" * len(header))
    for name in sorted(days):
        d = days[name]
        req = d["requests"]
        patches = f"{d['patch_hit']}/{d['patch_hit'] + d['patch_miss']}"
        print(
            f"{name:10}  {len(d['clients']):7}  {req['index']:6}  {patches:>9}  {req['manifest']:7}  "
            f"{req['object']:8}  {req['raw']:4}  {human(sum(d['bytes'].values())):>12}  "
            f"{sum(d['bots'].values()):6}  {human(d['bot_bytes']):>9}"
        )
    t = merge(days)
    req, size = t["requests"], t["bytes"]
    print()
    print(f"Total, {len(days)} day(s)")
    print(f"  clients (address /24 or /48 + version): {len(t['clients'])}")
    print(f"  client versions: {', '.join(f'{v} ({n})' for v, n in t['versions'].most_common()) or '-'}")
    print(f"  index checks: {req['index']} ({human(size['index'])})")
    tried = t["patch_hit"] + t["patch_miss"]
    rate = f"{100 * t['patch_hit'] / tried:.0f}%" if tried else "-"
    print(f"  patch requests: {tried}, served {t['patch_hit']} ({rate}), {human(size['patch'])}")
    print(f"    served, by versions behind: {ages_text(t['patch_ages'])}")
    print(f"    missing (client went to buckets), by versions behind: {ages_text(t['miss_ages'])}")
    print(
        f"  bucket updates: {req['manifest']} manifests ({human(size['manifest'])}) + "
        f"{req['object']} objects ({human(size['object'])}) + {req['dict'] + req['hot']} dict/hot "
        f"({human(size['dict'] + size['hot'])})"
    )
    print(f"  history: {req['history']} ({human(size['history'])}), raw: {req['raw']} ({human(size['raw'])})")
    print(f"  all client traffic: {sum(req.values())} requests, {human(sum(size.values()))}")
    print(f"  crawlers: {sum(t['bots'].values())} requests, {human(t['bot_bytes'])}")
    for name, n in t["bots"].most_common(5):
        print(f"    {n:8}  {name}")
    print(f"  browsers and other: {t['other']} requests, {human(t['other_bytes'])}")


def as_json(days: dict[str, dict]) -> dict:
    def plain(d: dict) -> dict:
        out = {}
        for key, value in d.items():
            if isinstance(value, set):
                out[key] = len(value)
            elif isinstance(value, collections.Counter):
                out[key] = {str(k): v for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
            else:
                out[key] = value
        return out

    return {"days": {k: plain(days[k]) for k in sorted(days)}, "total": plain(merge(days))}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--log", action="append", help=f"access log file or glob (default: {DEFAULT_LOG} + rotated)")
    parser.add_argument("--store", type=Path, help="pacdelta store, to tell patch ages (e.g. /srv/www/pacdelta)")
    parser.add_argument("--days", type=int, help="only the last N days")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)
    files = log_files(args.log or [DEFAULT_LOG])
    if not files:
        print("error: no log files found", file=sys.stderr)
        return 1
    since = None
    if args.days:
        since = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=args.days)).timestamp()
    try:
        days = collect(files, history_index(args.store), since)
    except PermissionError as e:
        print(f"error: cannot read {e.filename}: run it with sudo (the log is readable by caddy only)", file=sys.stderr)
        return 1
    if args.json:
        json.dump(as_json(days), sys.stdout, indent=1)
        print()
    else:
        report(days)
    return 0


if __name__ == "__main__":
    sys.exit(main())
