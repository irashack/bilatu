"""How much runs at once: crawls (per token and in all) and page reads (in all)."""
from __future__ import annotations

import asyncio
from collections import Counter, deque
from contextlib import asynccontextmanager

# Crawls running at once, over MCP and both compatible APIs together. One token may run only
# CRAWLS_PER_TOKEN of them, so it can't hold every place.
CRAWLS_AT_ONCE = 4
CRAWLS_PER_TOKEN = 2
# How long a caller that waits for its answer (MCP, Tavily) waits for a crawl's place.
CRAWL_WAIT_SECONDS = 30.0
# Page reads running at once. An answer from the cache or from another caller's read takes no place.
FETCHES_AT_ONCE = 24


class Busy(Exception):
    """No place came free in time."""


class Slots:
    """`total` places, at most `each` for one owner. Waiting callers get them in order; one whose
    owner is at its limit does not hold up the others."""

    def __init__(self, total: int, each: int | None = None):
        self.total, self.each = total, total if each is None else each
        self.held: Counter[str] = Counter()
        self._waiting: deque[tuple[str, asyncio.Future]] = deque()

    def full_for(self, owner: str) -> bool:
        """Whether `owner` is at its own limit."""
        return self.held[owner] >= self.each

    def take(self, owner: str = "") -> bool:
        """A place now, or False. Give it back with give()."""
        if self.held.total() >= self.total or self.full_for(owner):
            return False
        self.held[owner] += 1
        return True

    def give(self, owner: str = "") -> None:
        self.held[owner] -= 1
        if self.held[owner] <= 0:
            del self.held[owner]
        for entry in list(self._waiting):
            if self.held.total() >= self.total:
                break
            who, place = entry
            if not place.done() and self.take(who):
                self._waiting.remove(entry)
                place.set_result(None)

    @asynccontextmanager
    async def hold(self, owner: str = "", wait: float = 0.0):
        """A place for the block, waited for at most `wait` seconds; Busy when there is none."""
        if not self.take(owner):
            await self._wait(owner, wait)
        try:
            yield
        finally:
            self.give(owner)

    async def _wait(self, owner: str, wait: float) -> None:
        entry = owner, asyncio.get_running_loop().create_future()
        self._waiting.append(entry)
        try:
            await asyncio.wait([entry[1]], timeout=max(0.0, wait))
        except asyncio.CancelledError:
            if entry[1].done():         # the place came with the cancellation
                self.give(owner)
            raise
        finally:
            if entry in self._waiting:
                self._waiting.remove(entry)
        if not entry[1].done():
            raise Busy
