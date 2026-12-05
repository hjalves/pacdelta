#!/usr/bin/env python3
"""Compare bucket layout strategies on database history.

Usage: layout_research.py CACHE_DIR SNAPSHOT_DIR...   (snapshots oldest first)

Snapshots are split into a training part (older) and a test part (the last
TEST_DAYS transitions). Strategies may learn from the training snapshots only;
they are scored on the test transitions as an always-up-to-date daily client
would see them: bytes of changed buckets (estimated as the sum of per-package
zstd sizes with a dictionary) plus the manifest.
"""

import hashlib
import math
import pickle
import re
import sys
from collections import Counter, defaultdict
from compression import zstd
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from pacdelta import db  # noqa: E402

REPO = "extra"
TEST_DAYS = int(__import__("os").environ.get("TEST_DAYS", 14))
ID_BYTES = 9  # one 64-bit bucket id in the manifest, compressed (approx.)


def field(desc: bytes, key: bytes) -> list[bytes]:
    m = re.search(rb"(?:^|\n)%" + key + rb"%\n(.*?)(?:\n\n|\n?$)", desc, re.S)
    return m.group(1).split(b"\n") if m else []


def load(cache: Path, snapshots: list[Path]):
    cache.mkdir(parents=True, exist_ok=True)
    out = []
    for snap in snapshots:
        cp = cache / f"{snap.name}-{REPO}.pickle"
        if not cp.exists():
            split = db.split_tar(db.gzip_decompress((snap / f"{REPO}.db").read_bytes()))
            pkgs = {}
            for p in split.packages:
                data = p.to_bytes()
                desc = p.entries[1].contents
                pkgs[p.name.decode()] = dict(
                    base=field(desc, b"BASE")[0].decode(),
                    packager=(field(desc, b"PACKAGER") or [b""])[0].decode(),
                    depends=[d.decode() for d in field(desc, b"DEPENDS")],
                    makedepends=[d.decode() for d in field(desc, b"MAKEDEPENDS")],
                    h=hashlib.sha256(data).digest()[:12],
                    data=data,
                )
            cp.write_bytes(pickle.dumps(pkgs))
        out.append(pickle.loads(cp.read_bytes()))
    return out


class Sizes:
    """Per-package compressed size with a dictionary, memoized by content."""

    def __init__(self, train_snap):
        samples = [p["data"] for p in train_snap.values()]
        self.zdict = zstd.train_dict(samples, 112 * 1024)
        self.memo = {}

    def __call__(self, p) -> int:
        h = p["h"]
        if h not in self.memo:
            # per-package size minus frame overhead approximates its share of a bucket
            self.memo[h] = len(zstd.compress(p["data"], level=19, zstd_dict=self.zdict)) - 6
        return self.memo[h]


def buckets_of(snap, assign) -> dict:
    if hasattr(assign, "prepare"):
        assign.prepare(snap)
    groups = defaultdict(list)
    for name in sorted(snap):
        groups[assign(name, snap[name])].append(name)
    return groups


def bucket_id(snap, names) -> bytes:
    return hashlib.sha256(b"".join(snap[n]["h"] for n in names)).digest()


def evaluate(snaps, strategy, sizes, train_end):
    assign = strategy(snaps[:train_end])
    total = reqs = 0
    nb = []
    for a, b in zip(snaps[train_end - 1 :], snaps[train_end:]):
        ga, gb = buckets_of(a, assign), buckets_of(b, assign)
        old = {bucket_id(a, n) for n in ga.values()}
        nb.append(len(gb))
        for names in gb.values():
            if bucket_id(b, names) not in old:
                total += sum(sizes(b[n]) for n in names)
                reqs += 1
        total += len(gb) * ID_BYTES
    days = len(snaps) - train_end
    return total / days, reqs / days, sum(nb) / days


def hval(s: str) -> int:
    return int.from_bytes(hashlib.blake2b(s.encode(), digest_size=8).digest(), "big")


# --- strategies: take training snapshots, return assign(name, pkg) -> key ----


def by_name_hash(k):
    return lambda train: lambda name, p: hval(name) % k


def by_base_hash(k):
    return lambda train: lambda name, p: hval(p["base"]) % k


def family(base: str) -> str:
    return base.split("-", 1)[0] if "-" in base else ""


def chunked(m: float, hot_min: int = 0, families: bool = False, singletons: bool = False):
    """Content-defined chunks over bases sorted by name.

    A chunk ends after a base whose hash falls below 1/m of the hash space, so
    chunks hold m bases on average and adding/removing a base only affects its
    own chunk. Optional extra boundaries:
      hot_min:    bases that changed in >= hot_min training transitions get a
                  chunk of their own (the client needs this "hot list")
      families:   cut where the name prefix before the first '-' changes
      singletons: every base is its own chunk (lower bound on bytes)
    """
    threshold = int(2**64 / m)

    def strategy(train):
        hot = set()
        if hot_min:
            counts = Counter(b for s in changed_bases(train) for b in s)
            hot = {b for b, c in counts.items() if c >= hot_min}
        cache = {}

        def prepare(snap):
            bases = sorted({p["base"] for p in snap.values()})
            cache.clear()
            key = None
            for i, base in enumerate(bases):
                nxt = bases[i + 1] if i + 1 < len(bases) else None
                if key is None or base in hot:
                    key = base
                cache[base] = key
                if (
                    singletons
                    or hval(base) < threshold
                    or base in hot
                    or (nxt is not None and nxt in hot)
                    or (families and nxt is not None and family(base) != family(nxt))
                ):
                    key = None

        def assign(name, p):
            return cache[p["base"]]

        assign.prepare = prepare
        if hot_min:
            print(f"    hot list: {len(hot)} bases", file=sys.stderr)
        return assign

    return strategy


def changed_bases(train):
    """List of sets of bases changed per training transition."""
    out = []
    for a, b in zip(train, train[1:]):
        ba = defaultdict(set)
        bb = defaultdict(set)
        for n, p in a.items():
            ba[p["base"]].add((n, p["h"]))
        for n, p in b.items():
            bb[p["base"]].add((n, p["h"]))
        out.append({base for base in bb if ba.get(base) != bb[base]})
    return out


def main():
    cache = Path(sys.argv[1])
    snaps = load(cache, [Path(p) for p in sys.argv[2:]])
    train_end = len(snaps) - TEST_DAYS
    print(f"{len(snaps)} snapshots, training on {train_end}, testing {TEST_DAYS} transitions", file=sys.stderr)
    sizes = Sizes(snaps[train_end - 1])
    full = sum(sizes(p) for p in snaps[-1].values())
    print(f"whole db estimate: {full/1024:.0f} KiB")

    strategies = {f"name-hash {k}": by_name_hash(k) for k in (1024, 4096)}
    strategies |= {f"base-hash {k}": by_base_hash(k) for k in (4096, 8192)}
    strategies["per-base (bound)"] = chunked(1, singletons=True)
    for m in (1.5, 2, 3, 4):
        strategies[f"chunk m={m}"] = chunked(m)
        strategies[f"chunk m={m} fam"] = chunked(m, families=True)
        for hot in (2, 4):
            strategies[f"chunk m={m} hot>={hot}"] = chunked(m, hot_min=hot)
            strategies[f"chunk m={m} hot>={hot} fam"] = chunked(m, hot_min=hot, families=True)
    for label, strategy in strategies.items():
        kib, reqs, nb = evaluate(snaps, strategy, sizes, train_end)
        print(f"{label:28} {kib/1024:8.0f} KiB/day {reqs:6.0f} req/day {nb:6.0f} buckets")


if __name__ == "__main__":
    main()
