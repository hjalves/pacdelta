"""Splitting a pacman repository database into buckets and putting it back together.

An official repository database (e.g. extra.db) is a gzip-compressed ustar
archive with, for every package, a directory entry `<name>-<ver>-<rel>/`
followed by a `<name>-<ver>-<rel>/desc` file, sorted bytewise by name. All
entries carry the same owner (the developer who last ran the repo update),
and the archive is padded with zeros up to a 10240-byte record.

Packages are grouped into buckets ("chunks") so that packages which tend to
change together share a bucket and stable packages don't share one with
frequently changing ones (see `make_buckets`). A bucket is the concatenation
of its packages' entries with the owner fields cleared, which keeps buckets of
unchanged packages identical even when another developer regenerates the
database. A bucket is identified by the hash of its content.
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

ID_LENGTH = 16  # hex digits of SHA-256 used for content IDs (64 bits)
GZIP_LEVEL = 6


class UnsupportedDatabase(ValueError):
    pass


class EmptyDatabase(UnsupportedDatabase):
    """A database without packages (testing repos are sometimes empty)."""


def content_id(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:ID_LENGTH]


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True, slots=True)
class Package:
    dirname: bytes  # e.g. b"acl-2.4.0-1"
    name: bytes  # package name from %NAME%, e.g. b"acl"
    base: bytes  # pkgbase from %BASE% (the name if absent)
    entries: tuple[Entry, ...]  # owner fields cleared

    def to_bytes(self) -> bytes:
        return b"".join(e.to_bytes() for e in self.entries)


@dataclass(frozen=True, slots=True)
class SplitDatabase:
    packages: list[Package]
    owner: bytes  # raw owner fields shared by every entry
    tar_size: int  # length of the uncompressed archive, padding included


def _desc_field(desc: bytes, key: bytes) -> bytes | None:
    header = b"%" + key + b"%\n"
    for block in desc.split(b"\n\n"):
        if block.startswith(header):
            value = block[len(header) :].strip(b"\n")
            if value and b"\n" not in value:
                return value
    return None


def _package(dirname: bytes, entries: list[Entry] | tuple[Entry, ...]) -> Package:
    desc = entries[1].contents
    name = _desc_field(desc, b"NAME")
    if name is None:
        raise UnsupportedDatabase(f"no %NAME% in {dirname.decode(errors='replace')}/desc")
    return Package(dirname, name, _desc_field(desc, b"BASE") or name, tuple(entries))


def _group_packages(entries: list[Entry], *, check_order: bool = True) -> list[tuple[bytes, list[Entry]]]:
    """Group archive entries per package directory, enforcing the official layout."""
    groups: list[tuple[bytes, list[Entry]]] = []
    for entry in entries:
        name = entry.name
        if entry.type == TYPE_DIR:
            if not name.endswith(b"/") or name.count(b"/") != 1:
                raise UnsupportedDatabase(f"unexpected directory entry {name!r}")
            dirname = name[:-1]
            if check_order and groups and dirname <= groups[-1][0]:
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
        raise EmptyDatabase("empty database")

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
        packages.append(_package(dirname, normalized))
    return SplitDatabase(packages, owner, len(tar))


def _hash64(data: bytes) -> int:
    return int.from_bytes(hashlib.blake2b(data, digest_size=8).digest(), "big")


def _family(base: bytes) -> bytes:
    return base.split(b"-", 1)[0] if b"-" in base else b""


@dataclass(frozen=True)
class Chunking:
    """Parameters of the bucket layout; published in every manifest.

    Packages are grouped by pkgbase (split packages always change together),
    bases are sorted by name and the sorted list is cut into chunks. Sorting
    by name keeps related packages together (python-*, haskell-*, kf6 and
    friends, firmware, ...), which tend to be rebuilt at the same time.

    Cuts are content-defined, so adding or removing a base only changes its
    own chunk:
      - after a base whose 64-bit hash is below `cut_below` (with
        cut_below = 2**64 / n, chunks hold n bases on average)
      - where the name family (prefix before the first '-') changes, if
        `families` is set
      - around every base in `hot`, so frequently updated bases don't drag
        stable neighbours along
    """

    cut_below: int
    families: bool = False
    hot: frozenset[bytes] = frozenset()

    @classmethod
    def average(cls, avg_bases: float, **kwargs) -> Chunking:
        return cls(cut_below=int(2**64 / avg_bases), **kwargs)

    def make_chunks(self, packages: Iterable[Package]) -> list[list[Package]]:
        by_base: dict[bytes, list[Package]] = {}
        for pkg in packages:
            by_base.setdefault(pkg.base, []).append(pkg)
        bases = sorted(by_base)
        chunks: list[list[Package]] = []
        current: list[Package] = []
        for i, base in enumerate(bases):
            nxt = bases[i + 1] if i + 1 < len(bases) else None
            if base in self.hot and current:
                chunks.append(current)
                current = []
            current.extend(sorted(by_base[base], key=lambda p: p.dirname))
            if (
                nxt is None
                or _hash64(base) < self.cut_below
                or base in self.hot
                or nxt in self.hot
                or (self.families and _family(base) != _family(nxt))
            ):
                chunks.append(current)
                current = []
        return chunks


def make_buckets(packages: Iterable[Package], chunking: Chunking) -> list[bytes]:
    """Serialize the chunks of a database: one byte string per bucket."""
    return [b"".join(p.to_bytes() for p in chunk) for chunk in chunking.make_chunks(packages)]


def parse_bucket(bucket: bytes) -> list[Package]:
    try:
        entries, _ = iter_entries(bucket, archive=False)
    except TarError as e:
        raise UnsupportedDatabase(f"corrupt bucket: {e}") from e
    return [_package(dirname, group) for dirname, group in _group_packages(entries, check_order=False)]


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
