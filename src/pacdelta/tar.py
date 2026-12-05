"""Minimal ustar reading/writing, just enough for pacman repository databases.

Headers are kept as raw 512-byte blocks so that an archive can be reproduced
byte for byte. The only field we ever rewrite is the owner (uid, gid, uname,
gname), together with the header checksum.
"""

from __future__ import annotations

from dataclasses import dataclass

BLOCK_SIZE = 512
ZERO_BLOCK = bytes(BLOCK_SIZE)

# Owner fields: uid (108:116), gid (116:124), uname (265:297), gname (297:329).
OWNER_SIZE = 16 + 64
NO_OWNER = bytes(OWNER_SIZE)

TYPE_FILE = b"0"
TYPE_DIR = b"5"


class TarError(ValueError):
    pass


def _octal(field: bytes) -> int:
    return int(field.strip(b"\0 ") or b"0", 8)


def compute_checksum(header: bytes | bytearray) -> int:
    # Sum of all header bytes, with the checksum field counted as spaces.
    return sum(header[:148]) + 8 * 0x20 + sum(header[156:BLOCK_SIZE])


def get_owner(header: bytes | bytearray) -> bytes:
    return bytes(header[108:124]) + bytes(header[265:329])


def with_owner(header: bytes, owner: bytes) -> bytes:
    """Return a copy of `header` with the owner fields replaced.

    The checksum is re-encoded the way bsdtar writes it: six octal digits,
    a NUL and a space.
    """
    if len(owner) != OWNER_SIZE:
        raise ValueError("owner must be exactly 80 bytes")
    h = bytearray(header)
    h[108:124] = owner[:16]
    h[265:329] = owner[16:]
    h[148:156] = b"%06o\0 " % compute_checksum(h)
    return bytes(h)


@dataclass(frozen=True, slots=True)
class Entry:
    header: bytes  # raw 512-byte header
    data: bytes  # file contents, including zero padding up to a block boundary

    @property
    def name(self) -> bytes:
        name = self.header[0:100].rstrip(b"\0")
        prefix = self.header[345:500].rstrip(b"\0")
        return prefix + b"/" + name if prefix else name

    @property
    def type(self) -> bytes:
        return self.header[156:157]

    @property
    def size(self) -> int:
        return _octal(self.header[124:136])

    @property
    def contents(self) -> bytes:
        return self.data[: self.size]

    def to_bytes(self) -> bytes:
        return self.header + self.data


def iter_entries(buf: bytes, *, archive: bool = True) -> tuple[list[Entry], int]:
    """Parse tar entries from `buf`.

    With archive=True, `buf` is a full archive: parsing stops at the first zero
    block and everything after it must be zeros (end-of-archive marker plus
    record padding). With archive=False, `buf` is a bare concatenation of
    entries (a bucket) and must end exactly at an entry boundary.

    Returns the entries and the offset where entry data ends.
    """
    entries: list[Entry] = []
    view = memoryview(buf)
    offset = 0
    end = len(buf)
    while offset < end:
        if end - offset < BLOCK_SIZE:
            raise TarError(f"truncated header at offset {offset}")
        header = bytes(view[offset : offset + BLOCK_SIZE])
        if header == ZERO_BLOCK:
            if not archive:
                raise TarError(f"unexpected zero block at offset {offset}")
            if any(view[offset:]):
                raise TarError("non-zero data after end-of-archive marker")
            return entries, offset
        if _octal(header[148:156]) != compute_checksum(header):
            raise TarError(f"bad header checksum at offset {offset}")
        size = _octal(header[124:136])
        padded = -(-size // BLOCK_SIZE) * BLOCK_SIZE
        start = offset + BLOCK_SIZE
        if start + padded > end:
            raise TarError(f"truncated data at offset {start}")
        data = bytes(view[start : start + padded])
        if any(data[size:]):
            raise TarError(f"non-zero padding at offset {start + size}")
        entries.append(Entry(header, data))
        offset = start + padded
    if archive:
        raise TarError("missing end-of-archive marker")
    return entries, offset
