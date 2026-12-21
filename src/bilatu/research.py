"""Bounded, extractive research. Evidence comes from fetched pages, never snippets."""
import asyncio
import json

import httpx

from .excerpt import _tokens, excerpt
from .guard import TargetRefused
from .search import url_key
from .views import sections


def _size(value):
    return len(json.dumps(value, ensure_ascii=False))


def _passage(page, query, room):
    text = page.markdown or page.raw
    terms = set(_tokens(query))
    if terms and not any(t in terms for t in _tokens(text)):
        return None
    # Leave room for JSON escaping. Re-excerpt instead of clipping away the match.
    limit = room
    for _ in range(5):
        if limit < 32:
            break
        markdown, info = excerpt(text, query, limit)
        if info.get("no_match") or not markdown.strip():
            return None
        if terms and not terms.intersection(_tokens(markdown)):
            return None
        headings = [s.heading[:120] for s in sections(markdown) if s.heading][:5]
        result = {"markdown": markdown, "headings": headings, "clipped": len(text) > len(markdown)}
        excess = _size(result) - room
        if excess <= 0:
            return result
        limit -= excess
    return {}


async def collect(state, query, sources, max_chars, *, fresh=False, **options):
    if not query.strip() or not 1 <= sources <= 8:
        raise ValueError("provide a query and request between 1 and 8 sources")
    budget = min(max_chars, state.cfg.max_chars)
    if budget < 512:
        raise ValueError("research needs at least 512 characters")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + min(state.cfg.fetch_deadline, state.cfg.research_deadline)
    out = {"sources": [], "unavailable": [], "partial": False}
    try:
        async with asyncio.timeout_at(deadline):
            rows = await state.search(query, limit=sources * 2, merge=True, fresh=fresh, **options)
    except TimeoutError:
        return {**out, "partial": True, "reason": "search_timeout"}
    seen = set()
    selected = []
    for row in rows:
        key = url_key(row["url"])
        if key not in seen:
            seen.add(key)
            selected.append(row)
        if len(selected) == sources:
            break

    slots = asyncio.Semaphore(3)

    async def read(row):
        try:
            async with asyncio.timeout_at(deadline), slots:
                page = await state.fetcher.fetch(row["url"], fresh=fresh,
                                                 deadline=max(0, deadline - loop.time()))
                return (page, "") if page.ok else (None, page.reason or "failed")
        except TargetRefused:
            return None, "refused"
        except TimeoutError:
            return None, "timeout"
        except (httpx.HTTPError, OSError, RuntimeError, ValueError):
            return None, "failed"

    pages = await asyncio.gather(*(read(row) for row in selected))
    remaining = sum(page is not None for page, _ in pages)
    for row, (page, reason) in zip(selected, pages):
        url = row["url"]
        if page:
            item = {"url": url, "title": (page.title or row.get("title") or "")[:160],
                    "partial": page.partial}
            if page.landed and page.landed != url:
                item["landed"] = page.landed
            # Under very small budgets favor higher-ranked pages over a long
            # list of omitted items crowding out all the evidence.
            free = budget - _size(out)
            room = min(free, max(384, free // remaining)) - _size(item) - 4
            remaining -= 1
            passage = _passage(page, query, room) if room > 0 else {}
            if passage:
                out["sources"].append({**item, **passage})
                out["partial"] |= page.partial
                continue
            reason = "no_match" if passage is None else "budget"
        out["partial"] = True
        failure = {"url": url, "reason": reason}
        if _size(out) + _size(failure) + 2 <= budget:
            out["unavailable"].append(failure)
    out["partial"] |= len(out["sources"]) < sources
    return out
