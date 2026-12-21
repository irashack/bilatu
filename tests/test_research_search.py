import asyncio
from contextlib import asynccontextmanager

import httpx
import pytest

from bilatu.engines import LaneSearch, SearchDegraded
from bilatu.server import State
from test_bilatu import cfg
from test_search_options import reply, result

PRIMARY = "https://a.example/docs"
SECONDARY = "https://b.example/docs"


@asynccontextmanager
async def search_state(degoog, searxng, **config):
    state = State(cfg(searxng="http://searx", **config))
    await state.client.aclose()

    async def handle(request):
        route = degoog if request.url.host == "degoog" else searxng
        response = route()
        return await response if asyncio.iscoroutine(response) else response

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as state.client:
        yield state


async def test_research_keeps_grace_period_results_and_cancels_straggler(monkeypatch):
    lane_started = asyncio.Event()
    lane_cancelled = asyncio.Event()
    finish_cleanup = asyncio.Event()
    cleanup_done = asyncio.Event()

    async def lane_search(*args, **kwargs):
        lane_started.set()
        try:
            await asyncio.Future()
        finally:
            lane_cancelled.set()
            await finish_cleanup.wait()
            cleanup_done.set()

    async def searxng():
        await lane_started.wait()
        await asyncio.sleep(0.01)
        return reply(result(PRIMARY, engines=["brave"]))

    monkeypatch.setattr(LaneSearch, "search", lane_search)
    async with search_state(lambda: reply(result(PRIMARY, sources=["bing"])), searxng,
                            lane_search=("yahoo",), research_search_grace=0.05) as state:
        try:
            rows = await asyncio.wait_for(state.search("docs", 8, research_sources=1), timeout=1)
            await asyncio.wait_for(lane_cancelled.wait(), timeout=1)
            assert rows[0]["engines"] == ["bing", "brave"]
            assert not cleanup_done.is_set()
            assert state.metrics.get("bilatu_search_backend_answers_total", backend="lanes", result="cutoff") == 1
        finally:
            finish_cleanup.set()
        await asyncio.wait_for(cleanup_done.wait(), timeout=1)


async def test_research_waits_until_enough_distinct_date_eligible_results():
    async def searxng():
        await asyncio.sleep(0.02)
        return reply(result(SECONDARY, publishedDate="2026-01-01"))

    def degoog():
        return reply(result(PRIMARY, publishedAt="2026-01-01"),
                     result(PRIMARY + "?utm_source=r", publishedAt="2026-01-01"),
                     result("https://undated.example/docs"),
                     result("https://old.example/docs", publishedAt="2025-12-31"))

    async with search_state(degoog, searxng, research_search_grace=0) as state:
        rows = await state.search("docs", 8, research_sources=2, date_from="2026-01-01")
        assert [row["url"] for row in rows] == [PRIMARY, SECONDARY]


async def test_later_publication_conflict_clears_cutoff(monkeypatch):
    async def searxng():
        await asyncio.sleep(0.01)
        return reply(result(PRIMARY, publishedDate="2025-12-31"))

    async def lane_search(*args, **kwargs):
        await asyncio.sleep(0.08)
        return [result(SECONDARY, published_at="2026-01-01", engines=["yahoo"])]

    monkeypatch.setattr(LaneSearch, "search", lane_search)
    async with search_state(lambda: reply(result(PRIMARY, publishedAt="2026-01-01")), searxng,
                            lane_search=("yahoo",), research_search_grace=0.04) as state:
        rows = await state.search("docs", 8, research_sources=1, date_from="2026-01-01")
        assert [row["url"] for row in rows] == [SECONDARY]


async def test_research_cutoff_cache_is_separate_and_fresh_bypasses_it():
    hits = 0

    def degoog():
        nonlocal hits
        hits += 1
        return reply(result(PRIMARY))

    async def searxng():
        await asyncio.sleep(0.03)
        return reply(result(SECONDARY))

    async with search_state(degoog, searxng, research_search_grace=0) as state:
        async def search(**kw):
            return [row["url"] for row in await state.search("docs", 8, merge=True, **kw)]

        assert await search(research_sources=1) == [PRIMARY]
        assert await search(research_sources=1) == [PRIMARY]
        assert hits == 1
        assert await search() == [PRIMARY, SECONDARY]
        assert await search(research_sources=2) == [PRIMARY, SECONDARY]
        assert await search(research_sources=1, fresh=True) == [PRIMARY]
        assert hits == 4


async def test_research_deadline_keeps_any_results_and_degrades_when_all_empty():
    finish_cleanup = asyncio.Event()
    cleaned = asyncio.Event()

    async def searxng():
        try:
            await asyncio.Future()
        finally:
            await finish_cleanup.wait()
            cleaned.set()

    async with search_state(lambda: reply(result(PRIMARY)), searxng, search_deadline=0.04) as state:
        try:
            rows = await asyncio.wait_for(state.search("docs", 8, research_sources=2), timeout=1)
            assert [row["url"] for row in rows] == [PRIMARY]
            assert not cleaned.is_set()
        finally:
            finish_cleanup.set()
        await asyncio.wait_for(cleaned.wait(), timeout=1)
    async with search_state(reply, searxng, search_deadline=0.04) as state:
        with pytest.raises(SearchDegraded) as exc:
            await asyncio.wait_for(state.search("docs", 8, research_sources=1), timeout=1)
        assert exc.value.outcomes == [("degoog", "empty"), ("searxng", "failed (TimeoutError)")]


async def test_research_caller_cancellation_unwinds_backends():
    running = asyncio.Event()
    cleaned = asyncio.Event()
    started = 0
    stopped = 0

    async def wait():
        nonlocal started, stopped
        started += 1
        if started == 2:
            running.set()
        try:
            await asyncio.Future()
        finally:
            stopped += 1
            if stopped == 2:
                cleaned.set()

    async with search_state(wait, wait) as state:
        task = asyncio.create_task(state.search("docs", 8, research_sources=1))
        try:
            await asyncio.wait_for(running.wait(), timeout=1)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        await asyncio.wait_for(cleaned.wait(), timeout=1)


async def test_research_reserves_time_for_reading_when_only_one_url_qualifies():
    async def stuck():
        await asyncio.Future()

    async with search_state(lambda: reply(result(PRIMARY)), stuck, research_deadline=.3) as state:
        rows = await asyncio.wait_for(state.search("docs", 6, research_sources=3), timeout=2)
        assert [row["url"] for row in rows] == [PRIMARY]
        assert state.metrics.get("bilatu_search_backend_answers_total", backend="searxng", result="cutoff") == 1
