"""The lane search (engines' own results pages through the lanes) and search degraded: an
all-empty answer is an error, not a success with no results."""
import asyncio
import json
import os
import time
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

from bilatu import config, server
from bilatu.engines import SearchDegraded, merge, parse_duckduckgo, parse_yahoo
from test_bilatu import cfg, make_client, transport

FIX = Path(__file__).parent / "fixtures" / "engines"
DDG, YAHOO = (FIX / "duckduckgo.html").read_text(), (FIX / "yahoo.html").read_text()
YAHOO_FAVICON = (FIX / "yahoo-favicon.html").read_text()


def test_parse_duckduckgo():
    rows = parse_duckduckgo(DDG)
    assert rows == [
        {"title": "The Linux Kernel Archives", "url": "https://www.kernel.org/",
         "snippet": "This site is operated by the Linux Kernel Organization, Inc.", "engines": ["duckduckgo"]},
        {"title": "Linux kernel - Wikipedia", "url": "https://en.wikipedia.org/wiki/Linux_kernel",
         "snippet": "The Linux kernel is a free and open source Unix-like kernel & more.", "engines": ["duckduckgo"]}]


def test_parse_yahoo():
    rows = parse_yahoo(YAHOO)
    assert rows == [
        {"title": "The Linux Kernel Archives", "url": "https://www.kernel.org/",
         "snippet": "This site is operated by the Linux Kernel Organization, Inc.", "engines": ["yahoo"]},
        {"title": "Linux kernel - Wikipedia", "url": "https://en.wikipedia.org/wiki/Linux_kernel",
         "snippet": "The Linux kernel is a free and open-source Unix-like kernel.", "engines": ["yahoo"]}]


def test_parse_yahoo_favicon_variant():
    """Newer markup puts a div with class algo-favicon inside each result's title link: a result
    is the class algo itself, so the favicon neither starts a row nor cuts one short (#18), and a
    rich result's sitelinks are not rows of their own."""
    rows = parse_yahoo(YAHOO_FAVICON)
    assert rows == [
        {"title": "The Linux Kernel Archives", "url": "https://www.kernel.org/",
         "snippet": "6 days ago · This site is operated by the Linux Kernel Organization, a 501 (c)3 nonprofit "
                    "corporation, with support from the following sponsors.", "engines": ["yahoo"]},
        {"title": "Linux kernel - Wikipedia", "url": "https://en.wikipedia.org/wiki/Linux_kernel",
         "snippet": "The Linux kernel is a free and open-source Unix-like kernel.", "engines": ["yahoo"]},
        {"title": "torvalds/linux: Linux kernel source tree - GitHub", "url": "https://github.com/torvalds/linux",
         "snippet": "Linux kernel source tree.", "engines": ["yahoo"]}]


def test_no_results_pages_parse_to_nothing():
    assert parse_duckduckgo('<div class="no-results">No results.</div>') == []
    assert parse_yahoo("<p>We did not find results for: linux kernel</p>") == []


def test_merge_interleaves_and_joins_engines():
    out = merge([parse_duckduckgo(DDG), parse_yahoo(YAHOO)[1:]])
    assert [r["url"] for r in out] == ["https://www.kernel.org/", "https://en.wikipedia.org/wiki/Linux_kernel"]
    assert out[0]["engines"] == ["duckduckgo"] and out[1]["engines"] == ["yahoo", "duckduckgo"]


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


ENGINE_PAGES = {"html.duckduckgo.com": DDG, "search.yahoo.com": YAHOO}


def state_with(routes, **kw):
    _, state = server.build(cfg(**kw))
    state.client = httpx.AsyncClient(transport=transport(routes, []))
    state.fetcher.client = state.client
    return state


def test_lanes_are_the_fallback_when_degoog_is_empty():
    routes = {("degoog", "/api/search"): lambda r: httpx.Response(200, json={"results": []}),
              ("pia-crw", "/v1/scrape"): crw_engines(ENGINE_PAGES)}
    state = state_with(routes, lane_search=("duckduckgo", "yahoo"))
    rows = asyncio.run(state.search("linux kernel", 8))
    assert rows[0]["url"] == "https://www.kernel.org/" and rows[0]["engines"] == ["duckduckgo", "yahoo"]
    m = state.metrics
    assert m.get("bilatu_searches_total", outcome="fallback") == 1
    assert m.get("bilatu_search_backend_answers_total", backend="degoog", result="empty") == 1
    assert m.get("bilatu_search_backend_answers_total", backend="lanes", result="results") == 1
    assert state.last_search["outcome"] == "fallback"


def test_one_engine_blocked_the_other_answers():
    routes = {("degoog", "/api/search"): lambda r: httpx.Response(500),
              ("pia-crw", "/v1/scrape"): crw_engines({"search.yahoo.com": YAHOO}),
              ("nord-crw", "/v1/scrape"): crw_engines({"search.yahoo.com": YAHOO})}
    state = state_with(routes, lane_search=("duckduckgo", "yahoo"))
    rows = asyncio.run(state.search("linux kernel", 8))
    assert [r["engines"] for r in rows] == [["yahoo"], ["yahoo"]]


def test_one_engine_crashing_keeps_the_others_results():
    def crw(req):
        if "duckduckgo" in json.loads(req.content)["url"]:
            raise httpx.ReadError("reset")
        return crw_engines(ENGINE_PAGES)(req)
    state = state_with({("pia-crw", "/v1/scrape"): crw, ("nord-crw", "/v1/scrape"): crw},
                       degoog=None, lane_search=("duckduckgo", "yahoo"))
    assert [r["engines"] for r in asyncio.run(state.search("linux kernel", 8))] == [["yahoo"], ["yahoo"]]


def test_lanes_alone_and_news_is_not_theirs():
    routes = {("pia-crw", "/v1/scrape"): crw_engines(ENGINE_PAGES)}
    state = state_with(routes, degoog=None, lane_search=("yahoo",))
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
    assert config.load(path).lane_search == ("duckduckgo", "yahoo")
    path.write_text('lane_search = ["yahoo"]\n' + base)
    assert config.load(path).lane_search == ("yahoo",)
    path.write_text('lane_search = []\n' + base)
    assert config.load(path).lane_search == ()
    path.write_text('lane_search = ["altavista"]\n' + base)
    with pytest.raises(ValueError, match="altavista"):
        config.load(path)


@pytest.mark.skipif(not os.environ.get("BILATU_LIVE_ENGINES"), reason="live engines: CI's engines-live job")
@pytest.mark.parametrize("name", ["duckduckgo", "yahoo"])
def test_live_engine_markup(name):
    """The real results pages still parse (fetched directly, as a lane's crw would)."""
    from bilatu.engines import ENGINES
    template, parse = ENGINES[name]
    r = httpx.get(template.format(q="linux+kernel"), timeout=30, follow_redirects=True, headers={
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0",
        "Accept": "text/html,application/xhtml+xml", "Accept-Language": "en-US,en;q=0.8"})
    rows = parse(r.text)
    print(name, r.status_code, len(r.text), rows[:3])
    from bilatu.backends import looks_blocked
    if r.status_code != 200 or looks_blocked(r.status_code, r.text):
        pytest.skip(f"{name} refused this address ({r.status_code}): a datacenter block, not markup")
    # On a failure, the markup around the first result, to fix the parser from.
    first = max(r.text.find("kernel.org"), 0)
    assert r.status_code == 200 and len(rows) >= 3, r.text[max(0, first - 2500):first + 1500]
    assert any("kernel.org" in row["url"] for row in rows)


def test_fresh_search_reads_the_engines_again():
    """`fresh` reaches the lane search: a changed results page shows up at once, not after the
    page cache's 15 minutes."""
    pages = dict(ENGINE_PAGES)
    state = state_with({("pia-crw", "/v1/scrape"): crw_engines(pages)}, degoog=None, lane_search=("yahoo",))
    assert asyncio.run(state.search("linux kernel", 8))[1]["url"] == "https://en.wikipedia.org/wiki/Linux_kernel"
    pages["search.yahoo.com"] = YAHOO.replace("https://en.wikipedia.org/wiki/Linux_kernel", "https://kernel.example/")
    assert asyncio.run(state.search("linux kernel", 8))[1]["url"] == "https://en.wikipedia.org/wiki/Linux_kernel"
    assert asyncio.run(state.search("linux kernel", 8, fresh=True))[1]["url"] == "https://kernel.example/"


def test_cached_search_rows_cannot_be_changed_by_a_caller():
    state = state_with({("pia-crw", "/v1/scrape"): crw_engines(ENGINE_PAGES)}, degoog=None, lane_search=("yahoo",))
    asyncio.run(state.search("linux kernel", 8))
    rows = asyncio.run(state.search("linux kernel", 8))                 # from the cache
    rows.reverse()
    rows[0]["title"] = "edited"
    again = asyncio.run(state.search("linux kernel", 8))
    assert again[0]["url"] == "https://www.kernel.org/" and "edited" not in [r["title"] for r in again]


class SlowTransport(httpx.AsyncBaseTransport):
    """Routes by (host, path); a route may be a coroutine function (to sleep)."""

    def __init__(self, routes):
        self.routes = routes

    async def handle_async_request(self, request):
        fn = self.routes.get((request.url.host, request.url.path))
        if fn is None:
            return httpx.Response(404, json={"error": "no route"})
        out = fn(request)
        return await out if asyncio.iscoroutine(out) else out


def slow_state(routes, **kw):
    _, state = server.build(cfg(**kw))
    state.client = httpx.AsyncClient(transport=SlowTransport(routes))
    state.fetcher.client = state.client
    return state


def test_malformed_rows_are_skipped_not_fatal():
    def degoog(req):
        return httpx.Response(200, json={"results": [{"url": 5}, "not a row", {"url": "javascript:x"},
                                                     {"title": {"x": 1}, "url": "https://ok.example/",
                                                      "sources": "Bing", "snippet": None}]})
    state = state_with({("degoog", "/api/search"): degoog})
    assert asyncio.run(state.search("q", 8)) == [{"title": "", "url": "https://ok.example/", "snippet": "",
                                                  "engines": ["Bing"]}]


def test_a_malformed_answer_falls_back_to_searxng():
    routes = {("degoog", "/api/search"): lambda r: httpx.Response(200, json=["not", "an", "object"]),
              ("searxng", "/search"): lambda r: httpx.Response(200, json={"results": [
                  {"title": "Kernel", "url": "https://www.kernel.org/", "content": "k", "engine": "brave"}]})}
    state = state_with(routes, searxng="http://searxng")
    rows = asyncio.run(state.search("linux kernel", 8))
    assert rows[0]["url"] == "https://www.kernel.org/" and rows[0]["engines"] == ["brave"]
    assert state.metrics.get("bilatu_search_backend_answers_total", backend="degoog", result="failed") == 1


def test_a_slow_first_backend_leaves_time_for_the_fallback():
    async def degoog(req):
        await asyncio.sleep(5)
        return httpx.Response(200, json={"results": []})
    routes = {("degoog", "/api/search"): degoog,
              ("searxng", "/search"): lambda r: httpx.Response(200, json={"results": [
                  {"title": "Kernel", "url": "https://www.kernel.org/", "content": "k"}]})}
    state = slow_state(routes, searxng="http://searxng", search_deadline=2.0)
    started = time.monotonic()
    rows = asyncio.run(state.search("linux kernel", 8))
    assert rows[0]["url"] == "https://www.kernel.org/" and time.monotonic() - started < 2.5


def test_a_slow_first_lane_leaves_time_for_the_next():
    """One engine page within lane_search_timeout: the first lane's crw step gets part of it, not
    all of it, so a healthy second lane is still tried."""
    async def stuck(req):
        await asyncio.sleep(10)
        return httpx.Response(504)
    routes = {("pia-crw", "/v1/scrape"): stuck, ("nord-crw", "/v1/scrape"): crw_engines(ENGINE_PAGES)}
    state = slow_state(routes, degoog=None, lane_search=("duckduckgo",), lane_search_timeout=3.0)
    rows = asyncio.run(state.search("linux kernel", 8))
    assert rows[0]["url"] == "https://www.kernel.org/"
