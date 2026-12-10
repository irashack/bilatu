"""Callers' path patterns: Firecrawl's includePaths/excludePaths and Tavily's select_paths/exclude_paths.

A caller's regular expression runs on the server's event loop, so a backtracking pattern such as
`(a|aa)+$` would freeze every request for minutes. The patterns run in the `regex` module, which
takes a timeout, and one request gets MATCH_BUDGET seconds of matching in all. A pattern that runs
out of time matches nothing, and so does every later path of that request: the filter fails closed.
"""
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
