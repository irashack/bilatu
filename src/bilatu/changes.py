"""Change tracking, Firecrawl's `changeTracking` scrape format: each tracked scrape keeps the page's
markdown as a snapshot and compares the next scrape of that URL with it. Snapshots are scoped to
the token (Firecrawl scopes them to the team) and an optional tag. Each token keeps at most
SNAPSHOTS_PER_OWNER of them (the least recently scraped go first), and one not scraped for
SNAPSHOT_MAX_AGE seconds is forgotten."""
from __future__ import annotations

import difflib
import hashlib
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("bilatu")
GONE = (404, 410)
SNAPSHOTS_PER_OWNER = 1000
SNAPSHOT_MAX_AGE = 90 * 86400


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


def page_hash(markdown: str) -> str:
    """The whole normalized page's hash: what decides whether it changed."""
    return hashlib.sha256("\n".join(_normal(markdown)).encode()).hexdigest()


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
    """The last tracked markdown per (token, tag, URL): files in `directory`, or memory only.
    `index` keeps, per owner, each snapshot's key and when it was written, to cap and expire them."""

    def __init__(self, directory: str | None, max_chars: int, per_owner: int = SNAPSHOTS_PER_OWNER,
                 max_age: float = SNAPSHOT_MAX_AGE):
        self.dir = Path(directory) if directory else None
        self.max_chars = max_chars
        self.per_owner = per_owner
        self.max_age = max_age
        self.memory: dict[str, dict] = {}
        self.index: dict[str, dict[str, float]] = {}
        self.lock = threading.Lock()
        if self.dir:
            self.dir.mkdir(parents=True, exist_ok=True)
            self._load_index()

    def _load_index(self) -> None:
        """Rebuild the index from the files. A snapshot written before owners were recorded
        counts under the owner "" and expires by its file's age."""
        for path in self.dir.glob("*.json"):
            try:
                written = path.stat().st_mtime
                owner = json.loads(path.read_text()).get("owner", "")
            except (OSError, ValueError, AttributeError):
                continue
            self.index.setdefault(str(owner), {})[path.stem] = written
        with self.lock:
            self._prune(time.time())

    @staticmethod
    def key(owner: str, tag: str | None, url: str) -> str:
        return hashlib.sha256(json.dumps([owner, tag, url]).encode()).hexdigest()[:40]

    def _drop(self, key: str) -> None:
        if self.dir is None:
            self.memory.pop(key, None)
            return
        try:
            (self.dir / f"{key}.json").unlink()
        except OSError:
            pass

    def _prune(self, now: float) -> None:
        """Forget snapshots past max_age, then each owner's oldest past per_owner (lock held)."""
        for owner, keys in list(self.index.items()):
            for key, written in list(keys.items()):
                if now - written > self.max_age:
                    del keys[key]
                    self._drop(key)
            if len(keys) > self.per_owner:
                for key in sorted(keys, key=keys.get)[: len(keys) - self.per_owner]:
                    del keys[key]
                    self._drop(key)
            if not keys:
                del self.index[owner]

    def _written(self, key: str) -> float | None:
        for keys in self.index.values():
            if key in keys:
                return keys[key]
        return None

    def get(self, key: str) -> dict | None:
        with self.lock:
            written = self._written(key)
            if written is None or time.time() - written > self.max_age:
                return None
            if self.dir is None:
                return self.memory.get(key)
            path = self.dir / f"{key}.json"
            try:
                return json.loads(path.read_text())
            except (OSError, ValueError):
                return None

    def put(self, key: str, snap: dict, owner: str = "") -> None:
        with self.lock:
            snap = {**snap, "owner": owner}
            now = time.time()
            for other, keys in self.index.items():
                if other != owner:
                    keys.pop(key, None)
            self.index.setdefault(owner, {})[key] = now
            self._prune(now)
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
                self.index.get(owner, {}).pop(key, None)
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
            self.put(key, {"at": now, "markdown": previous["markdown"] if previous else "",
                           "truncated": bool(previous and previous.get("truncated")), "gone": True}, owner)
            return out
        # The whole page decides "same" or "changed" (its hash); only the kept copy, which the
        # next diff is made from, is bounded by max_chars.
        digest = page_hash(markdown)
        kept, truncated = markdown[: self.max_chars], len(markdown) > self.max_chars
        if previous is None or previous.get("gone"):
            out["changeStatus"] = "new" if previous is None else "changed"
        elif previous.get("hash"):
            out["changeStatus"] = "same" if previous["hash"] == digest else "changed"
        else:
            # A snapshot from before hashes were kept: compare what it holds.
            out["changeStatus"] = "same" if _normal(previous["markdown"]) == _normal(kept) else "changed"
        if out["changeStatus"] == "changed" and "git-diff" in options["modes"]:
            out["diff"] = git_diff(previous["markdown"] if previous else "", kept)
            if truncated or (previous and previous.get("truncated")):
                # The change may lie past the kept part: the diff can be empty or partial.
                out["diffIncomplete"] = True
        self.put(key, {"at": now, "markdown": kept, "hash": digest, "truncated": truncated}, owner)
        return out
