"""Published file formats.

Server layout (all paths relative to the base URL):

    index.json                          small, changes on every update; clients poll it
    manifests/<id>.json.zst             one per database snapshot
    objects/<dict>/<id[:2]>/<id>.zst    buckets, compressed with dictionary <dict>
    dicts/<id>.zdict                    zstd dictionaries
    hot/<id>.zst                        lists of frequently updated pkgbases
    patches/<repo>/<from>-<to>.pdp      patches between versions (see patch.py),
                                        named by SHA-256 prefixes of the .db files

Everything but index.json is immutable. IDs are truncated SHA-256 hashes of
the *uncompressed* content, so a client can tell which buckets it already has
by splitting its local database, and a new dictionary doesn't change them.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from compression import zstd

from .db import ID_LENGTH, Chunking, content_id

FORMAT = 2


class FormatError(ValueError):
    pass


@dataclass
class Manifest:
    repo: str
    arch: str
    sha256: str  # of the official .db file
    size: int  # of the official .db file
    last_modified: int | None  # official .db Last-Modified, as a Unix timestamp
    tar_size: int
    gzip_level: int
    owner: str  # hex of the raw 80-byte owner fields
    cut_below: int  # Chunking parameters, see db.Chunking
    families: bool
    hot: str | None  # ID of the hot list, if any
    zstd_dict: str  # ID of the dictionary the objects are compressed with
    objects: list[str]  # bucket IDs, in chunk order
    format: int = FORMAT

    def chunking(self, hot: frozenset[bytes] = frozenset()) -> Chunking:
        return Chunking(self.cut_below, self.families, hot)

    def to_bytes(self) -> bytes:
        return json.dumps(asdict(self), separators=(",", ":")).encode()

    def compressed(self) -> tuple[str, bytes]:
        raw = self.to_bytes()
        return content_id(raw), zstd.compress(raw, level=19)

    @classmethod
    def from_compressed(cls, expected_id: str, data: bytes) -> Manifest:
        try:
            raw = zstd.decompress(data)
        except zstd.ZstdError as e:
            raise FormatError(f"corrupt manifest: {e}") from e
        if content_id(raw) != expected_id:
            raise FormatError("manifest checksum mismatch")
        obj = json.loads(raw)
        if obj.get("format") != FORMAT:
            raise FormatError(f"unsupported manifest format {obj.get('format')!r}")
        try:
            m = cls(**obj)
        except TypeError as e:
            raise FormatError(f"invalid manifest: {e}") from e
        ids = [m.zstd_dict, *m.objects] + ([m.hot] if m.hot else [])
        if not 1 <= m.gzip_level <= 9 or not all(_valid_id(i) for i in ids):
            raise FormatError("invalid manifest")
        try:
            if len(bytes.fromhex(m.owner)) != 80:
                raise ValueError
        except ValueError:
            raise FormatError("invalid owner in manifest") from None
        return m


@dataclass
class RepoState:
    sha256: str
    size: int
    manifest: str | None  # None: snapshot could not be reproduced, use the mirror


@dataclass
class Index:
    arch: str
    updated: int
    repos: dict[str, RepoState] = field(default_factory=dict)
    format: int = FORMAT

    def to_bytes(self) -> bytes:
        obj = asdict(self)
        return (json.dumps(obj, indent=1, sort_keys=True) + "\n").encode()

    @classmethod
    def from_bytes(cls, data: bytes) -> Index:
        try:
            obj = json.loads(data)
            if obj.get("format") != FORMAT:
                raise FormatError(f"unsupported index format {obj.get('format')!r}")
            repos = {k: RepoState(**v) for k, v in obj.pop("repos").items()}
            return cls(repos=repos, **obj)
        except (ValueError, TypeError, KeyError, AttributeError) as e:
            if isinstance(e, FormatError):
                raise
            raise FormatError(f"invalid index: {e}") from e


def _valid_id(value: object) -> bool:
    return isinstance(value, str) and len(value) == ID_LENGTH and all(c in "0123456789abcdef" for c in value)


def encode_hot(bases: frozenset[bytes]) -> tuple[str, bytes]:
    raw = b"\n".join(sorted(bases))
    return content_id(raw), zstd.compress(raw, level=19)


def decode_hot(expected_id: str, data: bytes) -> frozenset[bytes]:
    try:
        raw = zstd.decompress(data)
    except zstd.ZstdError as e:
        raise FormatError(f"corrupt hot list: {e}") from e
    if content_id(raw) != expected_id:
        raise FormatError("hot list checksum mismatch")
    return frozenset(raw.split(b"\n")) if raw else frozenset()


def object_path(dict_id: str, object_id: str) -> str:
    return f"objects/{dict_id}/{object_id[:2]}/{object_id}.zst"


def manifest_path(manifest_id: str) -> str:
    return f"manifests/{manifest_id}.json.zst"


def dict_path(dict_id: str) -> str:
    return f"dicts/{dict_id}.zdict"


def hot_path(hot_id: str) -> str:
    return f"hot/{hot_id}.zst"


def patch_path(repo: str, from_sha256: str, to_sha256: str) -> str:
    return f"patches/{repo}/{from_sha256[:16]}-{to_sha256[:16]}.pdp"
