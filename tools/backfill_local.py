#!/usr/bin/env python3
"""Import database history from local archive directories into a pacdelta store.

Usage: backfill_local.py OUT SOURCE... [--repos core,extra,multilib]

Each SOURCE is a directory with one subdirectory per day (YYYY-MM-DD) holding
files named YYYYMMDD.<repo>.x86_64.db (daily snapshots) or
YYYYMMDD-HHMM.<repo>.x86_64.db (hourly), as in
https://pub.archpkg.org/archlinux-archive/ and .../archlinux-hourly/. Each
file's modification time must be the official database's Last-Modified.
Limit the days taken from a source with DIR@FIRST..LAST (either may be
empty), e.g.:

    backfill_local.py /srv/www/pacdelta \\
        /srv/pub/archlinux-archive/2026@..2026-11-06 \\
        /srv/pub/archlinux-hourly@2026-11-07..

All versions are published oldest first (by Last-Modified); a version seen
in several sources or days is published once. On an empty store the
dictionary is trained on the newest version of each repository. See
backfill_hourly.py for locking and resuming.
"""

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from backfill_hourly import import_versions

NAME = re.compile(r"^(\d{8}(?:-\d{4})?)\.([a-z0-9-]+)\.x86_64\.db$")
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def scan(source: str, repos: set[str]) -> list[tuple[str, str, Path, int]]:
    directory, _, days = source.partition("@")
    first, _, last = days.partition("..")
    found = []
    for day in sorted(Path(directory).iterdir()):
        if not day.is_dir() or not DAY.match(day.name):
            continue
        if (first and day.name < first) or (last and day.name > last):
            continue
        for path in day.iterdir():
            m = NAME.match(path.name)
            if m and m.group(2) in repos and path.is_file():
                found.append((m.group(1), m.group(2), path, int(path.stat().st_mtime)))
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("out", type=Path)
    parser.add_argument("sources", nargs="+", metavar="SOURCE")
    parser.add_argument("--repos", default="core,extra,multilib")
    args = parser.parse_args()
    repos = set(args.repos.split(","))
    pending = [v for source in args.sources for v in scan(source, repos)]
    # Oldest first; ties (the same version in several places) are skipped on import.
    pending.sort(key=lambda v: (v[3], v[1], v[0]))
    import_versions(args.out, pending, Path.read_bytes, train_on="last")


if __name__ == "__main__":
    main()
