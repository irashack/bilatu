"""Firecrawl-compatible endpoints, checked with Firecrawl's own SDK (v2 and v1 clients)."""
import socket
import threading
import time

import httpx
import pytest
import uvicorn

from bilatu import server
from test_bilatu import cfg, crw_ok, transport
from test_tavily import PAGE, crawl_start, crawl_status, crw_map, degoog

HTML = ('<html lang="en"><head><title>Hedgehogs &amp; diet</title>'
        '<meta name="description" content="What hedgehogs eat"></head><body>'
        '<p>' + "Hedgehogs eat beetles and caterpillars. " * 20 + '</p>'
        '<a href="/diet">Diet</a> <a href="https://other.example/x">Elsewhere</a></body></html>')

ROUTES = {("degoog", "/api/search"): degoog, ("pia-crw", "/v1/scrape"): crw_ok(md=PAGE, raw=HTML),
          ("pia-crw", "/v1/crawl"): crawl_start, ("pia-crw", "/v1/crawl/job1"): crawl_status,
          ("pia-crw", "/v1/map"): crw_map}

TOKEN = "fc-bilatu-123"


@pytest.fixture
def app(tmp_path, monkeypatch):
    tok = tmp_path / "tokens"
    tok.write_text(f"hermes:{TOKEN}\nother:fc-other-456\n")
    real = httpx.AsyncClient
    calls = []
    monkeypatch.setattr(server.httpx, "AsyncClient",
                        lambda **kw: real(transport=transport(ROUTES, calls), **{k: v for k, v in kw.items() if k != "transport"}))
    return server.asgi_app(cfg(tokens_file=str(tok)))


@pytest.fixture
def base_url(app):
    """Bilatu on a real port, for Firecrawl's SDK (which speaks requests, not ASGI)."""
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


def test_sdk_v2_scrape(base_url):
    from firecrawl import Firecrawl
    fc = Firecrawl(api_key=TOKEN, api_url=base_url)
    doc = fc.scrape("https://example.org/h", formats=["markdown", "html", "links"], timeout=60000)
    assert doc.markdown == PAGE and doc.html == HTML
    assert "https://example.org/diet" in doc.links and "https://other.example/x" in doc.links
    assert doc.metadata.title == "Hedgehogs & diet" and doc.metadata.description == "What hedgehogs eat"
    assert doc.metadata.status_code == 200 and doc.metadata.language == "en"
    assert doc.metadata.source_url == "https://example.org/h"

    # Unsupported formats are left out with a warning, not refused.
    doc = fc.scrape("https://example.org/h", formats=["markdown", "screenshot"])
    assert doc.markdown == PAGE and doc.screenshot is None and "screenshot" in (doc.warning or "")


def test_sdk_v2_search_map_crawl(base_url):
    from firecrawl import Firecrawl
    fc = Firecrawl(api_key=TOKEN, api_url=base_url)
    r = fc.search("hedgehog diet", limit=2)
    assert [x.url for x in r.web] == ["https://en.wikipedia.org/wiki/Hedgehog", "https://www.hedgehogs.example/diet"]
    assert r.web[0].title == "Hedgehog - Wikipedia" and r.web[0].description == "spiny"

    r = fc.search("hedgehog", limit=1, scrape_options={"formats": ["markdown"]})
    assert r.web[0].markdown == PAGE

    m = fc.map("https://docs.example/", limit=10)
    assert [link.url for link in m.links] == ["https://docs.example/guide/a", "https://docs.example/guide/b",
                                              "https://docs.example/blog/c"]   # another site is left out
    m = fc.map("https://docs.example/", search="blog")
    assert [link.url for link in m.links] == ["https://docs.example/blog/c"]

    job = fc.crawl("https://docs.example/", limit=10, include_paths=["^/guide/"], poll_interval=1, timeout=30)
    assert job.status == "completed"
    assert [d.metadata.source_url for d in job.data] == ["https://docs.example/guide/start"]   # the empty page is left out
    assert job.data[0].markdown.startswith("# Start")


def test_sdk_v1_scrape_and_search(base_url):
    from firecrawl import V1FirecrawlApp
    app = V1FirecrawlApp(api_key=TOKEN, api_url=base_url)
    r = app.scrape_url("https://example.org/h", formats=["markdown"])
    assert r.markdown == PAGE and r.metadata["sourceURL"] == "https://example.org/h"
    r = app.search("hedgehog diet", limit=2)
    assert [x["url"] for x in r.data] == ["https://en.wikipedia.org/wiki/Hedgehog", "https://www.hedgehogs.example/diet"]
    r = app.map_url("https://docs.example/", limit=2)
    assert r.links == ["https://docs.example/guide/a", "https://docs.example/guide/b"]


def test_auth_errors_and_ownership(app):
    from starlette.testclient import TestClient
    auth = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(app) as c:
        assert c.post("/v2/scrape", json={"url": "https://example.org/h"}).status_code == 401
        assert c.post("/v1/search", json={"query": "x"},
                      headers={"Authorization": "Bearer wrong"}).status_code == 401
        r = c.post("/v2/scrape", json={}, headers=auth)
        assert r.status_code == 400 and r.json() == {"success": False, "error": "url is required"}
        r = c.post("/v1/search", content=b"not json", headers=auth)
        assert r.status_code == 400 and r.json()["success"] is False
        r = c.post("/v2/scrape", json={"url": "ftp://example.org/x"}, headers=auth)
        assert r.status_code == 400 and r.json()["success"] is False
        # Bilatu's own GET /v1/search still answers beside Firecrawl's POST.
        assert c.get("/v1/search", params={"q": "hedgehog"}, headers=auth).json()["results"]

        # A crawl belongs to the token that started it.
        start = c.post("/v2/crawl", json={"url": "https://docs.example/"}, headers=auth).json()
        assert start["success"] and start["url"].endswith(f"/v2/crawl/{start['id']}")
        other = {"Authorization": "Bearer fc-other-456"}
        assert c.get(f"/v2/crawl/{start['id']}", headers=other).status_code == 404
        for _ in range(50):
            s = c.get(f"/v2/crawl/{start['id']}", headers=auth).json()
            if s["status"] != "scraping":
                break
            time.sleep(0.05)
        assert s["success"] and s["status"] == "completed" and s["creditsUsed"] == 0
        assert c.delete(f"/v2/crawl/{start['id']}", headers=auth).json()["success"]


def test_blocked_page_is_an_error(tmp_path, monkeypatch):
    from starlette.testclient import TestClient
    from test_bilatu import crw_blocked, trawl_fail
    routes = {("pia-crw", "/v1/scrape"): crw_blocked, ("nord-crw", "/v1/scrape"): crw_blocked,
              ("pia-trawl", "/scrape"): trawl_fail, ("nord-trawl", "/scrape"): trawl_fail}
    real = httpx.AsyncClient
    monkeypatch.setattr(server.httpx, "AsyncClient",
                        lambda **kw: real(transport=transport(routes, []), **{k: v for k, v in kw.items() if k != "transport"}))
    tok = tmp_path / "tokens"
    tok.write_text(f"hermes:{TOKEN}\n")
    with TestClient(server.asgi_app(cfg(tokens_file=str(tok)))) as c:
        r = c.post("/v1/scrape", json={"url": "https://example.org/h"}, headers={"Authorization": f"Bearer {TOKEN}"})
        body = r.json()
        assert r.status_code in (403, 502) and body["success"] is False and body["error"]
        assert "secret" not in body["error"]
