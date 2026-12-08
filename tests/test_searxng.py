"""SearXNG's JSON API: as a search backend, and served for SearXNG clients."""
import asyncio
import base64

import httpx

from bilatu import server
from bilatu.engines import SearchDegraded
from test_bilatu import cfg, make_client, transport

SX = {"query": "hedgehog", "number_of_results": 2, "results": [
    {"url": "https://en.wikipedia.org/wiki/Hedgehog", "title": "Hedgehog", "content": "spiny mammal",
     "engine": "duckduckgo", "engines": ["duckduckgo", "brave"], "score": 2.0},
    {"url": "https://hedgehogs.example/", "title": "Care", "content": "", "engine": "qwant"},
    {"title": "no url"}]}


def searxng(req):
    assert req.url.params["format"] == "json"
    cat = req.url.params["categories"]
    return httpx.Response(200, json=SX if cat in ("general", "news") else {"results": []})


def state_with(routes, **kw):
    _, state = server.build(cfg(**kw))
    state.client = httpx.AsyncClient(transport=transport(routes, []))
    return state


def test_searxng_backend_alone():
    state = state_with({("searx", "/search"): searxng}, degoog=None, searxng="http://searx")
    rows = asyncio.run(state.search("hedgehog", 8))
    assert rows == [{"title": "Hedgehog", "url": "https://en.wikipedia.org/wiki/Hedgehog", "snippet": "spiny mammal",
                     "engines": ["duckduckgo", "brave"]},
                    {"title": "Care", "url": "https://hedgehogs.example/", "snippet": "", "engines": ["qwant"]}]


def test_searxng_is_degoogs_fallback():
    calls = []
    routes = {("degoog", "/api/search"): lambda r: httpx.Response(500, text="down"), ("searx", "/search"): searxng}
    _, state = server.build(cfg(searxng="http://searx"))
    state.client = httpx.AsyncClient(transport=transport(routes, calls))
    assert len(asyncio.run(state.search("hedgehog", 8))) == 2
    assert [c[0] for c in calls] == ["degoog", "searx"]
    # Degoog answering with nothing also falls through; Degoog answering with results does not.
    routes[("degoog", "/api/search")] = lambda r: httpx.Response(200, json={"results": []})
    assert len(asyncio.run(state.search("hedgehog two", 8))) == 2
    routes[("degoog", "/api/search")] = lambda r: httpx.Response(200, json={"results": [
        {"title": "D", "url": "https://d.example/", "snippet": "", "sources": []}]})
    calls.clear()
    assert [r["url"] for r in asyncio.run(state.search("hedgehog three", 8))] == ["https://d.example/"]
    assert [c[0] for c in calls] == ["degoog"]


def test_every_backend_down_raises():
    state = state_with({}, degoog=None, searxng="http://searx")
    try:
        asyncio.run(state.search("x", 3))
    except SearchDegraded as exc:
        assert exc.outcomes == [("searxng", "failed (HTTPStatusError)")]
    else:
        raise AssertionError("expected search degraded")


def test_serves_searxng_json(tmp_path, monkeypatch):
    routes = {("degoog", "/api/search"): lambda r: httpx.Response(200, json={"results": [
        {"title": "Hedgehog", "url": "https://en.wikipedia.org/wiki/Hedgehog?x=1", "snippet": "spiny", "sources": ["Bing"]}]})}
    with make_client(tmp_path, monkeypatch, routes) as client:
        assert client.get("/search", params={"q": "hedgehog", "format": "json"}).status_code == 401
        basic = base64.b64encode(b"openwebui:tok-123").decode()
        r = client.get("/search", params={"q": "hedgehog", "format": "json"}, headers={"Authorization": f"Basic {basic}"})
        assert r.status_code == 200
        body = r.json()
        hit = body["results"][0]
        assert body["number_of_results"] == 1 and body["answers"] == [] and body["suggestions"] == []
        assert hit["url"].startswith("https://en.wikipedia.org") and hit["content"] == "spiny"
        assert hit["engine"] == "Bing" and hit["parsed_url"][1] == "en.wikipedia.org" and hit["category"] == "general"
        auth = {"Authorization": "Bearer tok-123"}
        assert client.get("/search", params={"q": "x", "format": "html"}, headers=auth).status_code == 400
        assert client.get("/search", params={"q": "hedgehog", "pageno": "2"}, headers=auth).json()["results"] == []
        # Tavily's POST /search still answers beside it.
        assert client.post("/search", json={"query": "hedgehog"}, headers=auth).json()["results"][0]["content"] == "spiny"
