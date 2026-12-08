"""The lane search (engines' own results pages through the lanes) and search degraded: an
all-empty answer is an error, not a success with no results."""
import asyncio
import json
import os
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

from bilatu import config, server
from bilatu.engines import SearchDegraded, merge, parse_duckduckgo, parse_mojeek
from test_bilatu import cfg, make_client, transport

FIX = Path(__file__).parent / "fixtures" / "engines"
DDG, MOJEEK = (FIX / "duckduckgo.html").read_text(), (FIX / "mojeek.html").read_text()


def test_parse_duckduckgo():
    rows = parse_duckduckgo(DDG)
    assert rows == [
        {"title": "The Linux Kernel Archives", "url": "https://www.kernel.org/",
         "snippet": "This site is operated by the Linux Kernel Organization, Inc.", "engines": ["duckduckgo"]},
        {"title": "Linux kernel - Wikipedia", "url": "https://en.wikipedia.org/wiki/Linux_kernel",
         "snippet": "The Linux kernel is a free and open source Unix-like kernel & more.", "engines": ["duckduckgo"]}]


def test_parse_mojeek():
    rows = parse_mojeek(MOJEEK)
    assert [r["url"] for r in rows] == ["https://www.kernel.org/", "https://docs.kernel.org/"]
    assert rows[0]["title"] == "The Linux Kernel Archives"
    assert rows[0]["snippet"] == "This site is operated by the Linux Kernel Organization"


def test_no_results_pages_parse_to_nothing():
    assert parse_duckduckgo('<div class="no-results">No results.</div>') == []
    assert parse_mojeek("<p>No pages found matching:</p>") == []


def test_merge_interleaves_and_joins_engines():
    out = merge([parse_duckduckgo(DDG), parse_mojeek(MOJEEK)])
    assert [r["url"] for r in out] == ["https://www.kernel.org/", "https://en.wikipedia.org/wiki/Linux_kernel",
                                       "https://docs.kernel.org/"]
    assert out[0]["engines"] == ["duckduckgo", "mojeek"]


def crw_engines(pages):
    """crw answering rawHtml for each engine's results page, by host."""
    def fn(req):
        body = json.loads(req.content)
        host = httpx.URL(body["url"]).host
        if host not in pages:
            return httpx.Response(502, json={"success": False, "error": "unreachable"})
        return httpx.Response(200, json={"success": True, "data": {
            "rawHtml": pages[host], "metadata": {"statusCode": 200, "renderedWith": "http"}}})
    return fn


ENGINE_PAGES = {"html.duckduckgo.com": DDG, "www.mojeek.com": MOJEEK}


def state_with(routes, **kw):
    _, state = server.build(cfg(**kw))
    state.client = httpx.AsyncClient(transport=transport(routes, []))
    state.fetcher.client = state.client
    return state


def test_lanes_are_the_fallback_when_degoog_is_empty():
    routes = {("degoog", "/api/search"): lambda r: httpx.Response(200, json={"results": []}),
              ("pia-crw", "/v1/scrape"): crw_engines(ENGINE_PAGES)}
    state = state_with(routes, lane_search=("duckduckgo", "mojeek"))
    rows = asyncio.run(state.search("linux kernel", 8))
    assert rows[0]["url"] == "https://www.kernel.org/" and rows[0]["engines"] == ["duckduckgo", "mojeek"]
    m = state.metrics
    assert m.get("bilatu_searches_total", outcome="fallback") == 1
    assert m.get("bilatu_search_backend_answers_total", backend="degoog", result="empty") == 1
    assert m.get("bilatu_search_backend_answers_total", backend="lanes", result="results") == 1
    assert state.last_search["outcome"] == "fallback"


def test_one_engine_blocked_the_other_answers():
    routes = {("degoog", "/api/search"): lambda r: httpx.Response(500),
              ("pia-crw", "/v1/scrape"): crw_engines({"www.mojeek.com": MOJEEK}),
              ("nord-crw", "/v1/scrape"): crw_engines({"www.mojeek.com": MOJEEK})}
    state = state_with(routes, lane_search=("duckduckgo", "mojeek"))
    rows = asyncio.run(state.search("linux kernel", 8))
    assert [r["engines"] for r in rows] == [["mojeek"], ["mojeek"]]


def test_lanes_alone_and_news_is_not_theirs():
    routes = {("pia-crw", "/v1/scrape"): crw_engines(ENGINE_PAGES)}
    state = state_with(routes, degoog=None, lane_search=("mojeek",))
    assert len(asyncio.run(state.search("linux kernel", 8))) == 2
    assert state.metrics.get("bilatu_searches_total", outcome="ok") == 1
    with pytest.raises(SearchDegraded) as exc:
        asyncio.run(state.search("linux kernel", 8, kind="news"))
    assert exc.value.outcomes == [("lanes", "empty")]


def test_everything_empty_is_degraded_everywhere(tmp_path, monkeypatch):
    routes = {("degoog", "/api/search"): lambda r: httpx.Response(200, json={"results": []})}
    auth = {"Authorization": "Bearer tok-123"}
    with make_client(tmp_path, monkeypatch, routes) as client:
        r = client.get("/v1/search", params={"q": "hedgehog"}, headers=auth)
        assert r.status_code == 503 and r.json()["degraded"] and r.json()["error"].startswith("search degraded")
        r = client.get("/search", params={"q": "hedgehog", "format": "json"}, headers=auth)
        assert r.status_code == 503 and r.json()["unresponsive_engines"] == [["degoog", "empty"]]
        r = client.post("/search", json={"query": "hedgehog"}, headers=auth)            # Tavily
        assert r.status_code == 503 and r.json()["detail"]["error"].startswith("search degraded")
        r = client.post("/v2/search", json={"query": "hedgehog"}, headers=auth)         # Firecrawl
        assert r.status_code == 503 and r.json()["success"] is False
        # Firecrawl: web found something, news did not: the results, with a warning.
        routes[("degoog", "/api/search")] = lambda r: httpx.Response(200, json={"results": [
            {"title": "H", "url": "https://h.example/", "snippet": ""}] if r.url.params["type"] == "web" else []})
        r = client.post("/v2/search", json={"query": "hog", "sources": ["web", "news"]}, headers=auth)
        assert r.status_code == 200 and r.json()["data"]["web"][0]["url"] == "https://h.example/"
        assert r.json()["data"]["news"] == [] and "news search degraded" in r.json()["warning"]
        # /metrics and /healthz need no token; neither holds a query.
        text = client.get("/metrics").text
        assert 'bilatu_searches_total{outcome="degraded"} 5' in text
        assert 'bilatu_search_backend_answers_total{backend="degoog",result="empty"} 5' in text
        assert "bilatu_search_last_degraded_timestamp_seconds " in text and "hedgehog" not in text
        assert client.get("/healthz").json()["search"]["outcome"] == "degraded"


async def test_mcp_search_tool_reports_degraded():
    mcp, state = server.build(cfg())
    state.client = httpx.AsyncClient(transport=transport(
        {("degoog", "/api/search"): lambda r: httpx.Response(200, json={"results": []})}, []))
    with pytest.raises(Exception, match="search degraded"):
        await mcp.call_tool("search", {"query": "hedgehog"})


def test_config_lane_search(tmp_path):
    base = '[[lanes]]\nname = "a"\ncrw = "http://crw"\n'
    path = tmp_path / "b.toml"
    path.write_text(base)
    assert config.load(path).lane_search == ("duckduckgo", "mojeek")
    path.write_text('lane_search = ["mojeek"]\n' + base)
    assert config.load(path).lane_search == ("mojeek",)
    path.write_text('lane_search = []\n' + base)
    assert config.load(path).lane_search == ()
    path.write_text('lane_search = ["altavista"]\n' + base)
    with pytest.raises(ValueError, match="altavista"):
        config.load(path)


@pytest.mark.skipif(not os.environ.get("BILATU_LIVE_ENGINES"), reason="live engines: CI's engines-live job")
@pytest.mark.parametrize("name", ["duckduckgo", "mojeek"])
def test_live_engine_markup(name):
    """The real results pages still parse (fetched directly, as a lane's crw would)."""
    from bilatu.engines import ENGINES
    template, parse = ENGINES[name]
    r = httpx.get(template.format(q="linux+kernel"), timeout=30, follow_redirects=True, headers={
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0",
        "Accept": "text/html,application/xhtml+xml", "Accept-Language": "en-US,en;q=0.8"})
    rows = parse(r.text)
    print(name, r.status_code, len(r.text), rows[:3])
    assert r.status_code == 200 and len(rows) >= 3, r.text[:1500]
    assert any("kernel.org" in row["url"] for row in rows)
