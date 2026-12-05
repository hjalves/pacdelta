#!/usr/bin/env python3
"""Replay hourly database snapshots for clients that sync at different intervals.

Usage: replay_hourly.py OUT START_DIR HOURLY_DIR [INTERVAL_HOURS...]

OUT must be a server directory that already published START_DIR (a daily
snapshot directory with core.db, extra.db and multilib.db) and was trained,
e.g. with tools/replay.py or `pacdelta-server import` + `train`.

HOURLY_DIR holds files named YYYYMMDD-HHMM.<repo>.x86_64.db (as on
https://pub.archpkg.org/archlinux-hourly/), each a new version of one
repository. Every simulated hour, the server publishes the versions that
appeared, then each client whose interval has elapsed syncs. Clients start
with the databases from START_DIR. Default intervals: 1, 6 and 24 hours.
"""

import datetime
import re
import shutil
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pacdelta import client, server

REPOS = ("core", "extra", "multilib")
NAME = re.compile(r"(\d{8}-\d{4})\.(core|extra|multilib)\.x86_64\.db$")


def parse_time(stamp: str) -> datetime.datetime:
    return datetime.datetime.strptime(stamp, "%Y%m%d-%H%M").replace(tzinfo=datetime.UTC)


def main():
    out, start, hourly = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
    intervals = [int(h) for h in sys.argv[4:]] or [1, 6, 24]

    events = sorted((parse_time(m.group(1)), m.group(2), p) for p in hourly.iterdir() if (m := NAME.match(p.name)))
    first = events[0][0].replace(minute=0)
    last = events[-1][0]
    work = out.parent / f"{out.name}-hourly-clients"
    shutil.rmtree(work, ignore_errors=True)
    clients = {}
    for h in intervals:
        dbpath = work / f"every-{h}h" / "sync"
        dbpath.mkdir(parents=True)
        for r in REPOS:
            shutil.copy(start / f"{r}.db", dbpath / f"{r}.db")
        clients[h] = {
            "dbpath": dbpath,
            "cache": work / f"every-{h}h" / "cache",
            "bytes": 0,
            "requests": 0,
            "full": 0,
            "syncs": 0,
            "updates": 0,
            "patches": 0,
        }
    # Warm the caches (dictionary, hot list) so they don't count as daily cost.
    for c in clients.values():
        cl = client.Client(out.as_uri(), c["dbpath"], None, c["cache"])
        index, _ = cl.fetch_index()
        for r in REPOS:
            assert cl.sync_repo(r, index).status in ("current", "patch", "delta")

    pending = list(events)
    tick = first
    hours = 0
    while tick <= last + datetime.timedelta(hours=1):
        tick += datetime.timedelta(hours=1)
        hours += 1
        due = [e for e in pending if e[0] < tick]
        pending = [e for e in pending if e[0] >= tick]
        by_time = defaultdict(list)
        for when, repo, path in due:
            by_time[when].append((repo, path))
        for when, items in sorted(by_time.items()):
            staging = out.parent / f"{out.name}-staging"
            shutil.rmtree(staging, ignore_errors=True)
            staging.mkdir()
            for repo, path in items:
                shutil.copy(path, staging / f"{repo}.db")
            server.main(
                [
                    "import",
                    str(out),
                    *(str(staging / f"{r}.db") for r, _ in items),
                    "--mtime",
                    str(int(when.timestamp())),
                ]
            )
        for h, c in clients.items():
            if hours % h:
                continue
            cl = client.Client(out.as_uri(), c["dbpath"], None, c["cache"])
            index, index_size = cl.fetch_index()
            c["bytes"] += index_size
            c["requests"] += 1
            c["syncs"] += 1
            for r in REPOS:
                result = cl.sync_repo(r, index)
                assert result.status in ("current", "patch", "delta"), result
                if result.status == "patch":
                    c["patches"] += 1
                if result.status in ("patch", "delta"):
                    c["bytes"] += result.downloaded
                    c["requests"] += result.requests
                    c["full"] += result.size
                    c["updates"] += 1
    days = hours / 24
    print(f"{days:.1f} days, {len(events)} repository updates")
    for h, c in clients.items():
        print(
            f"every {h:2}h: {c['bytes'] / days / 1024:6.0f} KiB/day in {c['requests'] / days:5.0f} requests/day "
            f"({c['syncs'] / days:.0f} syncs, {c['updates'] / days:.1f} db updates/day, "
            f"{c['patches'] / max(c['updates'], 1):.0%} by patch); "
            f"full downloads would be {c['full'] / days / 1024:.0f} KiB/day"
        )


if __name__ == "__main__":
    main()
