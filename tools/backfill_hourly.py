#!/usr/bin/env python3
"""Import the history of an hourly database archive into a pacdelta store.

Usage: backfill_hourly.py OUT [--base URL] [--repos core,extra,multilib]
                           [--since YYYY-MM-DD] [--until YYYY-MM-DD]

Reads an archive laid out like https://pub.archpkg.org/archlinux-hourly/:
one directory per day with an index.json listing files named
YYYYMMDD-HHMM.<repo>.x86_64.db, where each file's "mtime" is the official
database's Last-Modified. Versions are published oldest first without
patches (they would be replaced by the next version anyway), one file on disk
at a time. The import can be interrupted and resumed: versions not newer than
what the store already has are skipped. The store is locked only while one
version is published, so a running update timer can carry on in between
(give the backfill repositories the timer doesn't update yet).
"""

import argparse
import datetime
import json
import re
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pacdelta.server import Store, log, write_atomic

DEFAULT_BASE = "https://pub.archpkg.org/archlinux-hourly/"
NAME = re.compile(r"^(\d{8}-\d{4})\.([a-z0-9-]+)\.x86_64\.db$")
USER_AGENT = "pacdelta-backfill"


def get(url: str, tries: int = 5) -> bytes:
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=300) as resp:
                return resp.read()
        except OSError as e:
            if attempt == tries - 1:
                raise
            log(f"retrying {url}: {e}")
            time.sleep(10 * (attempt + 1))
    raise AssertionError


def versions(base: str, repos: set[str], since: str | None, until: str | None):
    """Yield (fetch stamp, repo, url, last_modified) oldest first."""
    days = [e["name"].rstrip("/") for e in json.loads(get(base + "index.json")) if e["type"] == "directory"]
    for day in sorted(days):
        if since and day < since:
            continue
        if until and day > until:
            break
        entries = []
        for e in json.loads(get(f"{base}{day}/index.json")):
            m = NAME.match(e["name"])
            if m and m.group(2) in repos:
                mtime = datetime.datetime.fromisoformat(e["mtime"].replace("Z", "+00:00"))
                entries.append((m.group(1), m.group(2), f"{base}{day}/{e['name']}", int(mtime.timestamp())))
        yield from sorted(entries)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("out", type=Path)
    parser.add_argument("--base", default=DEFAULT_BASE)
    parser.add_argument("--repos", default="core,extra,multilib")
    parser.add_argument("--since", help="first day to import (YYYY-MM-DD)")
    parser.add_argument("--until", help="last day to import (YYYY-MM-DD)")
    args = parser.parse_args()
    repos = set(args.repos.split(","))

    pending = list(versions(args.base if args.base.endswith("/") else args.base + "/", repos, args.since, args.until))
    import_versions(args.out, pending, get)


def import_versions(out: Path, pending: list, read, train_on: str = "first") -> None:
    """Publish (stamp, repo, source, last_modified) in order, without patches.

    read(source) returns the database. On an empty store, the dictionary is
    trained on the first (or "last") version of every repository. Versions not
    newer than what the store has are skipped, so an import can be resumed.
    """
    imported = skipped = 0
    started = time.monotonic()
    log(f"{len(pending)} versions listed")

    with Store(out) as store:
        if store.state["dict"] is None:
            for repo in sorted({v[1] for v in pending}):
                mine = [v for v in pending if v[1] == repo]
                sample = mine[0] if train_on == "first" else mine[-1]
                store.repo_state(repo)
                write_atomic(store.local_db(repo), read(sample[2]))
            store.save()

    for stamp, repo, source, last_modified in pending:
        data = None
        while True:
            with Store(out) as store:  # reloads what other writers saved meanwhile
                done = store.state["repos"].get(repo, {}).get("last_modified")
                if done is not None and repo in store.index.repos and last_modified <= done:
                    skipped += 1
                    break
                if data is not None:
                    store.publish(repo, data, last_modified, patches=False)
                    store.repo_state(repo)["last_modified"] = last_modified
                    store.save()
                    imported += 1
                    break
            data = read(source)  # without holding the lock
        if imported and imported % 25 == 0 and data is not None:
            rate = imported / (time.monotonic() - started)
            log(f"progress: {imported + skipped}/{len(pending)} at {stamp} ({rate * 3600:.0f} versions/hour)")
    log(f"done: imported {imported}, skipped {skipped}")


if __name__ == "__main__":
    main()
