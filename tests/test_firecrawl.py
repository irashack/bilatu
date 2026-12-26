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


def _app(tmp_path, monkeypatch, routes, tokens=f"hermes:{TOKEN}\n", **kw):
    tok = tmp_path / "tokens"
    tok.write_text(tokens)
    real = httpx.AsyncClient
    monkeypatch.setattr(server.httpx, "AsyncClient",
                        lambda **a: real(transport=transport(routes, []), **{k: v for k, v in a.items() if k != "transport"}))
    return server.asgi_app(cfg(tokens_file=str(tok), **kw))


def _wait(c, job, headers):
    for _ in range(100):
        s = c.get(f"/v2/crawl/{job}", headers=headers).json()
        if s.get("status") != "scraping":
            return s
        time.sleep(0.05)
    return s


def test_lookup_at_capacity_only_evicts_for_a_new_job(tmp_path, monkeypatch):
    from starlette.testclient import TestClient
    from bilatu import firecrawl

    monkeypatch.setattr(firecrawl, "CRAWLS_KEPT", 1)
    auth = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(_app(tmp_path, monkeypatch, ROUTES)) as c:
        def start():
            return c.post("/v2/crawl", json={"url": "https://docs.example/"}, headers=auth).json()["id"]

        job = start()
        assert _wait(c, job, auth)["status"] == "completed"
        assert c.post("/v2/crawl", json={"url": "https://docs.example/", "limit": "bad"}, headers=auth).status_code == 400
        assert c.get(f"/v2/crawl/{job}", headers=auth).status_code == 200
        assert _wait(c, start(), auth)["status"] == "completed"
        assert c.get(f"/v2/crawl/{job}", headers=auth).status_code == 404


def test_cancel_finished_crawl_returns_existing_status(tmp_path, monkeypatch):
    from starlette.testclient import TestClient

    auth = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(_app(tmp_path, monkeypatch, ROUTES)) as c:
        job = c.post("/v2/crawl", json={"url": "https://docs.example/"}, headers=auth).json()["id"]
        assert _wait(c, job, auth)["status"] == "completed"
        assert c.delete(f"/v2/crawl/{job}", headers=auth).json()["status"] == "completed"


@pytest.mark.parametrize("path", ["/map", "/crawl", "/v2/crawl"])
def test_filter_timeout_reports_partial_results(tmp_path, monkeypatch, path):
    from starlette.testclient import TestClient
    from bilatu import paths

    monkeypatch.setattr(paths, "MATCH_BUDGET", 0.0)
    auth = {"Authorization": f"Bearer {TOKEN}"}
    field = "includePaths" if path == "/v2/crawl" else "select_paths"
    with TestClient(_app(tmp_path, monkeypatch, ROUTES)) as c:
        out = c.post(path, json={"url": "https://docs.example/", field: ["^/"]}, headers=auth).json()
        if path == "/v2/crawl":
            out = _wait(c, out["id"], auth)
            assert out["data"] == []
        else:
            assert out["results"] == []
        assert out["partial"] and "path filter" in out["warning"]


def test_crawls_belong_to_tokens_not_names(tmp_path, monkeypatch):
    """Two tokens under one name are still two owners, for status and for cancel."""
    from starlette.testclient import TestClient
    app = _app(tmp_path, monkeypatch, ROUTES, tokens=f"hermes:{TOKEN}\nhermes:fc-rotated-789\n")
    mine, theirs = {"Authorization": f"Bearer {TOKEN}"}, {"Authorization": "Bearer fc-rotated-789"}
    with TestClient(app) as c:
        r = c.get("/v2/crawl/x")
        assert r.status_code == 401 and r.json() == {"success": False, "error": "unauthorized"}
        assert c.get("/v1/search", params={"q": "x"}).status_code == 401
        job = c.post("/v2/crawl", json={"url": "https://docs.example/"}, headers=mine).json()["id"]
        assert c.get(f"/v2/crawl/{job}", headers=theirs).status_code == 404
        assert c.delete(f"/v2/crawl/{job}", headers=theirs).status_code == 404
        assert _wait(c, job, mine)["status"] == "completed"


def test_errors_do_not_quote_backends(tmp_path, monkeypatch):
    from starlette.testclient import TestClient
    leak = "crw at http://crw.internal:3000 said: proxy user:hunter2"

    def crw_fails(req):
        return httpx.Response(500, json={"success": False, "error": leak})

    def degoog_broken(req):
        raise httpx.ConnectError(f"connect to {leak} failed")

    routes = {("pia-crw", "/v1/scrape"): crw_fails, ("nord-crw", "/v1/scrape"): crw_fails,
              ("pia-trawl", "/scrape"): crw_fails, ("nord-trawl", "/scrape"): crw_fails,
              ("degoog", "/api/search"): degoog}
    auth = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(_app(tmp_path, monkeypatch, routes)) as c:
        r = c.post("/v2/scrape", json={"url": "https://example.org/h"}, headers=auth)
        assert r.status_code in (403, 502) and "internal" not in r.text and "hunter2" not in r.text
        r = c.post("/v2/search", json={"query": "hedgehog", "scrapeOptions": {"formats": ["markdown"]}}, headers=auth)
        assert r.status_code == 200 and "internal" not in r.text and "hunter2" not in r.text
        assert all(row["metadata"]["error"] for row in r.json()["data"]["web"])
    routes[("degoog", "/api/search")] = degoog_broken
    with TestClient(_app(tmp_path, monkeypatch, routes, searxng=None)) as c:
        r = c.post("/v1/search", json={"query": "hedgehog"}, headers=auth)
        # Every backend down is degraded: a 503 naming the backends' kinds, never their addresses.
        assert r.status_code == 503 and r.json()["success"] is False
        assert r.json()["error"].startswith("search degraded") and "degoog: failed (ConnectError)" in r.json()["error"]
        assert "internal" not in r.text and "hunter2" not in r.text
    with TestClient(_app(tmp_path, monkeypatch, routes, degoog=None, searxng=None)) as c:
        r = c.post("/v2/search", json={"query": "hedgehog"}, headers=auth)
        assert r.status_code == 501 and "degoog" not in r.text.lower()


def test_bad_options_are_400s(app):
    from starlette.testclient import TestClient
    auth = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(app) as c:
        for body in ({"query": "x", "sources": "web"}, {"query": "x", "sources": 123},
                     {"query": "x", "sources": [5]}, {"query": "x", "scrapeOptions": "markdown"}):
            r = c.post("/v2/search", json=body, headers=auth)
            assert r.status_code == 400 and r.json()["success"] is False, body
        many = {"url": "https://docs.example/", "includePaths": ["^/a"] * 21}
        assert c.post("/v2/crawl", json=many, headers=auth).status_code == 400
        long = {"url": "https://docs.example/", "excludePaths": ["a" * 201]}
        assert c.post("/v2/crawl", json=long, headers=auth).status_code == 400
        assert c.post("/v2/crawl", json={"url": "https://docs.example/", "scrapeOptions": []},
                      headers=auth).status_code == 400


def test_crawl_status_follows_crw(tmp_path, monkeypatch):
    """A failed crw crawl is failed here; a links-only crawl carries no markdown; a page that
    landed on a private address is dropped."""
    from starlette.testclient import TestClient
    long = "words of a docs page " * 20
    state = {"status": "failed"}

    def status(req):
        return httpx.Response(200, json={"status": state["status"], "data": [
            {"metadata": {"sourceURL": "https://docs.example/a", "url": "https://docs.example/a"},
             "markdown": "# A\n\n[b](https://docs.example/b) " + long},
            {"metadata": {"sourceURL": "https://docs.example/old", "url": "http://127.0.0.1/admin"},
             "markdown": "# Admin\n\n" + long}]})

    routes = dict(ROUTES)
    routes[("pia-crw", "/v1/crawl/job1")] = status
    auth = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(_app(tmp_path, monkeypatch, routes, allow_private_targets=False)) as c:
        start = c.post("/v2/crawl", json={"url": "https://93.184.215.14/"}, headers=auth)
        assert start.status_code == 200, start.text
        s = _wait(c, start.json()["id"], auth)
        assert s["status"] == "failed" and s["error"]
        state["status"] = "completed"
        job = c.post("/v2/crawl", json={"url": "https://93.184.215.14/", "allowExternalLinks": True,
                                        "scrapeOptions": {"formats": ["links"]}}, headers=auth).json()["id"]
        s = _wait(c, job, auth)
        assert s["status"] == "completed"
        assert [d["metadata"]["url"] for d in s["data"]] == ["https://docs.example/a"]
        assert "markdown" not in s["data"][0] and s["data"][0]["links"] == ["https://docs.example/b"]


def test_cancel_reaches_crw(tmp_path, monkeypatch):
    from starlette.testclient import TestClient
    methods = []

    def status(req):
        methods.append(req.method)
        if req.method == "DELETE":
            return httpx.Response(200, json={"status": "cancelled"})
        return httpx.Response(200, json={"status": "scraping", "data": []})

    routes = dict(ROUTES)
    routes[("pia-crw", "/v1/crawl/job1")] = status
    auth = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(_app(tmp_path, monkeypatch, routes)) as c:
        job = c.post("/v2/crawl", json={"url": "https://docs.example/"}, headers=auth).json()["id"]
        for _ in range(50):
            if methods:
                break
            time.sleep(0.05)
        assert c.delete(f"/v2/crawl/{job}", headers=auth).json() == {"success": True, "status": "cancelled"}
        for _ in range(50):
            if "DELETE" in methods:
                break
            time.sleep(0.05)
        assert "DELETE" in methods
        assert c.get(f"/v2/crawl/{job}", headers=auth).json()["status"] == "cancelled"


@pytest.mark.parametrize("version,key", [(1, "maxChars"), (2, "max_chars")])
def test_scrape_excerpt(app, version, key):
    from starlette.testclient import TestClient
    with TestClient(app) as client:
        response = client.post(f"/v{version}/scrape", headers={"Authorization": f"Bearer {TOKEN}"},
                               json={"url": "https://example.org", "query": "diet", key: 200})
        doc = response.json()["data"]
        assert doc["excerpt"]["mode"] == "query" and len(doc["markdown"]) <= 200
        assert doc["metadata"]["title"] == "Hedgehogs"


def test_crawl_path_patterns_cannot_stall_the_server(tmp_path, monkeypatch):
    """includePaths run in the crawl's background task on the event loop: a backtracking pattern
    must not freeze it."""
    from starlette.testclient import TestClient
    long = "words of a docs page " * 20

    def status(req):
        return httpx.Response(200, json={"status": "completed", "data": [
            {"metadata": {"sourceURL": "https://docs.example/" + "a" * 34 + "!"}, "markdown": "# A\n\n" + long},
            {"metadata": {"sourceURL": "https://docs.example/aa"}, "markdown": "# B\n\n" + long}]})

    routes = dict(ROUTES)
    routes[("pia-crw", "/v1/crawl/job1")] = status
    auth = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(_app(tmp_path, monkeypatch, routes)) as c:
        started = time.monotonic()
        job = c.post("/v2/crawl", json={"url": "https://docs.example/", "includePaths": ["(a|aa)+$"]}, headers=auth)
        assert job.status_code == 200, job.text
        s = _wait(c, job.json()["id"], auth)
        assert time.monotonic() - started < 3
        assert s["status"] == "completed"


def test_hostile_html_metadata_is_fast():
    """Page bytes come from any site: the metadata scans must stay linear on markup that never
    closes a tag."""
    from bilatu.backends import html_text
    from bilatu.firecrawl import _meta, links_of, title_of
    for raw in ("<title" * 40000, "<meta" * 40000, "<a " * 40000, "<html" * 40000, "<script>" * 40000, "<" * 200000):
        started = time.monotonic()
        title_of("", raw), _meta(raw, "description", "og:description"), links_of("", raw, "https://e.example/")
        html_text(raw)
        assert time.monotonic() - started < 1, raw[:10]
    page = ('<head><title>A &amp; B</title><meta property="og:description" content="Spines"></head>'
            '<header>kept</header><script>x()</script><p>text</p><style>p{}</style>')
    assert title_of("", page) == "A & B" and _meta(page, "description", "og:description") == "Spines"
    assert html_text(page).split() == ["kept", "text"]


def test_crawls_are_capped_per_token(tmp_path, monkeypatch):
    """One token can't hold every crawl slot: past CRAWLS_PER_TOKEN running it gets a 429, and
    another token can still start one."""
    from starlette.testclient import TestClient
    from bilatu import firecrawl

    def still_scraping(req):
        return httpx.Response(200, json={"status": "scraping", "data": []})

    routes = {**ROUTES, ("pia-crw", "/v1/crawl/job1"): still_scraping}
    app = _app(tmp_path, monkeypatch, routes, tokens=f"hermes:{TOKEN}\nother:fc-other-456\n")
    mine, theirs = {"Authorization": f"Bearer {TOKEN}"}, {"Authorization": "Bearer fc-other-456"}
    body = {"url": "https://docs.example/"}
    with TestClient(app) as c:
        jobs = [c.post("/v2/crawl", json=body, headers=mine).json()["id"]
                for _ in range(firecrawl.CRAWLS_PER_TOKEN)]
        r = c.post("/v2/crawl", json=body, headers=mine)
        assert r.status_code == 429 and "this token" in r.json()["error"]
        assert c.post("/v2/crawl", json=body, headers=theirs).status_code == 200
        # A cancelled crawl frees its slot.
        assert c.delete(f"/v2/crawl/{jobs[0]}", headers=mine).json()["success"]
        assert c.post("/v2/crawl", json=body, headers=mine).status_code == 200


def test_failed_steps_do_not_name_sidecars(tmp_path, monkeypatch):
    """A backend's error text and an httpx exception's message reach `tried` without the
    sidecars' or proxies' URLs and host:port."""
    from starlette.testclient import TestClient
    from bilatu.backends import _scrub

    assert _scrub("proxy http://user:pw@gluetun:8888/x refused") == "proxy <url> refused"
    assert _scrub("Client error '500' for url 'http://camofox:9377/tabs/1'") == "Client error '500' for url '<url>'"
    assert _scrub("connect to crw-pia:3000 failed") == "connect to <host> failed"
    assert _scrub("no answer in 30 s; HTTP 503") == "no answer in 30 s; HTTP 503"

    def crw_fails(req):
        return httpx.Response(200, json={"success": False, "error": "upstream proxy http://pia-gluetun:8888 refused",
                                         "data": {"markdown": "", "metadata": {"statusCode": 502}}})

    def trawl_fails(req):
        return httpx.Response(200, json={"status": "error", "message": "tier 4 via socks5://nord-proxy:1080 failed",
                                         "statusCode": 502})

    routes = {("pia-crw", "/v1/scrape"): crw_fails, ("nord-crw", "/v1/scrape"): crw_fails,
              ("pia-trawl", "/scrape"): trawl_fails, ("nord-trawl", "/scrape"): trawl_fails}
    auth = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(_app(tmp_path, monkeypatch, routes)) as c:
        r = c.get("/v1/fetch", params={"url": "https://example.org/h"}, headers=auth)
        assert r.status_code == 502 and r.json()["tried"]
        for name in ("gluetun", "8888", "nord-proxy", "1080"):
            assert name not in r.text


def test_map_warns_when_links_may_be_missing(app, monkeypatch):
    from starlette.testclient import TestClient
    answers = {}

    async def site_map(self, url, want, timeout):
        return [f"https://docs.example/p{i}" for i in range(answers["links"] or want)], answers["missing"]
    monkeypatch.setattr(server.State, "site_map", site_map)
    with TestClient(app) as c:
        def warning(links, missing, **body):
            answers.update(links=links, missing=missing)
            r = c.post("/v2/map", json={"url": "https://docs.example/", "limit": 2, **body},
                       headers={"Authorization": f"Bearer {TOKEN}"})
            assert r.status_code == 200 and r.json()["success"]
            return r.json().get("warning")
        assert warning(2, "") is None and warning(3, "", search="p1") is None
        assert warning(2, "too large") == "too large"
        # A search looks among limit * 5 links: the one it wants may come after them.
        assert warning(None, "", search="pricing") == "only the first 10 links of the site were searched"


async def test_individual_crawl_status_codes(tmp_path, monkeypatch):
    from starlette.testclient import TestClient
    from test_site_focus import tool

    url = "https://docs.example/"
    data = [{"metadata": {"sourceURL": url + str(code), "statusCode": code}, "markdown": PAGE}
            for code in (404, 410, 203, None)]
    routes = {**ROUTES, ("pia-crw", "/v1/crawl/job1"): lambda r: httpx.Response(
        200, json={"status": "completed", "data": data})}
    result = await tool(routes, "crawl", {"url": url})
    assert result["skipped"] == 2 and len(result["pages"]) == 2
    auth = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(_app(tmp_path, monkeypatch, routes)) as c:
        rows = c.post("/crawl", json={"url": url}, headers=auth).json()["results"]
        assert [r["url"] for r in rows] == [url + "203", url + "None"]
        job = c.post("/v2/crawl", json={"url": url}, headers=auth).json()["id"]
        docs = _wait(c, job, auth)["data"]
        assert [doc["metadata"]["statusCode"] for doc in docs] == [203, 200]
