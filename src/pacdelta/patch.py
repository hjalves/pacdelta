"""Patches between consecutive database versions.

A patch turns one exact database version into another. It is a zstd frame
compressed with the *old* archive as a raw prefix ("patch-from"), so only
what changed is encoded. Both archives are normalized first: the owner fields
of every header are cleared, because the owner (the developer who ran the
repo update) changes on most updates and would otherwise cost ~200 KiB.

File format (`patches/<repo>/<from>-<to>.pdp`):

    b"PDP1" | uint32 big-endian header length | JSON header | zstd frame

The header carries what's needed to restore and verify the target file.
"""

from __future__ import annotations

import json
import struct
from dataclasses import asdict, dataclass
from compression import zstd
from compression.zstd import CompressionParameter, DecompressionParameter, ZstdDict

from .tar import NO_OWNER, TarError, iter_entries, with_owner

MAGIC = b"PDP1"
MAX_WINDOW_LOG = 30  # refuse patches that would need more than 1 GiB of window
MAX_HEADER = 64 * 1024


class PatchError(ValueError):
    pass


@dataclass
class PatchHeader:
    from_sha256: str
    to_sha256: str
    to_size: int  # of the target .db file
    owner: str  # hex of the target's raw owner fields
    gzip_level: int
    last_modified: int | None
    window_log: int


def set_owner(tar: bytes, owner: bytes) -> bytes:
    """Rewrite the owner of every header (keeps the end-of-archive padding)."""
    try:
        entries, end = iter_entries(tar)
    except TarError as e:
        raise PatchError(str(e)) from e
    out = bytearray()
    for e in entries:
        out += with_owner(e.header, owner)
        out += e.data
    out += tar[end:]
    return bytes(out)


def normalize(tar: bytes) -> bytes:
    return set_owner(tar, NO_OWNER)


def _window_log(old: bytes, new: bytes) -> int:
    return max(20, (len(old) + len(new)).bit_length())


def make_patch(old_norm: bytes, new_norm: bytes, header: PatchHeader, level: int) -> bytes:
    header.window_log = _window_log(old_norm, new_norm)
    if header.window_log > MAX_WINDOW_LOG:
        raise PatchError("database too large for a patch")
    options = {
        CompressionParameter.compression_level: level,
        CompressionParameter.window_log: header.window_log,
        CompressionParameter.enable_long_distance_matching: 1,
    }
    frame = zstd.compress(new_norm, options=options, zstd_dict=ZstdDict(old_norm, is_raw=True).as_prefix)
    meta = json.dumps(asdict(header), separators=(",", ":")).encode()
    return MAGIC + struct.pack(">I", len(meta)) + meta + frame


def read_header(data: bytes) -> tuple[PatchHeader, bytes]:
    if data[:4] != MAGIC or len(data) < 8:
        raise PatchError("not a pacdelta patch")
    (length,) = struct.unpack(">I", data[4:8])
    if length > MAX_HEADER or len(data) < 8 + length:
        raise PatchError("truncated patch header")
    try:
        header = PatchHeader(**json.loads(data[8 : 8 + length]))
    except (ValueError, TypeError) as e:
        raise PatchError(f"invalid patch header: {e}") from e
    if not 20 <= header.window_log <= MAX_WINDOW_LOG or not 1 <= header.gzip_level <= 9:
        raise PatchError("invalid patch header")
    try:
        if len(bytes.fromhex(header.owner)) != 80:
            raise ValueError
    except ValueError:
        raise PatchError("invalid owner in patch header") from None
    return header, data[8 + length :]


def apply_patch(old_norm: bytes, header: PatchHeader, frame: bytes) -> bytes:
    """Return the target archive with its owner restored."""
    try:
        new_norm = zstd.decompress(
            frame,
            options={DecompressionParameter.window_log_max: header.window_log},
            zstd_dict=ZstdDict(old_norm, is_raw=True).as_prefix,
        )
    except zstd.ZstdError as e:
        raise PatchError(f"corrupt patch: {e}") from e
    return set_owner(new_norm, bytes.fromhex(header.owner))
