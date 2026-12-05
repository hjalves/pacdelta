# pacdelta

Fast, byte-exact updates of pacman sync databases (`core.db`, `extra.db`,
`multilib.db`) over slow links. Only the official x86_64 Arch Linux
repositories are supported.

- **`pacdelta-server`** fetches the official databases, splits them into
  content-addressed buckets and publishes them as static files.
- **`pacdelta-client`** downloads only the buckets it doesn't already have
  (it derives the ones it has from its current local databases), rebuilds the
  database and verifies it is byte-for-byte identical to the official file
  (SHA-256) before installing it. If anything doesn't match, it falls back to
  downloading the full database from a regular mirror.

## How it works

An official database is a gzip-compressed ustar archive with one
`<pkg>-<ver>-<rel>/` directory and one `desc` file per package, sorted
bytewise. All entries carry the owner of the developer who last ran the repo
update, so the owner fields are cleared in buckets and restored by the client.
Packages are assigned to buckets by a hash of their package name, so an update
of a package only changes its own bucket.

The archive is rebuilt in memory and recompressed with GNU `gzip -6 -n`, which
reproduces the official files exactly (Python's zlib does not). The server
verifies this for every snapshot before publishing it; a snapshot that cannot
be reproduced is published without a manifest, and clients use the mirror.

Published layout:

    index.json                   small; what clients poll
    manifests/<id>.json.zst      per database snapshot
    objects/<id[:2]>/<id>.zst    zstd-compressed buckets

IDs are truncated SHA-256 hashes of the uncompressed content.

## Usage

Requires Python 3.14 (for `compression.zstd`), GNU gzip and curl.

Server (run periodically, serve `OUT` with any static web server, ideally with
HTTP/2):

    pacdelta-server update OUT --keep 8

Client:

    sudo pacdelta-client sync --server https://example.org/pacdelta
    sudo pacman -Su

`pacdelta-client check` only fetches `index.json` and reports which databases
are outdated.

## Tests

    PYTHONPATH=src python3 -m unittest discover -v -s tests

`tools/measure.py` estimates the transfer cost over a series of database
snapshots (e.g. from https://archive.archlinux.org/repos/).
