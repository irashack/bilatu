import asyncio
import json

import httpx
import pytest

from bilatu import server
from bilatu.engines import LaneSearch, SearchDegraded
from bilatu.search import url_key
from test_bilatu import cfg, make_client, transport
from test_lane_search import slow_state


def reply(*rows):
    return httpx.Response(200, json={"results": rows})


def result(url, title="Title", **fields):
    return dict(url=url, title=title, snippet="content", **fields)


def test_url_identity_preserves_resource_differences():
    orig = "https://example.org/data?version=1&tag=a&tag=b#part"
    assert url_key(orig) == url_key("https://Example.org:443/data?utm_source=x&version=1&tag=a&fbclid=x&tag=b#part")
    for other in (orig.replace("version=1", "version=2"), orig.replace("tag=a&tag=b", "tag=b&tag=a"),
                  orig.replace("#part", "#other"), orig.replace("/data", "/data/"),
                  orig.replace("https://", "http://"), orig.replace("example.org", "www.example.org")):
        assert url_key(orig) != url_key(other)


async def test_merge_attribution_ranking_cache_and_fresh():
    calls = []
    origin = "https://example.org/data?version=1"
    routes = {
        ("degoog", "/api/search"): lambda r: reply(result("https://other.example.org/"),
                                                 result(origin + "&utm_source=a", sources=["bing"])),
        ("searx", "/search"): lambda r: reply(result(origin + "&gclid=b", engines=["bing", "brave"]),
                                             result(origin.replace("=1", "=2"), engines=["brave"])),
    }
    state = server.State(cfg(searxng="http://searx"))
    async with httpx.AsyncClient(transport=transport(routes, calls)) as client:
        await state.client.aclose()
        state.client = client
        assert (await state.search("data", 1))[0]["url"] == "https://other.example.org/"
        assert [c[0] for c in calls] == ["degoog"]
        merged = await state.search("data", 1, merge=True)
        assert merged[0]["url"] == origin
        assert merged[0]["engines"] == ["bing", "brave"]
        await state.search("data", 1, merge=True)
        assert len(calls) == 3
        await state.search("data", 1, merge=True, fresh=True)
        assert len(calls) == 5


async def test_merge_keeps_healthy_results_when_another_backend_times_out():
    cancelled = asyncio.Event()

    async def stuck(req):
        try:
            await asyncio.sleep(10)
        finally:
            cancelled.set()

    state = slow_state({("degoog", "/api/search"): stuck,
                        ("searx", "/search"): lambda r: reply(result("https://example.org/"))},
                       searxng="http://searx", search_strategy="merge", search_deadline=0.05)
    async with state.client:
        rows = await asyncio.wait_for(state.search("data", 8), 1)
    assert cancelled.is_set()
    assert rows[0]["url"] == "https://example.org/"
    assert state.metrics.get("bilatu_search_backend_answers_total", backend="degoog", result="failed") == 1


async def test_merge_all_empty_still_degraded():
    state = slow_state({("degoog", "/api/search"): lambda r: reply(), ("searx", "/search"): lambda r: reply()},
                       searxng="http://searx", search_strategy="merge")
    async with state.client:
        with pytest.raises(SearchDegraded) as exc:
            await state.search("data", 8)
    assert exc.value.outcomes == [("degoog", "empty"), ("searxng", "empty")]


async def test_lane_budget_preserves_a_completed_engine(monkeypatch):
    async def engine(self, name, query, fresh, budget, dates=None):
        if name == "duckduckgo":
            await asyncio.sleep(10)
        assert fresh
        return [result("https://example.org/", engines=[name])]

    monkeypatch.setattr(LaneSearch, "_engine", engine)
    lane = LaneSearch(None, ("duckduckgo", "yahoo"), timeout=1)
    rows = await asyncio.wait_for(lane.search("data", fresh=True, budget=0.02), 0.5)
    assert rows[0]["engines"] == ["yahoo"]


async def test_publication_dates_filter_backend_gaps_and_conflicts():
    same = "https://example.org/conflict"
    routes = {
        ("degoog", "/api/search"): lambda r: reply(result(same, publishedAt="2026-01-01"),
                                                 result("https://example.org/unknown", retrieved_at="2026-01-01"),
                                                 result("https://example.org/recent",
                                                        publishedAt="2026-01-02T00:15:00+01:00")),
        ("searx", "/search"): lambda r: reply(result(same, publishedDate="2025-12-25"),
                                             result("https://example.org/recent")),
    }
    state = slow_state(routes, searxng="http://searx", search_strategy="merge")
    async with state.client:
        rows = await state.search("data", 8, date_from="2026-01-01", date_to="2026-01-01")
        assert [row["url"] for row in rows] == ["https://example.org/recent"]
        assert rows[0]["published_at"] == "2026-01-01"
        rows = await state.search("data", 8, date_from="2026-01-01", include_undated=True)
        assert len(rows) == 3
        assert rows[0]["url"] == same and rows[0]["published_at"] is None
        assert "published_at" not in next(r for r in rows if r["url"].endswith("/unknown"))
        assert await state.search("data", 8, date_from="2026-01-02") == []


async def test_fallback_checks_later_backend_for_matching_date():
    routes = {
        ("degoog", "/api/search"): lambda r: reply(result("https://example.org/undated")),
        ("searx", "/search"): lambda r: reply(result("https://example.org/recent", publishedDate="2026-01-01")),
    }
    state = slow_state(routes, searxng="http://searx")
    async with state.client:
        rows = await state.search("data", 8, date_from="2026-01-01")
    assert [row["url"] for row in rows] == ["https://example.org/recent"]


async def test_source_preferences_survive_reranking():
    class Model:
        async def score(self, query, passages):
            return [0.1 if "Python docs" in passage else 0.9 for passage in passages]

    third_party = result("https://docs.python.org.copy.example/asyncio", "Python docs copy")
    original = result("https://docs.python.org/3/library/asyncio.html", "Python docs")
    preferred = result("https://project.example/asyncio", "Project")
    routes = {("degoog", "/api/search"): lambda r: reply(third_party, original),
              ("searx", "/search"): lambda r: reply(preferred)}
    state = slow_state(routes, searxng="http://searx", search_strategy="merge")
    async with state.client:
        rows = await state.search("asyncio", 3, prefer_official=True)
        assert rows[0]["url"] == original["url"]
        state.reranker = Model()
        rows = await state.search("asyncio", 1, prefer_official=True, prefer_domains=["PROJECT.EXAMPLE."])
        assert rows[0]["url"] == preferred["url"] and rows[0]["score"] == 0.9
        rows = await state.search("asyncio", 2, prefer_official=True, fresh=True)
        assert rows[0]["url"] == original["url"] and rows[0]["score"] == 0.1


def test_rest_date_bounds_and_preferences(tmp_path, monkeypatch):
    recent = result("https://docs.python.org/recent", published_at="2026-01-01")
    routes = {("degoog", "/api/search"): lambda r: reply(result("https://example.org/old"), recent)}
    with make_client(tmp_path, monkeypatch, routes, tokens=False) as client:
        params = {"q": "docs", "date_from": "2026-01-01", "include_undated": "1",
                  "prefer_official": "1", "prefer_domains": ["example.org", "other.example.org"]}
        response = client.get("/v1/search", params=params)
        assert response.status_code == 200
        assert [r["url"] for r in response.json()["results"]] == ["https://example.org/old", recent["url"]]
        for invalid in ({"date_from": "2026-02-29"}, {"date_to": "2025-01-01"},
                        {"prefer_domains": "https://example.org"}):
            assert client.get("/v1/search", params={**params, **invalid}).status_code == 400


async def test_mcp_date_bounds():
    mcp, state = server.build(cfg())
    routes = {("degoog", "/api/search"): lambda r: reply(result("https://example.org/undated"),
                                                       result("https://example.org/new", published_date="2026-01-01"))}
    await state.client.aclose()
    async with httpx.AsyncClient(transport=transport(routes, [])) as client:
        state.client = client
        response = await mcp.call_tool("search", {"query": "docs", "date_from": "2026-01-01"})
        assert json.loads(response.content[0].text)["url"] == "https://example.org/new"
        with pytest.raises(Exception, match="YYYY-MM-DD"):
            await mcp.call_tool("search", {"query": "docs", "date_from": "yesterday"})
