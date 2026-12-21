"""The page cache: one fetch per page for concurrent callers, and a byte budget."""
import asyncio
import time

import httpx
import pytest

from bilatu.backends import Page
from bilatu.fetcher import Fetcher, page_bytes
from bilatu.guard import TTLCache

from test_bilatu import cfg, crw_ok, transport


async def test_concurrent_fetches_of_one_page_share_one_backend_call():
    calls = []

    async def slow_crw(req):
        await asyncio.sleep(0.3)
        return httpx.Response(200, json={"success": True, "data": {
            "markdown": "# Shared\n" + "text " * 100, "metadata": {"statusCode": 200, "renderedWith": "http"}}})

    class Async(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            calls.append(request.url.host)
            return await slow_crw(request)

    async with httpx.AsyncClient(transport=Async()) as c:
        fetcher = Fetcher(cfg(per_domain_interval=2.0), c)
        started = time.monotonic()
        pages = await asyncio.gather(*(fetcher.fetch("https://example.org/a") for _ in range(3)))
        took = time.monotonic() - started
    assert all(p.ok for p in pages) and calls == ["pia-crw"]
    assert took < 1.5          # no caller waited out the site's 2 s interval for a page in flight
    pages[1].tried.append("edited")
    assert "edited" not in pages[0].tried and "edited" not in pages[2].tried


async def test_a_fresh_fetch_does_not_share():
    calls = []

    class Async(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            calls.append(1)
            await asyncio.sleep(0.05)
            return httpx.Response(200, json={"success": True, "data": {
                "markdown": "# Page\n" + "text " * 100, "metadata": {"statusCode": 200}}})

    async with httpx.AsyncClient(transport=Async()) as c:
        fetcher = Fetcher(cfg(), c)
        await asyncio.gather(fetcher.fetch("https://example.org/a"), fetcher.fetch("https://example.org/a", fresh=True))
    assert len(calls) == 2


async def test_a_cancelled_leader_does_not_fail_its_followers():
    calls = []

    class Async(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            calls.append(1)
            await asyncio.sleep(0.2)
            return httpx.Response(200, json={"success": True, "data": {
                "markdown": "# Page\n" + "text " * 100, "metadata": {"statusCode": 200}}})

    async with httpx.AsyncClient(transport=Async()) as c:
        fetcher = Fetcher(cfg(), c)
        leader = asyncio.ensure_future(fetcher.fetch("https://example.org/a"))
        await asyncio.sleep(0.05)
        follower = asyncio.ensure_future(fetcher.fetch("https://example.org/a"))
        await asyncio.sleep(0.05)
        leader.cancel()
        page = await follower
    assert page.ok and len(calls) == 2


def test_cache_byte_budget():
    size = lambda v: len(v)
    cache = TTLCache(100, max_bytes=10, max_item_bytes=6, size=size)
    cache.put(("a",), "aaaa", 60)
    cache.put(("b",), "bbbb", 60)
    assert cache.bytes == 8 and len(cache) == 2
    cache.put(("c",), "cccc", 60)                      # over 10 bytes: the oldest goes
    assert cache.get(("a",)) is None and cache.get(("b",)) == "bbbb" and cache.bytes == 8
    cache.put(("big",), "x" * 7, 60)                   # bigger than one item may be: not kept
    assert cache.get(("big",)) is None and cache.bytes == 8
    cache.put(("b",), "bb", 60)                        # replacing an entry counts its new size
    assert cache.bytes == 6
    cache.put(("b",), "y" * 7, 60)                     # an oversized update drops the old copy
    assert cache.get(("b",)) is None and cache.bytes == 4


async def test_large_pages_are_not_cached():
    calls = []

    def crw(req):
        calls.append(1)
        return httpx.Response(200, json={"success": True, "data": {
            "markdown": "# Big\n" + "word " * 2000, "metadata": {"statusCode": 200}}})
    async with httpx.AsyncClient(transport=transport({("pia-crw", "/v1/scrape"): crw}, [])) as c:
        fetcher = Fetcher(cfg(cache_max_page_bytes=5000), c)
        page = await fetcher.fetch("https://example.org/big")
        assert page.ok and page_bytes(page) > 5000
        await fetcher.fetch("https://example.org/big")
    assert len(calls) == 2 and len(fetcher.cache) == 0


def test_page_bytes():
    assert page_bytes(Page("u", markdown="abc", raw="de")) == 5


async def test_shared_fetch_honors_each_callers_deadline_and_cancellation():
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def scrape(request):
        calls.append(request.url.path)
        started.set()
        await release.wait()
        return crw_ok()(request)

    url = "https://example.org/shared"
    async with httpx.AsyncClient(transport=httpx.MockTransport(scrape)) as client:
        fetcher = Fetcher(cfg(), client)
        leader = asyncio.create_task(fetcher.fetch(url))
        await started.wait()
        cancelled = asyncio.create_task(fetcher.fetch(url))
        timeout = asyncio.create_task(fetcher.fetch(url, deadline=0.05))
        try:
            while fetcher.metrics.get("bilatu_fetch_shared_total") < 2:
                await asyncio.sleep(0)
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
            page = await asyncio.wait_for(timeout, 0.2)
            assert page.reason == "timeout"
            assert page.tried == ["waiting for the shared fetch: out of time"]
            assert not leader.done()
        finally:
            release.set()
            assert (await leader).ok
        assert (await fetcher.fetch(url)).ok
        assert fetcher.metrics.get("bilatu_fetch_cache_total", result="hit") == 1
        assert fetcher.metrics.get("bilatu_fetch_requests_total", outcome="failed", reason="timeout") == 1
    assert calls == ["/v1/scrape"]


async def test_site_map_shares_the_page_fetch_only_within_its_remaining_budget():
    from bilatu.server import State

    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def respond(request):
        calls.append(request.url.path)
        if request.url.path == "/v1/map":
            await asyncio.sleep(0.03)
            return httpx.Response(200, json={"success": True, "links": []})
        started.set()
        await release.wait()
        return crw_ok(md="# Page\n[other](/other)\n" + "text " * 100)(request)

    url = "https://example.org/map-root"
    state = State(cfg())
    await state.client.aclose()
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        state.client = state.fetcher.client = client
        leader = asyncio.create_task(state.fetcher.fetch(url))
        await started.wait()
        try:
            with pytest.raises(RuntimeError, match="map failed: ran out of time"):
                await asyncio.wait_for(state.site_map(url, 10, timeout=0.075), 0.25)
            assert not leader.done()
        finally:
            release.set()
            await leader
    assert calls == ["/v1/scrape", "/v1/map"]
