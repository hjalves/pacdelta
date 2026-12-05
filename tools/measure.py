#!/usr/bin/env python3
"""Estimate transfer cost of pacdelta updates between database snapshots.

Usage: measure.py SNAPSHOT_DIR... (each containing core.db, extra.db, multilib.db)

For each pair of consecutive snapshots and each bucket count, reports how many
buckets changed and how many bytes a client would download (changed buckets
compressed with zstd, with and without a dictionary trained on the first
snapshot, plus the compressed manifest), compared with the full .db files.
"""

import json
import sys
from compression import zstd
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pacdelta import db  # noqa: E402

REPOS = ("core", "extra", "multilib")
BUCKET_COUNTS = (128, 256, 512, 1024, 2048, 4096)
LEVEL = 19


def load(snapshot: Path):
    out = {}
    for repo in REPOS:
        raw = (snapshot / f"{repo}.db").read_bytes()
        out[repo] = (len(raw), db.split_tar(db.gzip_decompress(raw)).packages)
    return out


def manifest_size(ids: list[str]) -> int:
    return len(zstd.compress(json.dumps(ids).encode(), level=LEVEL))


def main():
    snapshots = [Path(p) for p in sys.argv[1:]]
    loaded = [load(s) for s in snapshots]

    # Train one dictionary per bucket count on the first snapshot's buckets.
    dicts = {}
    for n in BUCKET_COUNTS:
        samples = [b for repo in REPOS for b in db.make_buckets(loaded[0][repo][1], n) if b]
        dicts[n] = zstd.train_dict(samples, 112 * 1024)

    print(f"{'pair':23} {'buckets':>7} {'changed':>8} {'plain KiB':>9} {'dict KiB':>9} {'manif KiB':>9} {'full KiB':>9}")
    totals = {}
    for (a_path, a), (b_path, b) in zip(zip(snapshots, loaded), zip(snapshots[1:], loaded[1:])):
        full = sum(b[r][0] for r in REPOS)
        changed_pkgs = sum(
            len({p.to_bytes() for p in b[r][1]} - {p.to_bytes() for p in a[r][1]}) for r in REPOS
        )
        for n in BUCKET_COUNTS:
            changed = plain = withdict = manifest = 0
            for r in REPOS:
                old = {db.content_id(x) for x in db.make_buckets(a[r][1], n)}
                new = db.make_buckets(b[r][1], n)
                ids = [db.content_id(x) for x in new]
                manifest += manifest_size(ids)
                for bucket, i in zip(new, ids):
                    if i not in old and bucket:
                        changed += 1
                        plain += len(zstd.compress(bucket, level=LEVEL))
                        withdict += len(zstd.compress(bucket, level=LEVEL, zstd_dict=dicts[n]))
            t = totals.setdefault(n, [0, 0, 0, 0, 0, 0])
            for k, v in enumerate((changed, plain, withdict, manifest, full, 1)):
                t[k] += v
            print(
                f"{a_path.name}->{b_path.name[5:]:5} {n:7} {changed:8} {plain/1024:9.1f} "
                f"{withdict/1024:9.1f} {manifest/1024:9.1f} {full/1024:9.1f}  ({changed_pkgs} pkgs)"
            )
    print("\naverages per update:")
    for n, (changed, plain, withdict, manifest, full, count) in totals.items():
        print(
            f"  {n:5} buckets: {changed/count:6.1f} requests, plain {(plain+manifest)/count/1024:7.1f} KiB, "
            f"dict {(withdict+manifest)/count/1024:7.1f} KiB (manifest {manifest/count/1024:.1f}), "
            f"full {full/count/1024:.0f} KiB"
        )


if __name__ == "__main__":
    main()
