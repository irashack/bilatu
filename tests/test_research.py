import asyncio
import json
from unittest.mock import AsyncMock

from bilatu.backends import Page
from bilatu.server import build
from test_bilatu import cfg


async def test_research_mcp_budget_order_and_dedup():
    mcp, state = build(cfg())
    urls = ["https://a.example/guide", "https://b.example/guide"]
    state.search = AsyncMock(return_value=[{"url": url} for url in [*urls, *urls]])
    async def read(url, **kw):
        return Page(url, markdown="# Locks\n\nWAL uses a single writer.\n\n" + "Other text. " * 500,
                    partial=url == urls[1])
    state.fetcher.fetch = AsyncMock(side_effect=read)
    result = await mcp.call_tool("research", {"query": "WAL writer", "sources": 3, "max_chars": 1200,
                                             "prefer_official": True})
    data = json.loads(result.content[0].text)
    assert len(json.dumps(data, ensure_ascii=False)) <= 1200
    assert [s["url"] for s in data["sources"]] == urls
    assert all("single writer" in s["markdown"] and "Locks" in s["headings"] for s in data["sources"])
    assert data["partial"] and state.fetcher.fetch.await_count == 2
    assert state.search.await_args.kwargs["prefer_official"]
    await state.client.aclose()


async def test_research_distinguishes_failures_and_no_match():
    mcp, state = build(cfg(fetch_deadline=0.2))
    state.search = AsyncMock(return_value=[{"url": f"https://s{i}.example/"} for i in range(4)])
    async def read(url, **kw):
        if "s0." in url:
            await asyncio.sleep(5)
        if "s1." in url:
            return Page(url, reason="gone", error="gone")
        return Page(url, markdown="unrelated" if "s2." in url else "Evidence for WAL")
    state.fetcher.fetch = read
    result = await mcp.call_tool("research", {"query": "WAL", "sources": 4})
    data = json.loads(result.content[0].text)
    assert data["partial"] and len(data["sources"]) == 1
    assert [u["reason"] for u in data["unavailable"]] == ["timeout", "gone", "no_match"]
    await state.client.aclose()


async def test_small_budget_preserves_first_source_and_stops_slow_search():
    mcp, state = build(cfg(research_deadline=.1))
    urls = [f"https://s{i}.example/" for i in range(8)]
    state.search = AsyncMock(return_value=[{"url": url} for url in urls])
    state.fetcher.fetch = AsyncMock(return_value=Page(urls[0], markdown="WAL handles one writer."))
    result = await mcp.call_tool("research", {"query": "WAL", "sources": 8, "max_chars": 512})
    assert len(result.content[0].text) <= 512
    assert json.loads(result.content[0].text)["sources"][0]["url"] == urls[0]

    async def slow_search(*args, **kwargs):
        await asyncio.sleep(2)
    state.search = slow_search
    result = await mcp.call_tool("research", {"query": "WAL"})
    assert json.loads(result.content[0].text)["reason"] == "search_timeout"
    await state.client.aclose()
