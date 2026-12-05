"""Splitting a pacman repository database into buckets and putting it back together.

An official repository database (e.g. extra.db) is a gzip-compressed ustar
archive with, for every package, a directory entry `<name>-<ver>-<rel>/`
followed by a `<name>-<ver>-<rel>/desc` file, sorted bytewise by name. All
entries carry the same owner (the developer who last ran the repo update),
and the archive is padded with zeros up to a 10240-byte record.

Packages are distributed over a fixed number of buckets by a hash of their
package name, so an updated package stays in the same bucket. A bucket is the
concatenation of its packages' entries with the owner fields cleared, which
keeps buckets of unchanged packages identical even when another developer
regenerates the database. A bucket is identified by the hash of its content.
"""

from __future__ import annotations

import gzip
import hashlib
import shutil
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass

from .tar import (
    NO_OWNER,
    TYPE_DIR,
    TYPE_FILE,
    Entry,
    TarError,
    get_owner,
    iter_entries,
    with_owner,
)

ID_LENGTH = 24  # hex digits of SHA-256 used for content IDs (96 bits)
GZIP_LEVEL = 6


class UnsupportedDatabase(ValueError):
    pass


def content_id(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:ID_LENGTH]


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True, slots=True)
class Package:
    dirname: bytes  # e.g. b"acl-2.4.0-1"
    name: bytes  # package name from %NAME%, e.g. b"acl"
    entries: tuple[Entry, ...]  # owner fields cleared

    def to_bytes(self) -> bytes:
        return b"".join(e.to_bytes() for e in self.entries)


@dataclass(frozen=True, slots=True)
class SplitDatabase:
    packages: list[Package]
    owner: bytes  # raw owner fields shared by every entry
    tar_size: int  # length of the uncompressed archive, padding included


def _desc_name(desc: bytes, dirname: bytes) -> bytes:
    for block in desc.split(b"\n\n"):
        if block.startswith(b"%NAME%\n"):
            name = block[len(b"%NAME%\n") :].strip(b"\n")
            if name and b"\n" not in name:
                return name
    raise UnsupportedDatabase(f"no %NAME% in {dirname.decode(errors='replace')}/desc")


def _group_packages(entries: list[Entry]) -> list[tuple[bytes, list[Entry]]]:
    """Group archive entries per package directory, enforcing the official layout."""
    groups: list[tuple[bytes, list[Entry]]] = []
    for entry in entries:
        name = entry.name
        if entry.type == TYPE_DIR:
            if not name.endswith(b"/") or name.count(b"/") != 1:
                raise UnsupportedDatabase(f"unexpected directory entry {name!r}")
            dirname = name[:-1]
            if groups and dirname <= groups[-1][0]:
                raise UnsupportedDatabase(f"entries not sorted at {name!r}")
            groups.append((dirname, [entry]))
        elif entry.type == TYPE_FILE:
            if not groups or name != groups[-1][0] + b"/desc" or len(groups[-1][1]) != 1:
                raise UnsupportedDatabase(
                    f"unexpected file entry {name!r}: only the single-desc layout "
                    "of the official x86_64 repositories is supported"
                )
            groups[-1][1].append(entry)
        else:
            raise UnsupportedDatabase(f"unsupported entry type {entry.type!r} for {name!r}")
    for dirname, group in groups:
        if len(group) != 2:
            raise UnsupportedDatabase(f"package {dirname!r} has no desc file")
    return groups


def split_tar(tar: bytes) -> SplitDatabase:
    """Parse an uncompressed database archive into normalized packages."""
    try:
        entries, _ = iter_entries(tar, archive=True)
    except TarError as e:
        raise UnsupportedDatabase(str(e)) from e
    if not entries:
        raise UnsupportedDatabase("empty database")

    owner = get_owner(entries[0].header)
    packages = []
    for dirname, group in _group_packages(entries):
        normalized = []
        for entry in group:
            if get_owner(entry.header) != owner:
                raise UnsupportedDatabase(f"entries of {dirname!r} have a different owner")
            stripped = with_owner(entry.header, NO_OWNER)
            # Restoring the owner must give back the exact original header,
            # otherwise the database cannot be reproduced.
            if with_owner(stripped, owner) != entry.header:
                raise UnsupportedDatabase(f"header of {entry.name!r} does not round-trip")
            normalized.append(Entry(stripped, entry.data))
        packages.append(Package(dirname, _desc_name(group[1].contents, dirname), tuple(normalized)))
    return SplitDatabase(packages, owner, len(tar))


def bucket_of(name: bytes, bucket_count: int) -> int:
    digest = hashlib.blake2b(name, digest_size=8).digest()
    return int.from_bytes(digest, "big") % bucket_count


def make_buckets(packages: Iterable[Package], bucket_count: int) -> list[bytes]:
    """Distribute packages into buckets. Empty buckets are empty byte strings."""
    parts: list[list[bytes]] = [[] for _ in range(bucket_count)]
    for pkg in packages:  # already sorted, so each bucket stays sorted
        parts[bucket_of(pkg.name, bucket_count)].append(pkg.to_bytes())
    return [b"".join(p) for p in parts]


def parse_bucket(bucket: bytes) -> list[Package]:
    try:
        entries, _ = iter_entries(bucket, archive=False)
    except TarError as e:
        raise UnsupportedDatabase(f"corrupt bucket: {e}") from e
    return [
        Package(dirname, _desc_name(group[1].contents, dirname), tuple(group))
        for dirname, group in _group_packages(entries)
    ]


def assemble_tar(buckets: Iterable[bytes], owner: bytes, tar_size: int) -> bytes:
    """Merge buckets back into the original uncompressed archive."""
    packages = [pkg for bucket in buckets for pkg in parse_bucket(bucket)]
    packages.sort(key=lambda p: p.dirname)
    out = bytearray()
    for i, pkg in enumerate(packages):
        if i and pkg.dirname == packages[i - 1].dirname:
            raise UnsupportedDatabase(f"duplicate package {pkg.dirname!r}")
        for entry in pkg.entries:
            out += with_owner(entry.header, owner)
            out += entry.data
    if len(out) > tar_size:
        raise UnsupportedDatabase("assembled archive is larger than expected")
    out += bytes(tar_size - len(out))
    return bytes(out)


def gzip_compress(data: bytes, level: int = GZIP_LEVEL) -> bytes:
    """Compress like the official databases: GNU gzip, no name/timestamp.

    GNU gzip has its own deflate implementation; zlib (and so Python's gzip
    module) produces different bytes, so the gzip binary is required.
    """
    if not 1 <= level <= 9:
        raise ValueError("invalid gzip level")
    exe = shutil.which("gzip")
    if exe is None:
        raise RuntimeError("gzip not found in PATH")
    result = subprocess.run([exe, f"-{level}", "-n", "-c"], input=data, capture_output=True, check=True)
    return result.stdout


def gzip_decompress(data: bytes) -> bytes:
    return gzip.decompress(data)
