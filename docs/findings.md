# Findings

Measurements and decisions behind pacdelta's design, from replaying real
history of the official x86_64 `core`, `extra` and `multilib` databases
(daily snapshots from archive.archlinux.org, hourly ones from
https://pub.archpkg.org/archlinux-hourly/). Numbers are from November and
December 2026.

## Goals

1. Fast update checks and database updates over slow, high-latency links
   (LTE), with static file hosting only.
2. Keep every version of the databases from the last year, and let clients
   get any of them (first planned as a server-side record only; published
   since 0.3.0).

## Reproducing the official databases

- An official database is a gzip-compressed ustar archive: per package, a
  `<name>-<ver>-<rel>/` directory entry and a `desc` file, sorted bytewise,
  padded to a 10240-byte record.
- Every entry carries the uid, gid, uname and gname of the developer who ran
  the repo update. These change on most updates, so they are cleared in
  buckets and patches and restored by the client (a header checksum is
  recomputed in bsdtar's format, `%06o\0 `).
- GNU `gzip -6 -n` reproduces the official files byte for byte; Python's
  zlib, at any level, does not. Every snapshot seen so far was reproducible;
  the server checks each one and keeps the ones that aren't as raw files.
- Arch Linux ARM's layout (a separate `depends` file per package) is not
  supported.

## Bucket layout

Splitting `extra` (~15,000 packages, 8.7 MiB) so that a client downloads
little after a typical day of updates. A few hundred packages change per
day, many of them as groups (rebuilds of `python-*`, `haskell-*`, KDE, ...).

Options compared with `tools/layout_research.py`, cost = bytes downloaded per
daily update, replayed over two weeks:

- **Hash buckets** (the original prototype): every change touches a random
  bucket, so related rebuilds touch many buckets.
- **Sorted by pkgbase, content-defined cuts**: neighbours in name order tend
  to change together, and cuts that depend only on the base name keep the
  layout stable when packages are added or removed.
- **Family cuts** (also cut where the prefix before the first `-` changes)
  helped further.
- **Hot list**: pkgbases that change on ≥ 2 distinct days in 4 weeks get a
  bucket of their own, so they don't drag stable neighbours along. Learnt by
  the server from its history.
- **zstd dictionary** (112 KiB, trained on buckets): small buckets compress
  several times better with it.

Daily replay over 14 days with the chosen layout: ~400 KiB and ~290 requests
per update, against 9,060 KiB for the full databases.

### Number of buckets

Fewer buckets means a smaller manifest but bigger buckets. Hourly replay
(Dec 1–4), KiB per day, buckets only:

| buckets in `extra` | every 1 h | every 6 h | every 24 h |
|---|---|---|---|
| ~1,000 | 3198 | 2266 | 1835 |
| ~2,000 | 2290 | 1394 | 1141 |
| ~4,000 | 1932 | 935 | 739 |
| ~7,400 (chosen) | 2135 | 710 | 482 |

More buckets win except for hourly clients, whose cost is dominated by the
manifest (~70 KiB for `extra`, fetched on every update). That is what
patches fix.

## Patches

A zstd `--patch-from` patch between two owner-normalized, uncompressed
archives of `extra`, one version apart:

| | average size | time to make |
|---|---|---|
| level 19 | 8.7 KiB | ~4 s |
| level 9 | 11 KiB | ~0.1 s |
| level 19, owner fields not normalized | 182 KiB | |

The server publishes patches to the current version from each of the last 48
versions (level 19 from the previous one, level 9 for the rest), skipping any
patch larger than what the bucket path would cost.

Update (2026-12-09): measured again on the public server, the level-19 patch
took ~10 s and saved only ~2 KiB over level 9 (4.5 vs 6.5 KiB; level 17 was
pathological at ~87 KiB), and patches from more than ~10 versions back saved
at most 1.5-3x over buckets. Now: 12 versions, all at level 9, and the
normalized archives are cached (`<sha>.tar.zst`, normalizing took ~0.5 s per
version), so an `extra` update costs a few seconds instead of a minute. Only patches to the
current version are kept: keeping all of them would grow by ~250 MB/day.

Hourly replay (Dec 1–4, 88 repository updates) with patches:

| client syncs | KiB/day | requests/day | updates by patch | buckets only |
|---|---|---|---|---|
| every 1 h | 669 | 46 | 100% | 2135 KiB in 965 requests |
| every 6 h | 329 | 10 | 100% | 710 KiB in 427 requests |
| every 24 h | 297 | 3 | 100% | 482 KiB in 401 requests |

Downloading the full databases instead would cost 173 MiB, 35 MiB and
8.9 MiB per day.

## Client fallbacks

current → copy of the same version found locally (checkupdates' database) →
one patch → buckets → full download from a mirror. Every result is checked
against the SHA-256 in `index.json`.

Measured against https://delta.archpkg.org from a home connection
(2026-12-05): a patch for `extra` 2 days old, 198 KiB in 2 requests, 1.6 s.
Buckets for `extra` 15 days old: 2.5 MiB in 2,426 requests; 137 s with curl
`--parallel` over HTTP/1.1, as the front proxy doesn't offer HTTP/2 and curl
then barely parallelizes. With `--parallel-immediate` and 8 connections:
21 s, 6 connections 26 s; 12 or more got connections reset by the proxy.
Since 0.2.0 the client checks which HTTP version served `index.json`: over
HTTP/2 it multiplexes up to 32 transfers on one connection, over HTTP/1.1 it
opens 6 connections right away (the same sync: 26 s). Enabling HTTP/2 on the
front proxy would help more.

About one in four runs also hit a TCP connect that hung for 132 s (the
kernel's SYN retry limit; something on the path drops connection attempts
now and then), and some got TLS errors. Since 0.2.1 the client uses a short
connect timeout and retries any error for objects; the same sync then takes
28–38 s every time. With HTTP/2 enabled on the proxy (2026-12-05), 32
transfers multiplexed on one connection: 11–15 s.

## Archive (goal 2)

Buckets double as the archive: a version is its manifest plus objects, most
of them shared with the previous version. The archive log
(`.pacdelta/archive/<repo>.jsonl`) lists every version with its time, SHA-256
and manifest; it is published per month in `history/`, and
`pacdelta get` rebuilds any version from it. Unreproducible versions
would be published whole in `raw/`.

Rebuilding `extra` as of 2026-12-01 with an empty local directory, through
the HTTP/1.1 front proxy: 8.2 MiB in 7,031 requests, 25 s. Identical to the
copy in the hourly archive.

After importing the hourly archive from 2026-11-05 to 2026-12-05 (640
versions, 565 of them `extra`): objects 79 MB, manifests 34 MB, i.e. about
113 MB/month, or ~1.4 GB/year at this rate. Manifests are a third of it;
compressing them against the previous manifest would save most of that if it
matters. The server also keeps the uncompressed sources of the last 48
versions to build patches (~420 MB, bounded) and the current patches (~7 MB).

Retention: `pacdelta-server gc --days 365` (weekly on the public server)
keeps a year, so the archive should level off around 1.3 GB on disk
(measured over the first four weeks with all eight repositories: ~100 MB a
month on disk, 55–60 MB of data; buckets average 1.4 KB, so 4 KiB blocks
triple their size on disk).
