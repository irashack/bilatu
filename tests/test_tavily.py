"""Tavily-compatible endpoints, checked with Tavily's own client."""
import json
import socket
import threading
import time

import httpx
import pytest
import uvicorn

from starlette.testclient import TestClient

from bilatu import server
from test_bilatu import cfg, crw_ok, transport

PAGE = ("# Hedgehogs\n\nNavigation and other chrome that has nothing to do with the question at all.\n\n"
        "Hedgehogs eat insects, worms and snails; a hedgehog's diet is mostly beetles and caterpillars.\n\n"
        "The hedgehog's spines are hollow hairs made stiff with keratin.\n\n![a hedgehog](/img/h.jpg)")


def degoog(req):
    q = req.url.params["q"]
    rows = [{"title": "Hedgehog - Wikipedia", "url": "https://en.wikipedia.org/wiki/Hedgehog", "snippet": "spiny", "sources": ["Bing"]},
            {"title": "Hedgehog diet", "url": "https://www.hedgehogs.example/diet", "snippet": "beetles", "sources": ["Brave"]},
            {"title": "Pinterest", "url": "https://pinterest.com/h", "snippet": "pins", "sources": ["Bing"]}]
    if "site:" in q:
        rows.append({"title": "Off-site", "url": "https://other.example/x", "snippet": "", "sources": []})
    return httpx.Response(200, json={"results": rows})


def crawl_start(req):
    return httpx.Response(200, json={"success": True, "id": "job1"})


def crawl_status(req):
    long = "words of a docs page " * 20
    return httpx.Response(200, json={"status": "completed", "data": [
        {"metadata": {"sourceURL": "https://docs.example/guide/start"}, "markdown": "# Start\n\n" + long},
        {"metadata": {"sourceURL": "https://docs.example/blog/news"}, "markdown": "# News\n\n" + long},
        {"metadata": {"sourceURL": "https://docs.example/guide/empty"}, "markdown": "Loading..."}]})


def crw_map(req):
    return httpx.Response(200, json={"success": True, "links": [
        "https://docs.example/guide/a", "https://docs.example/guide/b", "https://docs.example/blog/c",
        "https://elsewhere.example/x"]})


ROUTES = {("degoog", "/api/search"): degoog, ("pia-crw", "/v1/scrape"): crw_ok(md=PAGE),
          ("pia-crw", "/v1/crawl"): crawl_start, ("pia-crw", "/v1/crawl/job1"): crawl_status,
          ("pia-crw", "/v1/map"): crw_map}


@pytest.fixture
def app(tmp_path, monkeypatch):
    tok = tmp_path / "tokens"
    tok.write_text("librechat:tvly-bilatu-123\n")
    real = httpx.AsyncClient
    calls = []
    monkeypatch.setattr(server.httpx, "AsyncClient",
                        lambda **kw: real(transport=transport(ROUTES, calls), **{k: v for k, v in kw.items() if k != "transport"}))
    return server.asgi_app(cfg(tokens_file=str(tok)))


@pytest.fixture
def base_url(app):
    """Bilatu on a real port, for Tavily's client (which speaks requests, not ASGI)."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    thread.join(5)


def test_tavily_client_search(base_url):
    from tavily import TavilyClient
    client = TavilyClient(api_key="tvly-bilatu-123", api_base_url=base_url)
    r = client.search("hedgehog diet", max_results=2)
    assert r["query"] == "hedgehog diet" and r["answer"] is None and r["images"] == []
    assert [x["url"] for x in r["results"]] == ["https://en.wikipedia.org/wiki/Hedgehog", "https://www.hedgehogs.example/diet"]
    assert r["results"][0]["content"] == "spiny" and r["results"][0]["score"] > r["results"][1]["score"]
    assert isinstance(r["response_time"], float) and r["results"][0]["content_source"] == "snippet"

    r = client.search("hedgehog", search_depth="advanced", include_raw_content="markdown", max_results=1,
                      exclude_domains=["pinterest.com"], include_favicon=True)
    hit = r["results"][0]
    assert hit["raw_content"] == PAGE and "beetles" in hit["content"] and "Navigation" not in hit["content"]
    assert hit["content_source"] == "page"
    assert hit["favicon"] == "https://en.wikipedia.org/favicon.ico"

    r = client.search("hedgehog", include_domains=["hedgehogs.example"])
    assert [x["url"] for x in r["results"]] == ["https://www.hedgehogs.example/diet"]


def test_tavily_client_extract_crawl_map(base_url):
    from tavily import TavilyClient
    client = TavilyClient(api_key="tvly-bilatu-123", api_base_url=base_url)
    r = client.extract(["https://example.org/h", "ftp://example.org/x"], include_images=True, format="text")
    assert len(r["results"]) == 1 and r["results"][0]["url"] == "https://example.org/h"
    assert r["results"][0]["raw_content"].startswith("Hedgehogs\n") and "](" not in r["results"][0]["raw_content"]
    assert r["results"][0]["images"] == ["https://example.org/img/h.jpg"]
    assert r["failed_results"][0]["url"] == "ftp://example.org/x" and "http" in r["failed_results"][0]["error"]

    r = client.crawl("https://docs.example/", max_depth=2, select_paths=["^/guide/"])
    assert r["base_url"] == "https://docs.example/"
    assert [x["url"] for x in r["results"]] == ["https://docs.example/guide/start"]   # the empty page is left out

    r = client.map("docs.example", allow_external=False, exclude_paths=["^/blog"])
    assert r["results"] == ["https://docs.example/guide/a", "https://docs.example/guide/b"]


def test_tavily_client_bad_key(base_url):
    from tavily import TavilyClient
    from tavily.errors import InvalidAPIKeyError
    with pytest.raises(InvalidAPIKeyError):
        TavilyClient(api_key="tvly-wrong", api_base_url=base_url).search("x")


def test_key_in_body_and_errors(app):
    from starlette.testclient import TestClient
    with TestClient(app) as c:
        r = c.post("/search", json={"api_key": "tvly-bilatu-123", "query": "hedgehog", "max_results": 1})
        assert r.status_code == 200 and len(r.json()["results"]) == 1
        r = c.post("/search", json={"query": "hedgehog"})
        assert r.status_code == 401 and "API key" in r.json()["detail"]["error"]
        auth = {"Authorization": "Bearer tvly-bilatu-123"}
        r = c.post("/search", json={"query": ""}, headers=auth)
        assert r.status_code == 400 and r.json()["detail"]["error"] == "query is required"
        r = c.post("/extract", json={"urls": [f"https://e.example/{i}" for i in range(21)]}, headers=auth)
        assert r.status_code == 400
        r = c.post("/crawl", content=b"not json", headers=auth)
        assert r.status_code == 400
        # The other routes still need a header token.
        assert c.get("/v1/search", params={"q": "x"}).status_code == 401


def test_map_without_crw_returns_page_links_and_warning(monkeypatch):
    from bilatu.config import Lane

    html = '<html><body><p>' + 'More documentation. ' * 12 + '</p><a href="/guide">Guide</a></body></html>'
    routes = {("reader", "/scrape"): lambda r: httpx.Response(200, json={"html": html, "status": 200})}
    real = httpx.AsyncClient
    monkeypatch.setattr(server.httpx, "AsyncClient", lambda **kw: real(transport=transport(routes, []), **kw))
    with TestClient(server.asgi_app(cfg(lanes=(Lane("only", trawl="http://reader"),)))) as c:
        body = {"url": "https://docs.example/"}
        result = c.post("/map", json=body)
        assert result.status_code == 200
        assert result.json()["results"] == ["https://docs.example/guide"]
        assert result.json()["partial"] and "page itself" in result.json()["warning"]
        assert c.post("/crawl", json=body).status_code == 502


def test_map_asks_for_limit_and_falls_back_to_page_links(app):
    """A large site's crw map can outlast the client: ask for `limit`, and on a timeout use the
    links on the page itself (docs.python.org timed out)."""
    from starlette.testclient import TestClient
    seen = []

    def slow_map(req):
        seen.append(json.loads(req.content)["limit"])
        raise httpx.ReadTimeout("crw map took too long", request=req)

    page = ("# Python docs\n\n[Tutorial](/3/tutorial/) [Library](https://docs.python.org/3/library/#top) "
            "[Tutorial again](/3/tutorial/) [Elsewhere](https://pypi.org/) " + "text " * 40)
    ROUTES[("pia-crw", "/v1/map")] = slow_map
    ROUTES[("pia-crw", "/v1/scrape")] = crw_ok(md=page)
    try:
        with TestClient(app) as c:
            r = c.post("/map", json={"url": "https://docs.python.org/3/", "limit": 5},
                       headers={"Authorization": "Bearer tvly-bilatu-123"})
            assert r.status_code == 200, r.text
            assert r.json()["results"] == ["https://docs.python.org/3/tutorial/", "https://docs.python.org/3/library/",
                                           "https://pypi.org/"]
            assert seen == [5]                              # no filter: asked for exactly the limit
            c.post("/map", json={"url": "https://docs.python.org/3/", "limit": 5, "allow_external": False},
                   headers={"Authorization": "Bearer tvly-bilatu-123"})
            assert seen[-1] == 25                           # a filter gets spare links to choose from
    finally:
        ROUTES[("pia-crw", "/v1/map")] = crw_map
        ROUTES[("pia-crw", "/v1/scrape")] = crw_ok(md=PAGE)


# A path that makes `(a|aa)+$` backtrack for seconds in Python's re.
SLOW_PATH = "/" + "a" * 34 + "!"


def test_map_path_patterns_cannot_stall_the_server(app):
    """A caller's backtracking pattern gets a bounded share of the event loop and matches nothing."""
    from starlette.testclient import TestClient

    def links(req):
        return httpx.Response(200, json={"success": True, "links": [f"https://docs.example{SLOW_PATH}",
                                                                     "https://docs.example/guide/a"]})

    ROUTES[("pia-crw", "/v1/map")] = links
    try:
        with TestClient(app) as c:
            started = time.monotonic()
            r = c.post("/map", json={"url": "https://docs.example/", "select_paths": ["(a|aa)+$"]},
                       headers={"Authorization": "Bearer tvly-bilatu-123"})
            assert time.monotonic() - started < 2
            assert r.status_code == 200 and r.json()["results"] == []
    finally:
        ROUTES[("pia-crw", "/v1/map")] = crw_map


def test_map_bad_or_too_many_patterns_are_400s(app):
    from starlette.testclient import TestClient
    auth = {"Authorization": "Bearer tvly-bilatu-123"}
    with TestClient(app) as c:
        for body in ({"select_paths": ["(unclosed"]}, {"exclude_paths": ["^/a"] * 21},
                     {"select_paths": ["a" * 201]}):
            r = c.post("/map", json={"url": "https://docs.example/", **body}, headers=auth)
            assert r.status_code == 400, (body, r.text)


def test_prefer_does_not_reorder_the_cached_results(app):
    """include_domains_mode=prefer sorts its own copy: a later prefer search (the same cache entry)
    keeps the engines' order for the rest, not the previous caller's preferred order."""
    with TestClient(app) as c:
        headers = {"Authorization": "Bearer tvly-bilatu-123"}

        def prefer(domain):
            body = {"query": "hedgehog", "include_domains": [domain], "include_domains_mode": "prefer"}
            return [r["url"] for r in c.post("/search", json=body, headers=headers).json()["results"]]
        assert prefer("pinterest.com")[0] == "https://pinterest.com/h"
        assert prefer("pinterest.com")[0] == "https://pinterest.com/h"      # from the cache
        assert prefer("hedgehogs.example") == ["https://www.hedgehogs.example/diet",
                                               "https://en.wikipedia.org/wiki/Hedgehog", "https://pinterest.com/h"]


def test_crawl_holds_the_landing_page_to_the_host_filter(tmp_path, monkeypatch):
    long = "words of a docs page " * 20

    def status(req):
        return httpx.Response(200, json={"status": "completed", "data": [
            {"metadata": {"sourceURL": "https://docs.example/go", "url": "https://other.example/content"},
             "markdown": "# Elsewhere\n\n" + long},
            {"metadata": {"sourceURL": "https://docs.example/guide"}, "markdown": "# Guide\n\n" + long}]})
    routes = {**ROUTES, ("pia-crw", "/v1/crawl/job1"): status}
    real = httpx.AsyncClient
    monkeypatch.setattr(server.httpx, "AsyncClient",
                        lambda **kw: real(transport=transport(routes, []), **{k: v for k, v in kw.items() if k != "transport"}))
    with TestClient(server.asgi_app(cfg())) as client:
        for body in ({"allow_external": False}, {"select_domains": ["docs.example"]}):
            r = client.post("/crawl", json={"url": "https://docs.example/", **body})
            assert [row["url"] for row in r.json()["results"]] == ["https://docs.example/guide"]


@pytest.mark.parametrize("path,body", [
    ("/extract", {"urls": ["https://e.example/"], "timeout": "abc"}),
    ("/map", {"url": "https://docs.example/", "timeout": "soon"}),
    ("/map", {"url": "https://docs.example/", "timeout": -5}),
    ("/search", {"query": "hedgehogs", "include_raw_content": True, "fetch_timeout": "x"}),
])
def test_bad_timeouts_are_400s(app, path, body):
    with TestClient(app) as client:
        r = client.post(path, json=body, headers={"Authorization": "Bearer tvly-bilatu-123"})
    assert r.status_code == 400 and "seconds" in r.text


def test_map_answers_within_its_timeout_when_crw_and_the_page_hang(tmp_path, monkeypatch):
    import asyncio

    async def hang(req):
        await asyncio.sleep(30)
        return httpx.Response(200, json={})
    routes = {**ROUTES, ("pia-crw", "/v1/map"): hang, ("pia-crw", "/v1/scrape"): hang}
    real = httpx.AsyncClient
    monkeypatch.setattr(server.httpx, "AsyncClient",
                        lambda **kw: real(transport=transport(routes, []), **{k: v for k, v in kw.items() if k != "transport"}))
    with TestClient(server.asgi_app(cfg(lanes=cfg().lanes[:1]))) as client:
        started = time.monotonic()
        r = client.post("/map", json={"url": "https://docs.example/", "timeout": 3})
    assert time.monotonic() - started < 6 and r.status_code >= 400


@pytest.mark.parametrize("status, code", [("failed", 502), ("cancelled", 502), ("timeout", 504), ("completed", 200)])
def test_tavily_crawl_terminal_status(app, monkeypatch, status, code):
    from bilatu.backends import Crw

    async def job(*args):
        return status, []

    monkeypatch.setattr(Crw, "crawl_job", job)
    with TestClient(app) as c:
        r = c.post("/crawl", json={"url": "https://docs.example/"},
                   headers={"Authorization": "Bearer tvly-bilatu-123"})
    assert r.status_code == code
    if code == 200:
        assert r.json()["results"] == []
    else:
        assert r.json()["detail"]["error"]
