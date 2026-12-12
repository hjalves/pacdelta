"""Package diffs between two versions of a database, in archpkgdb-fetcher's format.

The output is the `<time>.<repo>.<arch>.db.diff.json.zst` of pub.archpkg.org
(archpkgdb_fetcher/changes.py), byte for byte for the same two databases:

    {"previous": {"modified_at", "size", "sha256sum"},
     "current": {...},
     "added": {"<name>-<version>": <parsed desc>, ...},     # new or rebuilt
     "removed": {"<name>-<version>": {"name", "version", "sha256sum"}, ...}}

An update is a removal plus an addition of the same name. JSON indented by 2,
not ASCII-escaped, zstd level 6.
"""

from __future__ import annotations

import datetime
import json
import sys
from collections.abc import Iterable
from compression import zstd

from .db import Package

DESC_INT_KEYS = ("builddate", "csize", "isize")
DESC_LIST_KEYS = (
    "conflicts",
    "checkdepends",
    "depends",
    "groups",
    "license",
    "makedepends",
    "optdepends",
    "provides",
    "replaces",
)
DESC_STR_KEYS = (
    "arch",
    "base",
    "desc",
    "filename",
    "md5sum",
    "name",
    "packager",
    "pgpsig",
    "sha256sum",
    "url",
    "version",
)
LEVEL = 6

type Desc = dict[str, int | str | list[str]]


class DescError(ValueError):
    pass


def parse_desc(contents: str) -> Desc:
    """A package's desc file as a dictionary (%KEY% blocks separated by blank lines)."""
    result: Desc = {}
    for block in contents.split("\n\n"):
        if not block:
            continue
        header, _, body = block.partition("\n")
        values = body.split("\n")
        if not (header.startswith("%") and header.endswith("%")):
            raise DescError("Invalid header")
        key = header[1:-1].lower()
        value: int | str | list[str]
        if key in DESC_LIST_KEYS:
            value = values
        elif key in DESC_INT_KEYS:
            if len(values) != 1:
                raise DescError(f"Expected a single-line value for key {key}")
            value = int(values[0])
        else:
            if key not in DESC_STR_KEYS:
                raise DescError(f"Unexpected key {key}")
            if len(values) != 1:
                raise DescError(f"Expected a single-line value for key {key}")
            value = values[0]
        result[key] = value
    return result


def descs(packages: Iterable[Package]) -> dict[str, Desc]:
    """Package directory name -> parsed desc, in database (bytewise name) order."""
    out: dict[str, Desc] = {}
    for p in sorted(packages, key=lambda p: p.dirname):
        dirname = p.dirname.decode()
        desc = next((e for e in p.entries if e.name.rstrip(b"/").endswith(b"/desc")), None)
        try:
            out[dirname] = parse_desc(desc.contents.decode()) if desc else {}
        except (DescError, ValueError, UnicodeDecodeError) as e:
            print(f"warning: cannot parse the desc of {dirname}: {e}", file=sys.stderr)
            out[dirname] = {}
    return out


def changes(old: dict[str, Desc], new: dict[str, Desc]) -> tuple[dict[str, Desc], dict[str, Desc]]:
    """(added, removed): packages new or rebuilt (another sha256sum) in `new`, and gone from `old`."""
    added = {p: d for p, d in new.items() if p not in old or old[p].get("sha256sum") != d.get("sha256sum")}
    removed = {
        p: {k: d[k] for k in ("name", "version", "sha256sum") if k in d} for p, d in old.items() if p not in new
    }
    return added, removed


def side(time: int, size: int, sha256: str) -> dict:
    when = datetime.datetime.fromtimestamp(time, datetime.UTC).isoformat().replace("+00:00", "Z")
    return {"modified_at": when, "size": size, "sha256sum": sha256}


def render(previous: dict, current: dict, added: dict, removed: dict) -> bytes:
    doc = {"previous": previous, "current": current, "added": added, "removed": removed}
    return json.dumps(doc, indent=2, ensure_ascii=False).encode()


def compress(text: bytes) -> bytes:
    return zstd.compress(text, LEVEL)
