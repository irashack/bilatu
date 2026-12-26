"""Bounded, extractive research. Evidence comes from fetched pages, never snippets."""
import asyncio
import hashlib
import json

import httpx

from .convert import off_loop
from .excerpt import _tokens, excerpt
from .guard import TargetRefused, site_of
from .search import host_matches, url_key
from .views import sections


def _size(value):
    return len(json.dumps(value, ensure_ascii=False))


def _passage(page, query, room):
    text = page.markdown or page.raw
    terms = set(_tokens(query))
    # Leave room for JSON escaping. Re-excerpt instead of clipping away the match.
    limit = room
    for _ in range(5):
        if limit < 32:
            break
        markdown, info = excerpt(text, query, limit)
        # _read already matched searchable terms on the full page. If the match
        # disappeared during clipping, report a budget miss rather than no_match.
        if info.get("no_match") or not markdown.strip():
            return {} if terms else None
        if terms and not any(t in terms for t in _tokens(markdown)):
            return {}
        headings = [s.heading[:120] for s in sections(markdown) if s.heading][:5]
        result = {"markdown": markdown, "headings": headings, "clipped": len(text) > len(markdown)}
        excess = _size(result) - room
        if excess <= 0:
            return result
        limit -= excess
    return {}


async def _read(state, row, terms, fresh, deadline, on_site=lambda url: True):
    try:
        async with asyncio.timeout_at(deadline):
            page = await state.fetcher.fetch(row["url"], fresh=fresh,
                                            deadline=max(0, deadline - asyncio.get_running_loop().time()))
            if not page.ok:
                return None, page.reason or "failed"
            if page.landed and not on_site(page.landed):
                return None, "other_site"          # a redirect left the sites asked for
            text = page.markdown or page.raw
            if terms and not await off_loop(len(text), lambda: any(t in terms for t in _tokens(text))):
                return None, "no_match"
            # The start of a paywalled article gives way to a whole one, when there is one.
            return page, "paywall" if page.paywalled else ""
    except TargetRefused:
        return None, "refused"
    except TimeoutError:
        return None, "timeout"
    except (httpx.HTTPError, OSError, RuntimeError, ValueError):
        return None, "failed"


# A canceled browser read can still be closing the tab and session. Keep a strong
# reference until its cleanup finishes without adding that wait to the answer.
_closing = set()


def _finished(task):
    _closing.discard(task)
    if not task.cancelled():
        task.exception()


def cancel_pending(tasks):
    """Cancel unused work and observe its eventual result, including cleanup errors."""
    for task in tasks:
        if task.done():
            _finished(task)
        else:
            _closing.add(task)
            task.add_done_callback(_finished)
            task.cancel()


# Shorter texts can be equal without being one article.
SAME_TEXT_CHARS = 400


def _identity(row, page):
    """What makes two pages one source: the address they ended on, or the same text."""
    keys = {url_key(page.landed or row["url"])}
    text = " ".join((page.markdown or page.raw).split())
    if len(text) >= SAME_TEXT_CHARS:
        keys.add(hashlib.sha256(text.encode("utf-8", "replace")).hexdigest())
    return keys


async def _read_ranked(state, rows, terms, sources, fresh, deadline, on_site=lambda url: True, *, explicit=False):
    """Start in rank order. Use at most one spare read and three slots in total."""
    loop = asyncio.get_running_loop()
    delay = state.cfg.research_hedge_delay
    sites = [site_of(row["url"]) for row in rows]
    waiting = list(range(len(rows)))
    active = {}
    ready = {}
    failed = {}
    spare = {}      # paywalled starts: used when nothing better was read
    seen = set()    # what the ready pages are (_identity)
    try:
        while len(ready) < sources and (waiting or active):
            now = loop.time()
            if now >= deadline:
                failed.update((i, "timeout") for i in active)
                if explicit:  # Every requested URL matters, unlike unused search alternatives.
                    failed.update((i, "timeout") for i in waiting)
                break
            wake = deadline
            while waiting and len(active) < 3:
                occupied = {sites[i] for i in active}
                # Keep a slot free instead of queuing behind our own in-flight
                # request. The Fetcher still enforces pacing across all callers.
                index = next((i for i in waiting if sites[i] not in occupied), None)
                if index is None:
                    break
                extra = len(ready) + len(active) - sources
                if extra > 0:
                    break
                kind = "primary" if index < sources else "replacement"
                if extra == 0 or index >= sources + len(failed):
                    # Do not penalize the fast path with redundant work. When
                    # ranks are queued at one site, another site can race them.
                    if not active:
                        break
                    due = min(start for _, start in active.values()) + delay
                    if now < due:
                        wake = min(wake, due)
                        break
                    kind = "hedge"
                waiting.remove(index)
                state.metrics.inc("bilatu_research_reads_total", kind=kind)
                task = asyncio.create_task(_read(state, rows[index], terms, fresh, deadline, on_site))
                active[index] = task, now
            if not active:
                break
            done, _ = await asyncio.wait([task for task, _ in active.values()],
                                         timeout=max(0, wake - loop.time()),
                                         return_when=asyncio.FIRST_COMPLETED)
            for i, (task, _) in list(active.items()):
                if task in done:
                    del active[i]
                    page, reason = task.result()
                    if page and not reason:
                        keys = _identity(rows[i], page)
                        if keys & seen:
                            failed[i] = "duplicate"
                        else:
                            ready[i] = page
                            seen |= keys
                    elif page:
                        spare[i], failed[i] = page, reason
                    else:
                        failed[i] = reason
    finally:
        cancel_pending(task for task, _ in active.values())
    for i in sorted(spare):
        if len(ready) >= sources:
            break
        keys = _identity(rows[i], spare[i])
        if keys & seen:
            failed[i] = "duplicate"
            continue
        seen |= keys
        ready[i] = spare[i]
        del failed[i]
    return [(rows[i], ready[i]) for i in sorted(ready)[:sources]], [
        {"url": rows[i]["url"], "reason": failed[i]} for i in sorted(failed)]


def _known(urls):
    """The caller's own addresses as rows, each once, and the ones that are none."""
    rows, bad, seen = [], [], set()
    for url in urls:
        try:
            site_of(url)
            key = url_key(url)
        except ValueError:
            bad.append({"url": url[:500], "reason": "invalid_url"})
            continue
        if key not in seen:
            seen.add(key)
            rows.append({"url": url})
    return rows, bad


async def _search(state, query, sources, fresh, options):
    results = await state.search(query, limit=sources * 2, merge=True, research_sources=sources,
                                 fresh=fresh, **options)
    rows = []
    seen = set()
    for row in results:
        try:
            site_of(row["url"])
        except ValueError:
            continue
        key = url_key(row["url"])
        if key not in seen:
            rows.append(row)
            seen.add(key)
        if len(rows) == 2 * sources:
            break
    return rows


async def collect(state, query, sources, max_chars, *, fresh=False, urls=None, **options):
    """`urls`: read these pages instead of searching for some."""
    if urls is not None:
        if not 1 <= len(urls) <= 8:
            raise ValueError("urls takes 1 to 8 addresses; leave it out to search")
        if any(options.values()):
            raise ValueError("urls names the pages to read: leave out dates and domain options")
        sources = len(urls)
    if not query.strip() or not 1 <= sources <= 8:
        raise ValueError("provide a query and request between 1 and 8 sources")
    budget = min(max_chars, state.cfg.max_chars)
    if budget < 512:
        raise ValueError("research needs at least 512 characters")
    loop = asyncio.get_running_loop()
    start = loop.time()
    deadline = start + min(state.cfg.fetch_deadline, state.cfg.research_deadline)
    outcome = "error"
    try:
        bad = []
        if urls is not None:
            rows, bad = _known(urls)
            sources = len(rows) + len(bad)
            searched = start
        else:
            try:
                async with asyncio.timeout_at(deadline):
                    rows = await _search(state, query, sources, fresh, options)
            except TimeoutError:
                outcome = "empty"
                return {"sources": [], "unavailable": [], "partial": True, "reason": "search_timeout"}
            finally:
                searched = loop.time()
                state.metrics.observe("bilatu_research_duration_seconds", searched - start, phase="search")
        wanted, unwanted = options.get("include_domains"), options.get("exclude_domains")

        def on_site(url):
            return (not wanted or host_matches(url, wanted)) and not (unwanted and host_matches(url, unwanted))
        pages, failures = await _read_ranked(state, rows, set(_tokens(query)), sources, fresh, deadline, on_site,
                                             explicit=urls is not None)
        failures += bad
        size = sum(len(page.markdown or page.raw) for _, page in pages)
        out = await off_loop(size, _bundle, pages, failures, sources, query, budget)
        state.metrics.observe("bilatu_research_duration_seconds", loop.time() - searched, phase="read")
        outcome = "empty" if not out["sources"] else "partial" if out["partial"] else "complete"
        return out
    finally:
        state.metrics.observe("bilatu_research_duration_seconds", loop.time() - start, phase="total")
        state.metrics.inc("bilatu_research_requests_total", outcome=outcome)


def _bundle(pages, failures, sources, query, budget):
    # Reserve the budget for evidence first. A failed candidate that was
    # replaced does not make a complete set of requested sources partial.
    out = {"sources": [], "unavailable": [], "partial": False}
    for remaining, (row, page) in zip(range(len(pages), 0, -1), pages):
        url = row["url"]
        item = {"url": url, "title": (page.title or row.get("title") or "")[:160],
                "partial": page.partial}
        if page.landed and page.landed != url:
            item["landed"] = page.landed
        if page.note:
            item["note"] = page.note[:200]
        if row.get("published_at"):
            item.update((name, row[name]) for name in ("published_at", "date_source") if row.get(name))
        free = budget - _size(out)
        room = min(free, max(384, free // remaining)) - _size(item) - 4
        passage = _passage(page, query, room) if room > 0 else {}
        if passage:
            out["sources"].append({**item, **passage})
            out["partial"] |= page.partial
        else:
            failures.append({"url": url, "reason": "no_match" if passage is None else "budget"})
    for failure in failures:
        if _size(out) + _size(failure) + 2 <= budget:
            out["unavailable"].append(failure)
    out["partial"] |= len(out["sources"]) < sources
    return out
