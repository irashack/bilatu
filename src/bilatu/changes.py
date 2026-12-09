"""Change tracking, Firecrawl's `changeTracking` scrape format: each tracked scrape keeps the page's
markdown as a snapshot and compares the next scrape of that URL with it. Snapshots are scoped to
the token (Firecrawl scopes them to the team) and an optional tag, and don't expire."""
from __future__ import annotations

import difflib
import hashlib
import json
import logging
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("bilatu")
GONE = (404, 410)


def options_of(body: dict, version: int) -> dict | None:
    """The changeTracking options of a scrape request, or None when it doesn't ask for it: v2's
    format object `{"type": "changeTracking", "modes": [...], "tag": ...}` or v1's
    `"changeTracking"` format name with `changeTrackingOptions`."""
    found = None
    for item in body.get("formats") or []:
        if item == "changeTracking":
            found = {}
        elif isinstance(item, dict) and item.get("type") == "changeTracking":
            found = dict(item)
    if found is None:
        return None
    extra = body.get("changeTrackingOptions")
    if isinstance(extra, dict):
        found = {**extra, **found}
    modes = found.get("modes") or []
    tag = found.get("tag")
    return {"modes": [m for m in modes if isinstance(m, str)] if isinstance(modes, list) else [],
            "tag": str(tag) if tag not in (None, "") else None}


def _normal(markdown: str) -> list[str]:
    lines = [line.rstrip() for line in markdown.replace("\r\n", "\n").split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    return lines


def git_diff(before: str, after: str) -> dict:
    """Firecrawl's `diff`: `text` like git diff's hunks, `json` as files, chunks and changes."""
    old, new = _normal(before), _normal(after)
    hunks = list(difflib.unified_diff(old, new, lineterm="", n=3))[2:]     # no ---/+++ header
    chunks: list[dict] = []
    ln_old = ln_new = 0
    for line in hunks:
        if line.startswith("@@"):
            m = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)", line)
            ln_old, ln_new = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
            chunks.append({"content": line, "changes": []})
            continue
        if not chunks:
            continue
        kind, text = line[:1], line[1:]
        if kind == "-":
            chunks[-1]["changes"].append({"type": "del", "ln": ln_old, "content": text})
            ln_old += 1
        elif kind == "+":
            chunks[-1]["changes"].append({"type": "add", "ln": ln_new, "content": text})
            ln_new += 1
        else:
            chunks[-1]["changes"].append({"type": "normal", "ln1": ln_old, "ln2": ln_new, "content": text})
            ln_old += 1
            ln_new += 1
    return {"text": "\n".join(hunks), "json": {"files": [{"chunks": chunks}] if chunks else []}}


class Snapshots:
    """The last tracked markdown per (token, tag, URL): files in `directory`, or memory only."""

    def __init__(self, directory: str | None, max_chars: int):
        self.dir = Path(directory) if directory else None
        self.max_chars = max_chars
        self.memory: dict[str, dict] = {}
        self.lock = threading.Lock()
        if self.dir:
            self.dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def key(owner: str, tag: str | None, url: str) -> str:
        return hashlib.sha256(json.dumps([owner, tag, url]).encode()).hexdigest()[:40]

    def get(self, key: str) -> dict | None:
        with self.lock:
            if self.dir is None:
                return self.memory.get(key)
            path = self.dir / f"{key}.json"
            try:
                return json.loads(path.read_text())
            except (OSError, ValueError):
                return None

    def put(self, key: str, snap: dict) -> None:
        with self.lock:
            if self.dir is None:
                self.memory[key] = snap
                return
            path = self.dir / f"{key}.json"
            tmp = path.with_suffix(".tmp")
            try:
                tmp.write_text(json.dumps(snap))
                os.replace(tmp, path)
            except OSError as exc:
                # A full or read-only disk costs the next comparison, not this scrape.
                log.warning("change tracking: could not keep a snapshot: %s", type(exc).__name__)

    def track(self, owner: str, url: str, markdown: str, status: int, options: dict) -> dict:
        """Compare this scrape with the last one and keep it as the next one's baseline."""
        key = self.key(owner, options.get("tag"), url)
        previous = self.get(key)
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        out: dict = {"previousScrapeAt": previous["at"] if previous else None, "visibility": "visible"}
        if status in GONE:
            # Gone now: removed if it was there before, and the baseline stays what it was.
            out["changeStatus"] = "removed" if previous and not previous.get("gone") else ("same" if previous else "new")
            self.put(key, {"at": now, "markdown": previous["markdown"] if previous else "", "gone": True})
            return out
        markdown = markdown[: self.max_chars]
        if previous is None or previous.get("gone"):
            out["changeStatus"] = "new" if previous is None else "changed"
        else:
            out["changeStatus"] = "same" if _normal(previous["markdown"]) == _normal(markdown) else "changed"
        if out["changeStatus"] == "changed" and "git-diff" in options["modes"]:
            out["diff"] = git_diff(previous["markdown"] if previous else "", markdown)
        self.put(key, {"at": now, "markdown": markdown})
        return out
