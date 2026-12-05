#!/usr/bin/env python3
"""Replay database history through the real server and client.

Usage: replay.py OUT TRAIN_DAYS SNAPSHOT_DIR...   (snapshots oldest first,
each containing core.db, extra.db and multilib.db; directory names YYYY-MM-DD)

The server imports the first TRAIN_DAYS snapshots, then retrains its
dictionary and hot list. For every later snapshot it publishes the new
databases and a client that has the previous day's databases syncs over
file://. Reports what the client actually downloaded.
"""

import datetime
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pacdelta import client, server

REPOS = ("core", "extra", "multilib")


def mtime(snapshot: Path) -> int:
    day = datetime.date.fromisoformat(snapshot.name)
    return int(datetime.datetime(day.year, day.month, day.day, 12, tzinfo=datetime.UTC).timestamp())


def publish(out: Path, snapshot: Path) -> None:
    server.main(["import", str(out), *(str(snapshot / f"{r}.db") for r in REPOS), "--mtime", str(mtime(snapshot))])


def sync(out: Path, previous: Path, cache: Path) -> tuple[int, int, int]:
    with tempfile.TemporaryDirectory() as tmp:
        dbpath = Path(tmp) / "sync"
        dbpath.mkdir()
        for r in REPOS:
            shutil.copy(previous / f"{r}.db", dbpath / f"{r}.db")
        c = client.Client(out.as_uri(), dbpath, None, cache)
        index, index_size = c.fetch_index()
        total, requests, full = index_size, 1, 0
        for r in REPOS:
            result = c.sync_repo(r, index)
            assert result.status in ("patch", "delta", "current"), result
            assert (dbpath / f"{r}.db").read_bytes() == (Path(out) / ".pacdelta" / f"{r}.db").read_bytes()
            total += result.downloaded
            requests += result.requests
            full += result.size
        return total, requests, full


def main():
    out, train_days, snapshots = Path(sys.argv[1]), int(sys.argv[2]), [Path(p) for p in sys.argv[3:]]
    if out.exists():
        sys.exit(f"{out} exists")
    for snap in snapshots[:train_days]:
        publish(out, snap)
    server.main(["train", str(out), "--dict", "--hot"])

    cache = out.parent / f"{out.name}-client-cache"
    shutil.rmtree(cache, ignore_errors=True)
    # First sync after training also downloads the dictionary and hot list.
    first_total, *_ = sync(out, snapshots[train_days - 1], cache)
    print(f"one-time (dictionary + hot list + layout change): {first_total / 1024:.0f} KiB", flush=True)

    rows = []
    for prev, snap in zip(snapshots[train_days - 1 :], snapshots[train_days:]):
        publish(out, snap)
        total, requests, full = sync(out, prev, cache)
        rows.append((total, requests, full))
        print(
            f"{prev.name} -> {snap.name}: {total / 1024:7.0f} KiB in {requests:4} requests (full {full / 1024:.0f} KiB)",
            flush=True,
        )
    n = len(rows)
    print(
        f"average: {sum(r[0] for r in rows) / n / 1024:.0f} KiB in {sum(r[1] for r in rows) / n:.0f} requests "
        f"per update, vs {sum(r[2] for r in rows) / n / 1024:.0f} KiB for the full databases"
    )


if __name__ == "__main__":
    main()
