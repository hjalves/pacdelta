"""Published file formats.

Server layout (all paths relative to the base URL):

    index.json                   small, changes on every update; clients poll it
    manifests/<id>.json.zst      one per database snapshot, immutable
    objects/<id[:2]>/<id>.zst    zstd-compressed buckets, immutable
    dicts/<id>.zdict             zstd dictionaries, immutable

IDs are truncated SHA-256 hashes of the *uncompressed* content, so a client
can tell which buckets it already has by splitting its local database.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from compression import zstd

from .db import content_id

FORMAT = 1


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
    bucket_count: int
    objects: list[str]  # one ID per bucket, "" for an empty bucket
    zstd_dict: str | None = None
    format: int = FORMAT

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
        if len(m.objects) != m.bucket_count or not 1 <= m.gzip_level <= 9:
            raise FormatError("invalid manifest")
        if len(bytes.fromhex(m.owner)) != 80:
            raise FormatError("invalid owner in manifest")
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


def object_path(object_id: str) -> str:
    return f"objects/{object_id[:2]}/{object_id}.zst"


def manifest_path(manifest_id: str) -> str:
    return f"manifests/{manifest_id}.json.zst"


def dict_path(dict_id: str) -> str:
    return f"dicts/{dict_id}.zdict"
