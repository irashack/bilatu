"""Callers' path patterns: Firecrawl's includePaths/excludePaths and Tavily's select_paths/exclude_paths.

A caller's regular expression runs on the server's event loop, so a backtracking pattern such as
`(a|aa)+$` would freeze every request for minutes. The patterns run in the `regex` module, which
takes a timeout, and one request gets MATCH_BUDGET seconds of matching in all. A pattern that runs
out of time matches nothing, and so does every later path of that request: the filter fails closed.
"""
import re
import time

import regex

MATCH_BUDGET = 0.5  # seconds of pattern matching per request
MAX_PATTERNS = 20  # patterns per list
MAX_PATTERN_CHARS = 200
PatternError = regex.error


class PathFilter:
    """Raises PatternError when a pattern does not compile."""

    def __init__(self, include: list[str], exclude: list[str]):
        self.include = [regex.compile(p) for p in include]
        self.exclude = [regex.compile(p) for p in exclude]
        self.left = MATCH_BUDGET
        self.exhausted = False

    def __bool__(self) -> bool:
        return bool(self.include or self.exclude)

    def coverage(self, missing: str = "") -> dict:
        """Report incomplete filtering alongside any limits on the source data."""
        if self.exhausted:
            missing = ". ".join(filter(None, (missing, "the path filter ran out of time")))
        return {"partial": True, "warning": missing} if missing else {}

    def _search(self, pattern, path: str) -> bool:
        if self.left <= 0:
            raise TimeoutError
        started = time.monotonic()
        try:
            return pattern.search(path, timeout=self.left) is not None
        finally:
            self.left -= time.monotonic() - started

    def keep(self, path: str) -> bool:
        if self.exhausted:
            return False
        try:
            if self.include and not any(self._search(p, path) for p in self.include):
                return False
            return not any(self._search(p, path) for p in self.exclude)
        except TimeoutError:
            self.exhausted = True
            return False


def path_filter(include: list[str] | None, exclude: list[str] | None) -> PathFilter:
    """The MCP tools' include_paths and exclude_paths. Raises ValueError with the reason."""
    for name, values in (("include_paths", include or []), ("exclude_paths", exclude or [])):
        if len(values) > MAX_PATTERNS or any(len(v) > MAX_PATTERN_CHARS for v in values):
            raise ValueError(f"{name} takes at most {MAX_PATTERNS} patterns of {MAX_PATTERN_CHARS} characters")
    try:
        return PathFilter(include or [], exclude or [])
    except PatternError as exc:
        raise ValueError(f"a path pattern is not a regular expression: {exc}") from exc


def matching_links(links: list[str], search: str) -> list[str]:
    """The links with a word of `search` in their URL, those with the most words first. A word in
    every link (the site's own name) tells them apart no better than none, unless no other word is found."""
    words = set(re.findall(r"\w+", search.lower()))
    telling = {word for word in words if not all(word in link.lower() for link in links)}
    if any(word in link.lower() for word in telling for link in links):
        words = telling
    scored = [(sum(word in link.lower() for word in words), link) for link in links]
    return [link for score, link in sorted(scored, key=lambda pair: -pair[0]) if score]
