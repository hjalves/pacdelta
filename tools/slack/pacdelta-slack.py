#!/usr/bin/env python3
"""Post new pacdelta versions to a Slack incoming webhook.

For every version published since the last run (from the store's archive log,
.pacdelta/archive/<repo>.jsonl), posts one message: the repository, which
packages were updated, added and removed (compared with the previous version,
from the server's private copies in .pacdelta/history/), the patch size and a
link to the version's manifest on the status page.

    pacdelta-slack.py [--store /srv/www/pacdelta] [--config /etc/pacdelta/slack.env]
                      [--repos core,extra] [--dry-run] [--resend N]

The config file holds the webhook URL, which is a secret (keep it out of
repositories and world-readable files):

    SLACK_WEBHOOK_URL=https://hooks.slack.com/services/...
    STATUS_URL=https://delta-status.archpkg.org     # optional, for links

The first run only records where the archive logs end, so it doesn't post
the whole history; --resend N posts the last N versions of each repository
again (to test). Needs the pacdelta package (run it with /opt/pacdelta/bin/python).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

from pacdelta.db import UnsupportedDatabase, gzip_decompress, split_tar

STATE = Path("/var/lib/pacdelta-slack/state.json")
MAX_MESSAGES = 10  # per run; more (e.g. after downtime) are summarized in one
MAX_LISTED = 15  # packages listed per kind


def read_config(path: Path) -> dict[str, str]:
    config = {}
    for line in path.read_text().splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and not key.startswith("#"):
            config[key.strip()] = value.strip().strip("\"'")
    return config


def archive(store: Path, repo: str) -> list[dict]:
    path = store / ".pacdelta" / "archive" / f"{repo}.jsonl"
    entries = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return sorted(entries, key=lambda e: e["published"])


def packages(store: Path, repo: str, sha256: str) -> dict[str, str] | None:
    """name -> version of a database the server still has a private copy of."""
    path = store / ".pacdelta" / "history" / repo / f"{sha256[:16]}.db"
    try:
        split = split_tar(gzip_decompress(path.read_bytes()))
    except OSError, EOFError, UnsupportedDatabase:
        return None
    out = {}
    for p in split.packages:
        name = p.name.decode(errors="replace")
        out[name] = p.dirname.decode(errors="replace")[len(name) + 1 :]
    return out


def human(n: float) -> str:
    for unit in ("B", "KiB", "MiB"):
        if n < 1024 or unit == "MiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    raise AssertionError


def listing(items: list[str]) -> str:
    shown = ", ".join(items[:MAX_LISTED])
    return shown + (f" and {len(items) - MAX_LISTED} more" if len(items) > MAX_LISTED else "")


def message(store: Path, repo: str, entry: dict, previous: dict | None, status_url: str | None) -> str:
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(entry["time"] or entry["published"]))
    sha = entry["sha256"][:12]
    if entry.get("manifest") and status_url:
        version = f"<{status_url}/manifest.html?id={entry['manifest']}|{sha}>"
    else:
        version = f"`{sha}`"
    lines = [f"*{repo}* updated · {when} · {version}"]

    new = packages(store, repo, entry["sha256"])
    old = packages(store, repo, previous["sha256"]) if previous else None
    if new is not None and old is not None:
        updated = [f"{n} {old[n]} → {new[n]}" for n in sorted(new) if n in old and old[n] != new[n]]
        added = [f"{n} {new[n]}" for n in sorted(new) if n not in old]
        removed = [f"{n} {old[n]}" for n in sorted(old) if n not in new]
        if updated:
            lines.append(f"• {len(updated)} updated: {listing(updated)}")
        if added:
            lines.append(f"• {len(added)} added: {listing(added)}")
        if removed:
            lines.append(f"• {len(removed)} removed: {listing(removed)}")
        if not (updated or added or removed):
            lines.append("• no package changes (rebuilt database)")
    elif new is not None:
        lines.append(f"• {len(new)} packages")

    facts = []
    if entry.get("size"):
        facts.append(f"database {human(entry['size'])}")
    if previous:
        patch = store / "patches" / repo / f"{previous['sha256'][:16]}-{entry['sha256'][:16]}.pdp"
        if patch.exists():
            facts.append(f"patch from the previous version {human(patch.stat().st_size)}")
    if not entry.get("manifest"):
        facts.append("empty database" if entry.get("reason") == "empty" else "kept whole (no delta)")
    if facts:
        lines.append("_" + " · ".join(facts) + "_")
    return "\n".join(lines)


def post(url: str, text: str) -> None:
    data = json.dumps({"text": text, "unfurl_links": False}).encode()
    request = urllib.request.Request(url, data, {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        response.read()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--store", type=Path, default=Path("/srv/www/pacdelta"))
    parser.add_argument("--config", type=Path, default=Path("/etc/pacdelta/slack.env"))
    parser.add_argument("--state", type=Path, default=STATE)
    parser.add_argument("--repos", help="comma-separated repositories (default: all in the store)")
    parser.add_argument("--dry-run", action="store_true", help="print the messages instead of posting them")
    parser.add_argument("--resend", type=int, metavar="N", help="post the last N versions of each repository")
    args = parser.parse_args(argv)

    config = read_config(args.config) if args.config.exists() else {}
    url = os.environ.get("SLACK_WEBHOOK_URL") or config.get("SLACK_WEBHOOK_URL")
    status_url = (os.environ.get("STATUS_URL") or config.get("STATUS_URL") or "").rstrip("/") or None
    if not url and not args.dry_run:
        print(f"error: no SLACK_WEBHOOK_URL (set it in {args.config})", file=sys.stderr)
        return 1

    repos = (
        args.repos.split(",")
        if args.repos
        else sorted(p.stem for p in (args.store / ".pacdelta" / "archive").glob("*.jsonl"))
    )
    try:
        state = json.loads(args.state.read_text())
    except FileNotFoundError:
        state = None
    first_run = state is None
    state = state or {}

    pending = []  # (published, repo, entry, previous)
    for repo in repos:
        entries = archive(args.store, repo)
        if not entries:
            continue
        if args.resend:
            new = entries[-args.resend :]
        elif first_run or repo not in state:
            new = []  # start from here, don't post the history
        else:
            new = [e for e in entries if e["published"] > state[repo]]
        for e in new:
            i = entries.index(e)
            pending.append((e["published"], repo, e, entries[i - 1] if i else None))
        state[repo] = max(state.get(repo, 0), entries[-1]["published"])
    pending.sort(key=lambda p: (p[0], p[1]))

    texts = [message(args.store, repo, e, prev, status_url) for _, repo, e, prev in pending[:MAX_MESSAGES]]
    if len(pending) > MAX_MESSAGES:
        rest = pending[MAX_MESSAGES:]
        counts: dict[str, int] = {}
        for _, repo, _, _ in rest:
            counts[repo] = counts.get(repo, 0) + 1
        texts.append(f"…and {len(rest)} more versions: " + ", ".join(f"{r} ×{n}" for r, n in sorted(counts.items())))

    for text in texts:
        if args.dry_run:
            print(text, end="\n\n")
        else:
            post(url, text)
    if not args.dry_run and not args.resend:
        args.state.parent.mkdir(parents=True, exist_ok=True)
        tmp = args.state.with_name(f".{args.state.name}.tmp")
        tmp.write_text(json.dumps(state, indent=1) + "\n")
        os.replace(tmp, args.state)
    if first_run and not args.resend:
        print("first run: recorded the end of the archive logs, nothing posted")
    elif not args.dry_run:
        print(f"posted {len(texts)} message(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
