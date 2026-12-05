# pacdelta

Fast, byte-exact updates of pacman sync databases (`core.db`, `extra.db`,
`multilib.db`) over slow links, using only static file hosting. Only the
official x86_64 Arch Linux repositories are supported.

- **`pacdelta-server`** fetches the official databases, splits them into
  content-addressed buckets and publishes them as static files.
- **`pacdelta-client`** downloads only the buckets it doesn't already have
  (it works out which ones it has by splitting its current local databases),
  rebuilds the database and checks that it is byte-for-byte identical to the
  official file (SHA-256) before installing it. If anything doesn't match, it
  downloads the full database from a regular mirror instead.

Checking for updates downloads only `index.json`, a few hundred bytes.

## How it works

### Reproducing the official file

An official database is a gzip-compressed ustar archive with one
`<pkg>-<ver>-<rel>/` directory and one `desc` file per package, sorted
bytewise, padded to a 10240-byte record. All entries carry the owner of the
developer who last ran the repo update; that changes between updates, so the
owner fields are cleared in buckets and restored by the client.

The archive is rebuilt in memory and recompressed with GNU `gzip -6 -n`, which
reproduces the official files exactly (Python's zlib does not). The server
checks this for every snapshot before publishing it. A snapshot that can't be
reproduced is published without a manifest, and clients use the mirror.

### Bucket layout

Daily, a few hundred of the ~15,000 packages in `extra` change. What a client
downloads is the total size of the buckets containing them, so the layout
decides the cost. Packages are grouped so that things that change together
share a bucket and stable packages don't share one with busy ones:

1. **By pkgbase.** Split packages from one PKGBUILD always change together
   (`firefox-i18n` has 103).
2. **Sorted by name, cut into chunks.** Related packages sit next to each
   other alphabetically (`python-*`, `haskell-*`, `perl-*`, `kf6-*`, ...) and
   tend to be rebuilt together. Cut points are content-defined (after a base
   whose hash is below a threshold, ~2 bases per chunk on average), so adding
   or removing a package only changes its own chunk.
3. **Cut where the name family changes** (the prefix before the first `-`),
   so a `python-*` rebuild doesn't drag in the neighbouring `pyside*`.
4. **Hot list.** pkgbases that changed on at least 2 different days in the
   last 4 weeks get a chunk of their own. The server learns the list from its
   own update history; it is published as a small file that clients cache.

The client needs nothing but the chunking parameters (in the manifest) and
the hot list to split its local database the same way.

Buckets are compressed with a zstd dictionary trained on `desc` files, which
the client downloads once and caches.

### Published layout

    index.json                          small; what clients poll
    manifests/<id>.json.zst             per database snapshot
    objects/<dict>/<id[:2]>/<id>.zst    buckets, compressed with dictionary <dict>
    dicts/<id>.zdict                    zstd dictionaries
    hot/<id>.zst                        hot lists

Everything except `index.json` is immutable. IDs are truncated SHA-256 hashes
of the uncompressed content.

### Results

Replaying real history through the server and client (`tools/replay.py`,
`tools/replay_hourly.py`), for `core` + `extra` + `multilib`:

| client syncs | downloaded per day | requests per day | full databases |
|---|---|---|---|
| daily (14 days, Nov 20 – Dec 4) | ~400 KiB | ~290 | ~9 MiB |
| every 24 h (hourly data, Dec 1–4) | 482 KiB | 401 | 8.9 MiB |
| every 6 h | 710 KiB | 427 | 35 MiB |
| every hour | 2135 KiB | 965 | 173 MiB |

For frequent syncs most of the cost is the manifest (~70 KiB for `extra`).

## Usage

Requires Python 3.14 (for `compression.zstd`), GNU gzip and curl.

### Server

Run periodically (e.g. every 10 minutes) and serve `OUT` with any static web
server, ideally with HTTP/2, so the client's parallel requests share one
connection:

    pacdelta-server update OUT --keep 50

The first run trains the dictionary. Once there are a few weeks of history,
retrain the hot list now and then (e.g. weekly); this republishes the current
databases with the new layout:

    pacdelta-server train OUT --hot

`pacdelta-server config OUT` shows the layout settings; change them with
`--set key=value`. `pacdelta-server import OUT core.db extra.db ...` publishes
local files instead of fetching from a mirror.

### Client

    sudo pacdelta-client sync
    sudo pacman -Su

By default the client uses the public server at https://delta.archpkg.org;
use `--server URL` or set `PACDELTA_SERVER` for another one.
`pacdelta-client check` only fetches `index.json` and reports which databases
are outdated (exit status 0 if any are).

The client takes pacman's database lock while it replaces the databases, and
sets their modification time to the official Last-Modified, so a later
`pacman -Sy` against a normal mirror doesn't download them again.

## Development

    PYTHONPATH=src python3 -m unittest discover -v -s tests

Tools for tuning, using database snapshots from
https://archive.archlinux.org/repos/ (one directory per day with `core.db`,
`extra.db` and `multilib.db`):

- `tools/layout_research.py` compares bucket layout strategies on history
  (learn on older days, score on the last 14).
- `tools/replay.py` replays history through the real server and client and
  reports what a daily client actually downloads.
- `tools/replay_hourly.py` does the same with hourly snapshots (from
  https://pub.archpkg.org/archlinux-hourly/) for clients syncing at different
  intervals.

## Installing

Arch Linux: the `pacdelta` AUR package (see `packaging/aur/`).

## License

MIT, see [LICENSE](LICENSE).
