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
        return Page(url, markdown="# Locks\n\nWAL uses a single writer.\n\n" + f"Other text at {url}. " * 300,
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


async def test_slow_primary_is_replaced_without_waiting_for_browser_cleanup():
    mcp, state = build(cfg(research_hedge_delay=0.01))
    urls = [f"https://s{i}.example/" for i in range(6)]
    state.search = AsyncMock(return_value=[{"url": url} for url in urls])
    release, cleaning, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def read(url, **kw):
        calls.append(url)
        assert kw["fresh"]
        if url == urls[0]:
            try:
                await asyncio.Future()
            finally:
                cleaning.set()
                await release.wait()
                closed.set()
        return Page(url, markdown="WAL permits one writer.")

    state.fetcher.fetch = read
    try:
        result = await asyncio.wait_for(mcp.call_tool("research", {"query": "WAL", "fresh": True}), 2)
        await asyncio.wait_for(cleaning.wait(), 1)
        data = json.loads(result.content[0].text)
        assert calls == urls[:4] and not data["partial"]
        assert [s["url"] for s in data["sources"]] == urls[1:4]
        assert state.metrics.get("bilatu_research_reads_total", kind="hedge") == 1
        assert state.metrics.get("bilatu_research_requests_total", outcome="complete") == 1
        for phase in ("search", "read", "total"):
            assert state.metrics.get("bilatu_research_duration_seconds_count", phase=phase) == 1
    finally:
        release.set()
        await state.client.aclose()
    await asyncio.wait_for(closed.wait(), 1)


async def test_no_redundant_reads_for_fast_sources_and_replace_irrelevant_page():
    mcp, state = build(cfg(research_hedge_delay=60))
    urls = [f"https://s{i}.example/" for i in range(6)]
    state.search = AsyncMock(return_value=[{"url": url} for url in urls])
    calls = []

    async def read(url, **kw):
        calls.append(url)
        return Page(url, markdown="WAL permits one writer." if url != urls[1] else "Other topic.")

    state.fetcher.fetch = read
    result = await mcp.call_tool("research", {"query": "WAL"})
    data = json.loads(result.content[0].text)
    assert calls == urls[:4]
    assert not data["partial"] and data["unavailable"] == [{"url": urls[1], "reason": "no_match"}]
    assert state.metrics.get("bilatu_research_reads_total", kind="replacement") == 1
    assert state.metrics.get("bilatu_research_reads_total", kind="hedge") == 0
    await state.client.aclose()


async def test_research_caller_cancellation_stops_reads():
    mcp, state = build(cfg())
    state.search = AsyncMock(return_value=[{"url": "https://manual.example/"}])
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def read(url, **kw):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    state.fetcher.fetch = read
    task = asyncio.create_task(mcp.call_tool("research", {"query": "WAL"}))
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.wait_for(cancelled.wait(), 1)
    await state.client.aclose()


async def test_no_parallel_reads_at_one_site_and_three_slots_maximum():
    mcp, state = build(cfg(research_hedge_delay=.01))
    urls = [f"https://docs.example/{i}" for i in range(3)] + [f"https://s{i}.example/" for i in range(3)]
    state.search = AsyncMock(return_value=[{"url": url} for url in urls])
    active = set()

    async def read(url, **kw):
        site = url.split("/")[2]
        assert site not in active and len(active) < 3
        active.add(site)
        try:
            if site == "docs.example":
                await asyncio.Future()
            return Page(url, markdown="WAL permits one writer.")
        finally:
            active.remove(site)

    state.fetcher.fetch = read
    result = await asyncio.wait_for(mcp.call_tool("research", {"query": "WAL"}), 2)
    data = json.loads(result.content[0].text)
    assert [s["url"] for s in data["sources"]] == urls[3:]
    await state.client.aclose()


def test_research_delay_config(tmp_path):
    import pytest
    from bilatu.config import load

    path = tmp_path / "config.toml"
    for key in ("research_search_grace", "research_hedge_delay"):
        for value in ("true", "-1", "nan", "inf", '"1"'):
            path.write_text(f'{key}={value}\n[[lanes]]\nname="lane"\ncrw="http://crw"')
            with pytest.raises(ValueError, match=key):
                load(path)
        path.write_text(f'{key}=0\n[[lanes]]\nname="lane"\ncrw="http://crw"')
        assert getattr(load(path), key) == 0


async def test_known_urls_waiting_at_deadline_are_reported():
    from bilatu.research import collect

    _, state = build(cfg(research_deadline=.05))
    urls = ["https://docs.example/a", "https://docs.example/b"]
    started = []

    async def slow(url, **kwargs):
        started.append(url)
        await asyncio.Future()

    state.fetcher.fetch = slow
    async with state.client:
        data = await collect(state, "WAL", 2, 1200, urls=urls)
    assert started == urls[:1] and data["partial"]
    assert data["unavailable"] == [{"url": url, "reason": "timeout"} for url in urls]


async def test_clipped_code_match_is_a_budget_miss():
    from bilatu.research import collect

    _, state = build(cfg())
    url = "https://docs.example/config"
    text = "```ini\n" + "setting = default\n" * 50 + "journal_mode = WAL\n```"
    state.fetcher.fetch = AsyncMock(return_value=Page(url, markdown=text))
    async with state.client:
        short = await collect(state, "WAL", 1, 512, urls=[url])
        full = await collect(state, "WAL", 1, 2000, urls=[url])
        absent = await collect(state, "missing", 1, 512, urls=[url])
    assert short["unavailable"] == [{"url": url, "reason": "budget"}]
    assert "WAL" in full["sources"][0]["markdown"]
    assert absent["unavailable"] == [{"url": url, "reason": "no_match"}]
