"""Package diffs between two versions of a repository database.

Format 2 (the default of `pacdelta diff`), keyed by package name:

    {"format": 2, "repo": "extra", "arch": "x86_64",
     "from": {"time", "sha256", "size"}, "to": {...},
     "summary": {"added", "removed", "updated", "bases": {"added", "removed", "updated"}},
     "added":   {"<name>": <package>},
     "removed": {"<name>": {"base", "version"}},
     "updated": {"<name>": {"base", "from", "to", "changes": {...}, "package": <package>}}}

<package> is the package's full desc metadata, without the PGP signature
(and the obsolete md5sum): a diff carries everything needed to follow a
repository from one version to the next. "changes" lists the metadata that
changed, besides the fields that differ on every build (version, filename,
sha256sum, builddate): {"from", "to"} for single values, {"added",
"removed"} for lists (depends, provides, license, ...). An update with the
same version is a rebuild.

Format 1 is the `<time>.<repo>.<arch>.db.diff.json.zst` of pub.archpkg.org
(archpkgdb_fetcher/changes.py), byte for byte for the same two databases:

    {"previous": {"modified_at", "size", "sha256sum"},
     "current": {...},
     "added": {"<name>-<version>": <parsed desc>, ...},     # new or rebuilt
     "removed": {"<name>-<version>": {"name", "version", "sha256sum"}, ...}}

where an update is a removal plus an addition of the same name.

Both: JSON indented by 2, not ASCII-escaped, zstd level 6.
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
    removed = {p: {k: d[k] for k in ("name", "version", "sha256sum") if k in d} for p, d in old.items() if p not in new}
    return added, removed


def iso(time: int) -> str:
    return datetime.datetime.fromtimestamp(time, datetime.UTC).isoformat().replace("+00:00", "Z")


def side(time: int, size: int, sha256: str) -> dict:
    return {"modified_at": iso(time), "size": size, "sha256sum": sha256}


def render(previous: dict, current: dict, added: dict, removed: dict) -> bytes:
    doc = {"previous": previous, "current": current, "added": added, "removed": removed}
    return json.dumps(doc, indent=2, ensure_ascii=False).encode()


# --- format 2 ----------------------------------------------------------------

OMITTED = ("name", "pgpsig", "md5sum")  # the key; large and only for pacman's checks; obsolete
PER_BUILD = {"version", "filename", "sha256sum", "builddate", *OMITTED}  # not listed in "changes"


def package(desc: Desc) -> Desc:
    return {k: v for k, v in desc.items() if k not in OMITTED}


def unique(values: list) -> list:
    return list(dict.fromkeys(values))


def desc_changes(old: Desc, new: Desc) -> dict:
    """What changed in a package's metadata, besides what changes on every build."""
    out: dict = {}
    keys = [*new, *(k for k in old if k not in new)]
    for key in keys:
        if key in PER_BUILD or old.get(key) == new.get(key):
            continue
        a, b = old.get(key), new.get(key)
        if key in DESC_LIST_KEYS:
            a, b = unique(a or []), unique(b or [])
            change = {"added": [x for x in b if x not in a], "removed": [x for x in a if x not in b]}
            change = {k: v for k, v in change.items() if v}
            if change:  # not only reordered or deduplicated
                out[key] = change
        else:
            out[key] = {"from": a, "to": b}
    return out


def by_name(descs: dict[str, Desc]) -> dict[str, Desc]:
    return {d["name"]: d for d in descs.values() if "name" in d}


def render_v2(
    repo: str, arch: str, old: dict, new: dict, old_descs: dict[str, Desc], new_descs: dict[str, Desc]
) -> bytes:
    """Format 2. `old`/`new`: {"time", "sha256", "size"}; descs as from descs() (missing ones: unchanged)."""
    before, after = by_name(old_descs), by_name(new_descs)
    added = {n: package(d) for n, d in sorted(after.items()) if n not in before}
    removed = {
        n: {"base": d.get("base", n), "version": d.get("version")} for n, d in sorted(before.items()) if n not in after
    }
    updated = {}
    for n, d in sorted(after.items()):
        o = before.get(n)
        if o is not None and o.get("sha256sum") != d.get("sha256sum"):
            updated[n] = {
                "base": d.get("base", n),
                "from": o.get("version"),
                "to": d.get("version"),
                "changes": desc_changes(o, d),
                "package": package(d),
            }

    def bases(*groups: dict) -> int:
        return len({e.get("base") for g in groups for e in g.values()})

    doc = {
        "format": 2,
        "repo": repo,
        "arch": arch,
        "from": {"time": iso(old["time"]), "sha256": old["sha256"], "size": old["size"]},
        "to": {"time": iso(new["time"]), "sha256": new["sha256"], "size": new["size"]},
        "summary": {
            "added": len(added),
            "removed": len(removed),
            "updated": len(updated),
            "bases": {"added": bases(added), "removed": bases(removed), "updated": bases(updated)},
        },
        "added": added,
        "removed": removed,
        "updated": updated,
    }
    return json.dumps(doc, indent=2, ensure_ascii=False).encode()


def compress(text: bytes) -> bytes:
    return zstd.compress(text, LEVEL)
