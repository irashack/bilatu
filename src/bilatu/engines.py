"""The lane search: Bilatu reads search engines' own HTML results pages through its fetch lanes and
parses them. It needs no API key and no search service of its own, and it leaves through the lanes'
exits, so it still answers when the metasearch backend (Degoog, SearXNG) or its exit is down."""
from __future__ import annotations

import asyncio
import html as htmllib
import logging
import re
from typing import TYPE_CHECKING

import httpx
from urllib.parse import parse_qs, quote_plus, unquote, urlsplit

from .search import FROM_RANGE, combine_results

if TYPE_CHECKING:
    from .fetcher import Fetcher

log = logging.getLogger("bilatu")

_ELEMENT = re.compile(r"<(a|p)\b([^>]*)>(.*?)</\1\s*>", re.I | re.S)
_TAG = re.compile(r"<[^>]+>")


def _attr(attrs: str, name: str) -> str:
    m = re.search(rf"""\b{name}\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", attrs, re.I)
    return htmllib.unescape(next((g for g in m.groups() if g is not None), "")) if m else ""


def _classes(attrs: str) -> set[str]:
    return set(_attr(attrs, "class").split())


def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", htmllib.unescape(_TAG.sub(" ", fragment))).strip()


def _public(url: str, own: tuple[str, ...]) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return parts.scheme in ("http", "https") and bool(host) and not any(
        host == d or host.endswith("." + d) for d in own)


def _ddg_target(href: str) -> str:
    """DuckDuckGo wraps each result as //duckduckgo.com/l/?uddg=<the address>."""
    if href.startswith("//"):
        href = "https:" + href
    try:
        parts = urlsplit(href)
    except ValueError:
        return ""
    if (parts.hostname or "").endswith("duckduckgo.com") and parts.path == "/l/":
        return (parse_qs(parts.query).get("uddg") or [""])[0]
    return href


def parse_duckduckgo(page: str) -> list[dict]:
    """html.duckduckgo.com/html/: each result's title link has class result__a and its snippet
    class result__snippet; ads point at duckduckgo.com/y.js and are dropped."""
    rows: list[dict] = []
    for m in _ELEMENT.finditer(page):
        classes = _classes(m.group(2))
        if "result__a" in classes:
            url = _ddg_target(_attr(m.group(2), "href"))
            rows.append({"title": _text(m.group(3)), "url": url, "snippet": "", "engines": ["duckduckgo"]})
        elif "result__snippet" in classes and rows and not rows[-1]["snippet"]:
            rows[-1]["snippet"] = _text(m.group(3))
    return [r for r in rows if r["title"] and _public(r["url"], ("duckduckgo.com",))]


def _yahoo_target(href: str) -> str:
    """Yahoo may wrap a result as r.search.yahoo.com/.../RU=<the address, escaped>/RK=..."""
    m = re.search(r"/RU=([^/]+)/R[KS]=", href)
    if m:
        try:
            host = urlsplit(href).hostname or ""
        except ValueError:
            return ""
        if host == "yahoo.com" or host.endswith(".yahoo.com"):
            return unquote(m.group(1))
    return href


# "algo" as a whole class name: inside a result, newer markup has a favicon div with class
# algo-favicon, and \b matches at the hyphen, which would split every result in two.
_YAHOO_RESULT = re.compile(
    r"""<div\b[^>]*\bclass\s*=\s*["'](?:[^"']*\s)?algo(?=["'\s])[^"']*["'][^>]*>""", re.I)


def parse_yahoo(page: str) -> list[dict]:
    """search.yahoo.com/search: each organic result is a div with class algo (the class name
    itself, not algo-sr or algo-favicon); in it, the title link (an aria-label, or the text of its
    h3), and the snippet in a div with class compText. Sitelinks under a result are not rows.
    Ads live in other blocks and point at Yahoo or Bing click URLs."""
    rows: list[dict] = []
    starts = [m.start() for m in _YAHOO_RESULT.finditer(page)] + [len(page)]
    for a, b in zip(starts, starts[1:]):
        block = page[a:b]
        link = re.search(r"<a\b([^>]*\bhref\s*=[^>]*)>(.*?)</a\s*>", block, re.I | re.S)
        if not link:
            continue
        url = _yahoo_target(_attr(link.group(1), "href"))
        h3 = re.search(r"<h3\b[^>]*>(.*?)</h3\s*>", block, re.I | re.S)
        title = _attr(link.group(1), "aria-label") or (_text(h3.group(1)) if h3 else _text(link.group(2)))
        snip = re.search(r"""<div\b[^>]*\bclass\s*=\s*["'][^"']*\bcompText\b[^>]*>(.*?)</div\s*>""", block, re.I | re.S)
        rows.append({"title": title, "url": url, "snippet": _text(snip.group(1)) if snip else "",
                     "engines": ["yahoo"]})
    return [r for r in rows if r["title"] and _public(r["url"], ("yahoo.com", "bing.com", "yahoo.net"))]


ENGINES = {
    "duckduckgo": ("https://html.duckduckgo.com/html/?q={q}", parse_duckduckgo),
    "yahoo": ("https://search.yahoo.com/search?p={q}", parse_yahoo),
}

# Engines whose results page takes an exact date range, and how. Their rows are inside the range on
# the engine's word, which `date_source` says.
DATE_RANGE = {"duckduckgo": "&df={0}..{1}"}


def merge(lists: list[list[dict]]) -> list[dict]:
    """Interleave the engines' results and combine their attribution."""
    return combine_results(lists)


class LaneSearch:
    """A search backend: the configured engines' results pages, read through the fetch lanes in
    parallel and merged. Web search only: other kinds answer with nothing."""

    def __init__(self, fetcher: Fetcher, engines: tuple[str, ...] | list[str], timeout: float):
        self.fetcher, self.engines, self.timeout = fetcher, list(engines), timeout

    async def _engine(self, name: str, query: str, fresh: bool = False, budget: float | None = None,
                      dates: tuple[str, str] | None = None) -> list[dict]:
        template, parse = ENGINES[name]
        ranged = DATE_RANGE.get(name) if dates else None
        address = template.format(q=quote_plus(query)) + (ranged.format(*dates) if ranged else "")
        limit = min(self.timeout, budget) if budget else self.timeout
        try:
            # The fetch gets the engine's time as its own deadline, so its ladder spreads that
            # time over the lanes (each step leaves some for the next) instead of being cut off
            # in its first step; the outer wait is a backstop.
            page = await asyncio.wait_for(self.fetcher.fetch(address, raw=True, fresh=fresh, deadline=limit), limit + 1)
        except (asyncio.TimeoutError, httpx.HTTPError, ValueError, RuntimeError, OSError) as exc:
            log.info("lane search %s failed: %s", name, type(exc).__name__)
            return []
        if not page.ok:
            log.info("lane search %s: no lane got its results page", name)
            return []
        rows = parse(page.raw or page.markdown)
        if not rows:
            log.info("lane search %s: a results page with no results (%d chars)", name, len(page.raw))
        return [{**row, "date_source": FROM_RANGE} for row in rows] if ranged else rows

    async def search(self, query: str, kind: str = "web", fresh: bool = False,
                     budget: float | None = None, dates: tuple[str, str] | None = None) -> list[dict]:
        """`dates`: the first and last day asked for, for the engines that take a range. `fresh`: read
        the results pages again rather than from the page cache. `budget`: the seconds left
        of the search's deadline (the engines run in parallel)."""
        if kind != "web" or not self.engines:
            return []
        timeout = self.timeout if budget is None else min(self.timeout, budget)
        tasks = [asyncio.create_task(self._engine(name, query, fresh, timeout, dates)) for name in self.engines]
        try:
            done, _ = await asyncio.wait(tasks, timeout=timeout)
            return merge([task.result() for task in tasks if task in done])
        finally:
            # A fetch may still be closing a tab when cancelled. Its cleanup should not hold
            # up results already found by another engine.
            for task in tasks:
                if not task.done():
                    task.cancel()
                task.add_done_callback(_observe_engine_task)


def _observe_engine_task(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()


class SearchDegraded(RuntimeError):
    """Every search backend failed or came back empty. An empty answer is not taken as "nothing
    matches": callers see an error, not a success with no results."""

    def __init__(self, outcomes: list[tuple[str, str]]):
        self.outcomes = outcomes
        detail = "; ".join(f"{name}: {result}" for name, result in outcomes)
        super().__init__(f"search degraded: every search backend failed or came back empty ({detail})")
