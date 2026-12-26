import base64
import json

import httpx
import pytest
from starlette.testclient import TestClient

from bilatu import server
from bilatu.backends import judge, looks_blocked, sniff_type
from bilatu.config import Config, Lane
from bilatu.fetcher import Fetcher
from bilatu.guard import TargetRefused, check_target, site_of

RSS = '<?xml version="1.0"?><rss version="2.0"><channel><title>News</title></channel></rss>'


def cfg(**kw):
    base = dict(lanes=(Lane("pia", "http://pia-crw", "http://pia-trawl"),
                       Lane("nord", "http://nord-crw", "http://nord-trawl")),
                degoog="http://degoog", camofox="http://camofox", per_domain_interval=0,
                allow_private_targets=True, ladder="lane-first", lane_search=())
    base.update(kw)
    return Config(**base)


def transport(routes, calls):
    """routes: {(host, path): callable(request) -> httpx.Response}"""
    def handle(request: httpx.Request):
        calls.append((request.url.host, request.url.path))
        fn = routes.get((request.url.host, request.url.path))
        if fn is None:
            return httpx.Response(404, json={"error": "no route"})
        return fn(request)
    return httpx.MockTransport(handle)


def crw_ok(md="# Hello world\n" + "text " * 100, raw=RSS):
    def fn(req):
        body = json.loads(req.content)
        data = {"metadata": {"statusCode": 200, "renderedWith": "http"}}
        data["rawHtml" if "rawHtml" in body["formats"] else "markdown"] = raw if "rawHtml" in body["formats"] else md
        return httpx.Response(200, json={"success": True, "data": data})
    return fn


def crw_blocked(req):
    return httpx.Response(403, json={"success": False, "error": "Blocked by anti-bot (cloudflare)",
                                     "data": {"metadata": {"statusCode": 403}}})


def trawl_ok(req):
    return httpx.Response(200, json={"html": "<html><body><p>" + "words " * 200 + "</p></body></html>",
                                     "status": 200, "tier": 3})


def trawl_fail(req):
    return httpx.Response(500, json={"error": "All tiers exhausted via http://user:secret@10.0.0.1:1080"})


async def test_crw_first():
    calls = []
    async with httpx.AsyncClient(transport=transport({("pia-crw", "/v1/scrape"): crw_ok()}, calls)) as c:
        page = await Fetcher(cfg(), c).fetch("https://example.org/a")
    assert page.ok and page.via == "pia/crw/http" and calls == [("pia-crw", "/v1/scrape")]


async def test_trawl_then_next_lane_and_memory(tmp_path):
    calls = []
    routes = {("pia-crw", "/v1/scrape"): crw_blocked, ("pia-trawl", "/scrape"): trawl_fail,
              ("nord-crw", "/v1/scrape"): crw_ok()}
    state = tmp_path / "state.json"
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        f = Fetcher(cfg(state_file=str(state)), c)
        page = await f.fetch("https://news.example.org/feed", raw=True)
        assert page.ok and page.via.startswith("nord/") and page.raw == RSS
        assert [t.split(":")[0] for t in page.tried] == ["pia/crw", "pia/trawl", "nord/crw"]
        assert "secret" not in json.dumps(page.tried)
        assert json.loads(state.read_text()) == {"lanes": {"example.org": "nord"},
                                                 "steps": {"example.org": "nord/crw"}}
        calls.clear()
        await f.fetch("https://example.org/other", raw=True)
        assert calls[0] == ("nord-crw", "/v1/scrape")      # the remembered lane goes first
    assert Fetcher(cfg(state_file=str(state)), None).memory == {"example.org": "nord"}


async def test_remembered_step_goes_first(tmp_path):
    """A site only trawl reads: the repeat fetch starts at trawl, not at every lane's crw."""
    calls = []
    routes = {("pia-crw", "/v1/scrape"): crw_blocked, ("nord-crw", "/v1/scrape"): crw_blocked,
              ("pia-trawl", "/scrape"): trawl_ok}
    state = tmp_path / "state.json"
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        f = Fetcher(cfg(state_file=str(state), ladder="crw-first"), c)
        page = await f.fetch("https://medium.example/a")
        assert page.ok and [t.split(":")[0] for t in page.tried] == ["pia/crw", "nord/crw", "pia/trawl"]
        assert json.loads(state.read_text())["steps"] == {"medium.example": "pia/trawl"}
        calls.clear()
        page = await f.fetch("https://medium.example/b")
        assert page.ok and calls == [("pia-trawl", "/scrape")]
        assert page.tried == ["pia/trawl (worked last time): ok"]
    # It survives a restart, and an old state file with lanes only still loads.
    assert Fetcher(cfg(state_file=str(state)), None).step_memory == {"medium.example": "pia/trawl"}
    state.write_text(json.dumps({"lanes": {"x.example": "nord"}}))
    old = Fetcher(cfg(state_file=str(state)), None)
    assert old.memory == {"x.example": "nord"} and old.step_memory == {}


async def test_remembered_step_that_fails_falls_back_to_the_ladder(tmp_path):
    calls = []
    routes = {("pia-crw", "/v1/scrape"): crw_ok(), ("nord-trawl", "/scrape"): trawl_fail}
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"lanes": {"example.org": "nord"}, "steps": {"example.org": "nord/trawl"}}))
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        f = Fetcher(cfg(state_file=str(state), ladder="crw-first"), c)
        page = await f.fetch("https://example.org/a")
    assert page.ok and calls[0] == ("nord-trawl", "/scrape") and page.via == "pia/crw/http"
    assert page.tried[0].startswith("nord/trawl (worked last time): ")
    assert json.loads(state.read_text())["steps"] == {"example.org": "pia/crw"}


async def test_remembered_step_unknown_or_unfit_is_ignored(tmp_path):
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"steps": {"a.example": "gone/crw", "b.example": "pia/render",
                                           "c.example": "browser", "d.example": 7}}))
    f = Fetcher(cfg(state_file=str(state), render_renderer="camoufox"), None)
    assert f.remembered("a.example", False) is None
    assert f.remembered("b.example", True) is None          # raw mode never renders
    assert f.remembered("c.example", True) is None
    assert f.remembered("c.example", False) == (None, "browser")
    assert "d.example" not in f.step_memory


async def test_cache_and_fresh():
    calls = []
    async with httpx.AsyncClient(transport=transport({("pia-crw", "/v1/scrape"): crw_ok()}, calls)) as c:
        f = Fetcher(cfg(), c)
        await f.fetch("https://example.org/a")
        await f.fetch("https://example.org/a")
        assert len(calls) == 1
        await f.fetch("https://example.org/a", fresh=True)
        assert len(calls) == 2


async def test_all_lanes_refuse():
    calls = []
    routes = {(h, p): fn for h in ("pia-crw", "nord-crw") for p, fn in [("/v1/scrape", crw_blocked)]}
    routes.update({(h, "/scrape"): trawl_fail for h in ("pia-trawl", "nord-trawl")})
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        page = await Fetcher(cfg(), c).fetch("https://walled.example/")
    assert not page.ok and page.blocked and len(page.tried) == 4


async def test_private_targets_refused():
    with pytest.raises(TargetRefused):
        await check_target("http://127.0.0.1:8080/", allow_private=False)
    with pytest.raises(TargetRefused):
        await check_target("http://10.1.2.3/", allow_private=False)
    with pytest.raises(TargetRefused):
        await check_target("file:///etc/passwd", allow_private=False)


def test_helpers():
    assert site_of("https://www.bbc.co.uk/news") == "bbc.co.uk"
    assert site_of("https://religionnews.com/feed/") == "religionnews.com"
    assert sniff_type(RSS).startswith("application/rss+xml")
    assert sniff_type("<html>").startswith("text/html")
    assert looks_blocked(200, "Just a moment...") and not looks_blocked(200, "Just a moment " + "x" * 7000)
    assert looks_blocked(200, "", "Blocked by anti-bot (datadome)")


def make_client(tmp_path, monkeypatch, routes, tokens=True):
    tok = tmp_path / "tokens"
    tok.write_text("miniflux:tok-123\n")
    c = cfg(tokens_file=str(tok) if tokens else None)
    real = httpx.AsyncClient
    calls = []
    monkeypatch.setattr(server.httpx, "AsyncClient",
                        lambda **kw: real(transport=transport(routes, calls), **{k: v for k, v in kw.items() if k != "transport"}))
    return TestClient(server.asgi_app(c))


def test_rest_raw_auth_and_type(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch, {("pia-crw", "/v1/scrape"): crw_ok()}) as client:
        assert client.get("/healthz").json()["lanes"] == ["pia", "nord"]
        assert client.get("/v1/raw", params={"url": "https://example.org/feed"}).status_code == 401
        basic = base64.b64encode(b"miniflux:tok-123").decode()
        r = client.get("/v1/raw", params={"url": "https://example.org/feed"}, headers={"Authorization": f"Basic {basic}"})
        assert r.status_code == 200 and r.text == RSS
        assert r.headers["content-type"].startswith("application/rss+xml") and r.headers["x-bilatu-via"] == "pia/crw/http"
        r = client.get("/v1/fetch", params={"url": "https://example.org/a"}, headers={"Authorization": "Bearer tok-123"})
        assert r.json()["ok"] and r.json()["markdown"].startswith("# Hello")
        # The site's bytes are served from Bilatu's origin: never sniffed, sandboxed.
        r = client.get("/v1/raw", params={"url": "https://example.org/feed"}, headers={"Authorization": "Bearer tok-123"})
        assert r.headers["x-content-type-options"] == "nosniff" and r.headers["content-security-policy"] == "sandbox"


def test_bad_tokens_and_params_are_4xx_not_500(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch, {}) as client:
        for header in (b"Bearer \xe9t\xe9", b"Basic " + base64.b64encode("x:\xe9".encode())):
            assert client.get("/v1/search", params={"q": "x"}, headers={"Authorization": header}).status_code == 401
            assert client.get("/search", params={"q": "x"}, headers={"Authorization": header}).status_code == 401
        r = client.get("/v1/search", params={"q": "x", "limit": "x"}, headers={"Authorization": "Bearer tok-123"})
        assert r.status_code == 400


def test_rest_search(tmp_path, monkeypatch):
    def degoog(req):
        assert req.url.params["q"] == "hedgehog"
        return httpx.Response(200, json={"results": [{"title": "Hedgehog", "url": "https://en.wikipedia.org/wiki/Hedgehog",
                                                       "snippet": "spiny", "sources": ["Bing"]}]})
    with make_client(tmp_path, monkeypatch, {("degoog", "/api/search"): degoog}, tokens=False) as client:
        r = client.get("/v1/search", params={"q": "hedgehog"})
        assert r.json()["results"][0]["engines"] == ["Bing"]


def test_empty_search_is_not_cached_and_fresh_skips_the_cache(tmp_path, monkeypatch):
    answers = [[], [{"title": "Hedgehog", "url": "https://en.wikipedia.org/wiki/Hedgehog", "snippet": "spiny"}],
               [{"title": "Hog", "url": "https://hog.example/", "snippet": "new"}]]
    seen = []

    def degoog(req):
        seen.append(1)
        return httpx.Response(200, json={"results": answers[len(seen) - 1]})
    with make_client(tmp_path, monkeypatch, {("degoog", "/api/search"): degoog}, tokens=False) as client:
        r = client.get("/v1/search", params={"q": "hedgehog"})          # empty is degraded, not success
        assert r.status_code == 503 and r.json()["degraded"] and "degoog: empty" in r.json()["error"]
        assert r.headers["retry-after"] == "60" and "results" not in r.json()
        r = client.get("/v1/search", params={"q": "hedgehog"})          # the empty answer was not kept
        assert r.json()["results"][0]["title"] == "Hedgehog" and len(seen) == 2
        client.get("/v1/search", params={"q": "hedgehog"})
        assert len(seen) == 2                                            # a real answer is cached
        r = client.get("/v1/search", params={"q": "hedgehog", "fresh": "1"})
        assert r.json()["results"][0]["title"] == "Hog" and len(seen) == 3


async def test_mcp_tools_listed():
    mcp, _ = server.build(cfg())
    names = {t.name for t in await mcp.list_tools()}
    assert {"search", "fetch", "crawl", "map_site", "browse_open", "browse_act", "browse_snapshot",
            "browse_screenshot", "browse_close"} <= names


async def test_redirect_to_private_address_refused():
    """A backend that followed a redirect to a private address: refused, and no other lane asked."""
    calls = []

    def trawl_landed_inside(req):
        return httpx.Response(200, json={"url": "http://127.0.0.1:9377/health", "html": "{\"ok\":true}" * 50,
                                         "statusCode": 200, "tier": 1})
    routes = {("pia-crw", "/v1/scrape"): crw_blocked, ("pia-trawl", "/scrape"): trawl_landed_inside,
              ("nord-crw", "/v1/scrape"): crw_ok()}
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        f = Fetcher(cfg(allow_private_targets=False), c)
        with pytest.raises(TargetRefused, match="127.0.0.1"):
            await f.fetch("https://93.184.215.14/redirect")
    assert ("nord-crw", "/v1/scrape") not in calls


async def test_public_landing_passes():
    calls = []

    def trawl_landed_public(req):
        return httpx.Response(200, json={"url": "https://93.184.215.15/after", "html": "<p>" + "w " * 300 + "</p>",
                                         "statusCode": 200, "tier": 1})
    routes = {("pia-crw", "/v1/scrape"): crw_blocked, ("pia-trawl", "/scrape"): trawl_landed_public}
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        page = await Fetcher(cfg(allow_private_targets=False), c).fetch("https://93.184.215.14/redirect")
    assert page.ok and page.landed == "https://93.184.215.15/after"


def test_browse_snapshot_refuses_private_landing(tmp_path, monkeypatch):
    """A tab the browser was led to a private address: closed, its snapshot not returned."""
    calls = []
    routes = {
        ("camofox", "/tabs/t1/snapshot"): lambda r: httpx.Response(
            200, json={"url": "http://10.129.0.1/healthz", "snapshot": "- text: secret"}),
        ("camofox", "/tabs/t1"): lambda r: httpx.Response(200, json={}),
    }
    mcp, state = server.build(cfg(allow_private_targets=False))
    state.client = httpx.AsyncClient(transport=transport(routes, calls))
    import asyncio
    tool = asyncio.run(mcp.list_tools())
    assert any(t.name == "browse_snapshot" for t in tool)
    with pytest.raises(Exception) as err:
        asyncio.run(mcp.call_tool("browse_snapshot", {"tab_id": "t1"}))
    cause = err.value
    while cause.__cause__ is not None:
        cause = cause.__cause__
    assert isinstance(cause, TargetRefused) and "non-public" in str(cause)
    assert "non-public" in str(err.value)       # the MCP client reads the reason too
    assert ("camofox", "/tabs/t1") in calls     # the tab was closed


def test_camofox_key_sent_on_every_call(tmp_path):
    """camofox-browser runs with its API key required on every route."""
    (tmp_path / "key").write_text("cfx-key\n")
    seen = []

    def ok(r):
        seen.append((r.method, r.url.path, r.headers.get("authorization")))
        if r.url.path.endswith("/snapshot"):
            return httpx.Response(200, json={"url": "https://example.com/", "snapshot": "- button \"Hi\" [e1]"})
        if r.url.path.endswith("/screenshot"):
            return httpx.Response(200, content=b"\x89PNG")
        return httpx.Response(200, json={"tabId": "t1"})
    routes = {("camofox", p): ok for p in ("/tabs", "/tabs/t1/wait", "/tabs/t1/snapshot", "/tabs/t1/click",
                                            "/tabs/t1/screenshot", "/tabs/t1", "/tabs/t1/stats",
                                            "/tabs/t1/evaluate")}
    mcp, state = server.build(cfg(camofox_key_file=str(tmp_path / "key")))
    state.client = httpx.AsyncClient(transport=transport(routes, []))
    import asyncio
    for name, args in (("browse_open", {"url": "https://example.com/"}),
                       ("browse_act", {"tab_id": "t1", "action": "click", "ref": "e1"}),
                       ("browse_screenshot", {"tab_id": "t1"}), ("browse_close", {"tab_id": "t1"})):
        asyncio.run(mcp.call_tool(name, args))
    assert ("GET", "/tabs/t1/stats", "Bearer cfx-key") in seen and any(p.endswith("/evaluate") for _, p, _ in seen)
    assert {m for m, _, _ in seen} == {"GET", "POST", "DELETE"}
    assert all(auth == "Bearer cfx-key" for _, _, auth in seen), seen


# --- an empty page that reports success is a failure ---------------

from bilatu.backends import judge  # noqa: E402

EXAMPLE = ("# Example Domain\n\nThis domain is for use in illustrative examples in documents. You may "
           "use this domain in literature without prior coordination or asking for permission.\n\n"
           "[More information...](https://www.iana.org/domains/example)")
CF_CHALLENGE = ("<!DOCTYPE html><html><head><title>Just a moment...</title></head><body>"
                "<div id=\"challenge-body\"><noscript>Enable JavaScript and cookies to continue</noscript></div>"
                "<script>window._cf_chl_opt={cvId:'3'};</script></body></html>")
BEACON_PAGE = ("<!doctype html><html><head><title>A real article</title></head><body><article>"
               + "<p>Hedgehogs are spiny mammals of the subfamily Erinaceinae. </p>" * 40
               + "</article><script src=\"/cdn-cgi/challenge-platform/scripts/jsd/main.js\"></script></body></html>")


def test_judge():
    assert judge(200, "").startswith("empty page")
    assert judge(200, "   \n ").startswith("empty page")
    assert judge(200, "Loading...").startswith("empty page")
    assert judge(200, "[](https://x.example/very/long/link/that/is/not/text) ![](https://x.example/i.png)").startswith("empty page")
    assert "JavaScript" in judge(200, "# App\n\nYou need to enable JavaScript to run this app. " + "Menu Home About " * 3)
    assert judge(200, CF_CHALLENGE, raw_mode=True).startswith("challenge page")
    assert judge(200, "Just a moment...\n\nChecking your browser before accessing the site.").startswith("challenge page")
    assert judge(200, "Vercel Security Checkpoint\n\nWe're verifying your browser. " * 2).startswith("challenge page")
    assert judge(200, EXAMPLE) == ""                                        # short but real
    assert judge(200, BEACON_PAGE, raw_mode=True) == ""                     # a real page with the wall's beacon
    assert judge(200, RSS, raw_mode=True) == ""                             # a feed is content however short
    assert judge(200, '{"ok": true}', raw_mode=True) == ""
    assert judge(200, "User-agent: *", raw_mode=True) == ""
    assert judge(200, "short text", min_chars=5) == ""
    # Data is content however short, judged by its declared type or by parsing
    assert judge(200, '{"ip": "203.0.113.7"}') == ""                        # markdown mode, no type
    assert judge(200, "ip: 203.0.113.7", content_type="application/json; charset=utf-8") == ""
    assert judge(200, "<ok/>", content_type="application/xml") == ""
    assert judge(200, "Loading...", content_type="text/html; charset=utf-8").startswith("empty page")
    assert judge(200, "{not json").startswith("empty page")
    chrome_text = ('<html><head><meta name="color-scheme" content="light dark"></head><body>'
                   '<pre style="word-wrap: break-word; white-space: pre-wrap;">203.0.113.7</pre></body></html>')
    assert judge(200, "203.0.113.7", html=chrome_text) == ""                 # trawl: a browser's text view
    assert judge(200, chrome_text, raw_mode=True) == ""
    assert judge(200, "", html="<html><body><pre></pre></body></html>").startswith("empty page")


async def test_short_json_page_is_content():
    def fn(req):
        return httpx.Response(200, json={"success": True, "data": {
            "markdown": '{"ip": "203.0.113.7"}', "contentType": "application/json",
            "metadata": {"statusCode": 200, "renderedWith": "http"}}})
    calls = []
    async with httpx.AsyncClient(transport=transport({("pia-crw", "/v1/scrape"): fn}, calls)) as c:
        page = await Fetcher(cfg(), c).fetch("https://ip.example/json")
        assert page.ok and page.via.startswith("pia/crw") and page.content_type == "application/json"


def crw_md(md):
    def fn(req):
        return httpx.Response(200, json={"success": True, "data": {"markdown": md,
                                         "metadata": {"statusCode": 200, "renderedWith": "http"}}})
    return fn


def crw_raw(html):
    def fn(req):
        return httpx.Response(200, json={"success": True, "data": {"rawHtml": html,
                                         "metadata": {"statusCode": 200, "renderedWith": "http"}}})
    return fn


async def test_empty_page_tries_next_tool_and_is_not_cached():
    calls = []
    routes = {("pia-crw", "/v1/scrape"): crw_md("Loading..."), ("pia-trawl", "/scrape"): trawl_ok}
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        f = Fetcher(cfg(), c)
        page = await f.fetch("https://spa.example/app")
        assert page.ok and page.via.startswith("pia/trawl")
        assert page.tried[0].startswith("pia/crw: empty page (200")
        calls.clear()
        await f.fetch("https://spa.example/app")
        assert calls == []                                  # the good page is cached


async def test_challenge_with_200_goes_to_next_lane():
    calls = []
    routes = {("pia-crw", "/v1/scrape"): crw_raw(CF_CHALLENGE),
              ("pia-trawl", "/scrape"): lambda r: httpx.Response(200, json={"html": CF_CHALLENGE, "status": 200}),
              ("nord-crw", "/v1/scrape"): crw_raw(BEACON_PAGE)}
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        page = await Fetcher(cfg(), c).fetch("https://walled.example/story", raw=True)
    assert page.ok and page.via.startswith("nord/") and page.raw == BEACON_PAGE
    assert all(t.split(": ", 1)[1].startswith(("challenge page", "blocked")) for t in page.tried[:2]), page.tried


async def test_every_lane_empty_is_blocked_and_not_cached(tmp_path):
    calls = []
    routes = {(h, "/v1/scrape"): crw_md("") for h in ("pia-crw", "nord-crw")}
    routes.update({(h, "/scrape"): (lambda r: httpx.Response(200, json={"html": "<html><body> </body></html>",
                                                                          "status": 200})) for h in ("pia-trawl", "nord-trawl")})
    state = tmp_path / "state.json"
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        f = Fetcher(cfg(state_file=str(state)), c)
        page = await f.fetch("https://blank.example/")
        assert not page.ok and page.blocked and page.error.startswith("empty page") and len(page.tried) == 4
        assert not state.exists()                           # no lane is remembered for an empty page
        calls.clear()
        await f.fetch("https://blank.example/")
        assert len(calls) == 4                              # nothing was cached


def test_rest_fetch_empty_is_502(tmp_path, monkeypatch):
    routes = {(h, "/v1/scrape"): crw_md("Loading...") for h in ("pia-crw", "nord-crw")}
    routes.update({(h, "/scrape"): trawl_fail for h in ("pia-trawl", "nord-trawl")})
    with make_client(tmp_path, monkeypatch, routes, tokens=False) as client:
        r = client.get("/v1/fetch", params={"url": "https://spa.example/"})
    assert r.status_code == 502 and r.json()["tried"][0].startswith("pia/crw: empty page")
    # Every lane refused, but the browser fallback was unreachable (no camofox route here): that
    # last chance was Bilatu's side, so the answer is not "the site blocked you".
    assert not r.json()["blocked"] and r.json()["reason"] == "backend_unavailable" and r.json()["retryable"]


async def test_fetch_deadline_stops_the_ladder():
    """A lane that never answers: the fetch stops at fetch_deadline with a refusal that says so,
    and the site's turn is free again afterwards (g2.com hung for 240 s)."""
    import asyncio

    class Slow(httpx.AsyncBaseTransport):
        def __init__(self):
            self.calls = []

        async def handle_async_request(self, request):
            self.calls.append(request.url.host)
            if request.url.host == "pia-crw":
                return httpx.Response(200, json={"success": True, "data": {
                    "markdown": "Loading...", "metadata": {"statusCode": 200}}})
            await asyncio.sleep(30)
            raise AssertionError("not reached")

    t = Slow()
    async with httpx.AsyncClient(transport=t) as c:
        f = Fetcher(cfg(fetch_deadline=0.3), c)
        page = await f.fetch("https://slow.example/")
        assert not page.ok and page.error == "ran out of time after 0.3 s"
        assert page.tried[0].startswith("pia/crw: empty page") and page.tried[-1].startswith("pia/trawl: out of time")
        # The site's turn was released: a second fetch starts at once and also ends on time.
        started = asyncio.get_running_loop().time()
        await f.fetch("https://slow.example/other")
        assert asyncio.get_running_loop().time() - started < 1.0


async def test_fetch_deadline_counts_the_wait_for_the_site():
    f = Fetcher(cfg(fetch_deadline=0.2), None)
    turn = await f.pacer("busy.example")          # another request holds the site's turn
    page = await f.fetch("https://busy.example/")
    assert page.tried == ["waiting for another request to busy.example: out of time (0.2 s for the whole fetch)"]
    async with turn:
        pass
    # A deadline that fires during the interval sleep gives the turn back.
    f2 = Fetcher(cfg(per_domain_interval=5, fetch_deadline=0.2), None)
    import time
    f2.pacer._last["paced.example"] = time.monotonic()
    await f2.fetch("https://paced.example/")
    assert not f2.pacer._locks["paced.example"].locked()


async def test_mcp_fetch_excerpt(monkeypatch):
    from bilatu.backends import Page
    mcp, state = server.build(cfg(max_chars=180))
    page = Page("https://example.org", markdown="Intro\n\n## First\n" + "text " * 90 +
                "\n\n## Quartz\nAnswer\n\n## Last\nLast.", title="Guide")

    async def read(url, fresh=False):
        return page

    monkeypatch.setattr(state.fetcher, "fetch", read)
    args = {"url": page.url}
    plain = json.loads((await mcp.call_tool("fetch", args)).content[0].text)
    assert plain == {"url": page.url, "ok": True, "via": "", "status": 0,
                     "markdown": server._clip(page.markdown, 180), "next_offset": 180}
    focused = json.loads((await mcp.call_tool("fetch", dict(args, query="quartz", max_chars=140))).content[0].text)
    assert focused["title"] == "Guide" and focused["excerpt"]["mode"] == "query"
    assert "Answer" in focused["markdown"] and len(focused["markdown"]) <= 140


def test_rest_fetch_excerpt(tmp_path, monkeypatch):
    md = "Intro\n\n## First\n" + "text " * 90 + "\n\n## Quartz\nAnswer\n\n## Last\nLast."
    url = "https://example.org"
    with make_client(tmp_path, monkeypatch, {("pia-crw", "/v1/scrape"): crw_ok(md)}, tokens=False) as client:
        plain = client.get("/v1/fetch", params={"url": url}).json()
        assert plain == {"url": url, "ok": True, "status": 200, "via": "pia/crw/http", "markdown": md}
        focused = client.get("/v1/fetch", params={"url": url, "query": "quartz", "max_chars": 140}).json()
        assert focused["excerpt"]["mode"] == "query" and "Answer" in focused["markdown"]
        for bad in ("abc", "-2", "2.5"):
            assert client.get("/v1/fetch", params={"url": url, "max_chars": bad}).status_code == 400


def test_altcha_captcha_is_a_refusal():
    """A search engine's ALTCHA wall, as crw's Camoucat read it through a VPN exit."""
    md = ("# Captcha\n\n[![Mojeek](/logos/logo_cc.svg)](https://www.mojeek.com/)\n\n# Verification required\n\n"
          "Please complete the challenge to continue.\n\nI'm not a robot\n\n[](https://altcha.org)\n\n"
          "Protected by [ALTCHA](https://altcha.org/)\n\nWaiting for verification.")
    assert judge(200, md) != ""
    assert looks_blocked(200, md)


def test_browse_contexts_are_per_token(tmp_path, monkeypatch):
    """camofox keeps cookies and sign-ins per user id: two tokens must never share one."""
    from starlette.testclient import TestClient
    users = []

    def tabs(r):
        users.append(json.loads(r.content)["userId"])
        return httpx.Response(200, json={"tabId": "t1"})
    routes = {("camofox", "/tabs"): tabs, ("camofox", "/tabs/t1/wait"): lambda r: httpx.Response(200, json={}),
              ("camofox", "/tabs/t1/snapshot"): lambda r: httpx.Response(
                  200, json={"url": "https://93.184.215.14/", "snapshot": "- text: hi"})}
    tok = tmp_path / "tokens"
    tok.write_text("a:tok-a-123\nb:tok-b-456\n")
    real = httpx.AsyncClient
    monkeypatch.setattr(server.httpx, "AsyncClient",
                        lambda **kw: real(transport=transport(routes, []), **{k: v for k, v in kw.items() if k != "transport"}))
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "browse_open", "arguments": {"url": "https://93.184.215.14/"}}}
    with TestClient(server.asgi_app(cfg(tokens_file=str(tok), allow_private_targets=False))) as c:
        for token in ("tok-a-123", "tok-b-456", "tok-a-123"):
            r = c.post("/mcp", json=call, headers={"Authorization": f"Bearer {token}",
                                                   "Accept": "application/json, text/event-stream"})
            assert r.status_code == 200 and not r.json()["result"].get("isError"), r.text
    assert len(users) == 3 and users[0] == users[2] != users[1]
    assert all(u.startswith("bilatu-") and "tok-" not in u for u in users)


@pytest.mark.parametrize("content", ["miniflux:\n", "miniflux:   \n", ":tok-123\n", "miniflux tok-123\n",
                                     "a:tok-1\nb:tok-1\n", "# only a comment\n"])
def test_tokens_file_fails_closed(tmp_path, content):
    """A token file that would let a request with no token in (an empty token matches the empty
    token_from() of a request without Authorization) stops the server from starting."""
    tok = tmp_path / "tokens"
    tok.write_text("good:tok-123\n" + content if "only a comment" not in content else content)
    with pytest.raises(ValueError) as err:
        server.asgi_app(cfg(tokens_file=str(tok)))
    assert "tok-1" not in str(err.value)   # errors name the line, never the secret


def test_no_token_never_authenticates(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch, {}) as client:
        for headers in ({}, {"Authorization": "Bearer "}, {"Authorization": "Basic " + base64.b64encode(b"x:").decode()}):
            assert client.get("/v1/search", params={"q": "x"}, headers=headers).status_code == 401
            assert client.get("/search", params={"q": "x"}, headers=headers).status_code == 401
            assert client.post("/search", json={"query": "x"}, headers=headers).status_code == 401
    state = server.State(cfg(tokens_file=str(tmp_path / "tokens")))
    assert state.authorized("") is None


@pytest.mark.parametrize("field", ["proxy_password_file", "trawl_proxy_file"])
def test_empty_proxy_secret_fails_closed(tmp_path, field):
    """An empty proxy secret would send a lane's requests without its proxy (or its login):
    refused at load, and on use if the file empties later."""
    from bilatu.config import load
    secret = tmp_path / "secret"
    secret.write_text("\n")
    proxy = 'proxy = "socks5h://exit:1080"\n' if field == "proxy_password_file" else ""
    conf = tmp_path / "bilatu.toml"
    conf.write_text(f'[[lanes]]\nname = "vpn"\ntrawl = "http://trawl:3000"\n{proxy}{field} = "{secret}"\n')
    with pytest.raises(ValueError, match="empty"):
        load(conf)
    secret.write_text("s3cret\n" if field == "proxy_password_file" else "http://u:s3cret@exit:8888\n")
    lane = load(conf).lanes[0]
    assert "s3cret" in lane.trawl_proxy("example.org")
    secret.write_text("")
    with pytest.raises(ValueError, match="empty"):
        lane.trawl_proxy("example.org")


def test_empty_camofox_key_fails_closed(tmp_path):
    from bilatu.config import load
    key = tmp_path / "key"
    key.write_text("  \n")
    conf = tmp_path / "bilatu.toml"
    conf.write_text(f'camofox = "http://camofox:9377"\ncamofox_key_file = "{key}"\n'
                    '[[lanes]]\nname = "a"\ncrw = "http://crw:3000"\n')
    with pytest.raises(ValueError, match="camofox_key_file is empty"):
        load(conf)


async def test_backslash_host_refused():
    # Python reads the host of http://127.0.0.1\@93.184.215.14/ as 93.184.215.14 (public); a WHATWG
    # parser (crw, trawl, the browser) reads 127.0.0.1. Such a URL must never reach a backend.
    for url in ("http://127.0.0.1\\@93.184.215.14/", "http://10.0.0.5\\\\@93.184.215.14/x",
                "https://169.254.169.254\\.93.184.215.14/"):
        with pytest.raises(TargetRefused, match="backslash"):
            await check_target(url, allow_private=False)
    # A backslash in the path or query names no host: still fetched.
    assert await check_target("http://93.184.215.14/a\\b?c=\\", allow_private=False)


async def test_backslash_host_never_reaches_a_backend():
    calls = []
    routes = {(h, "/v1/scrape"): crw_ok() for h in ("pia-crw", "nord-crw")}
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        with pytest.raises(TargetRefused):
            await Fetcher(cfg(allow_private_targets=False), c).fetch("http://127.0.0.1\\@93.184.215.14/")
    assert calls == []


async def test_malformed_url_is_refused_not_an_error():
    for url in ("http://[bad/", "http://[::1]@example.com/", "http://example.com:99999/", "http://example.com:x/"):
        with pytest.raises(TargetRefused, match="not a valid URL"):
            await check_target(url, allow_private=False)


def test_rest_malformed_url_is_400(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch, {}, tokens=False) as client:
        r = client.get("/v1/fetch", params={"url": "http://[bad/"})
    assert r.status_code == 400


def test_firecrawl_scrape_malformed_url_is_400(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch, {}, tokens=False) as client:
        r = client.post("/v2/scrape", json={"url": "http://[bad/"})
    assert r.status_code == 400
def test_must_contain_never_checks_a_long_phrase_by_its_start():
    from bilatu import views
    row, = views.must_contain("x" * 200, ["x" * 200 + "NOTPRESENT"], partial=False)
    assert row["status"] == "unverified" and row["count"] == 0 and "longer than 200" in row["why"]
    row, = views.must_contain("x" * 200, ["x" * 200], partial=False)
    assert row["status"] == "found"


@pytest.mark.parametrize("answer", [
    lambda req: httpx.Response(500, json={"error": "boom"}),
    lambda req: httpx.Response(200, json=["not", "an", "object"]),
    lambda req: httpx.Response(200, text="not json"),
])
async def test_crawl_job_cancels_crws_job_when_polling_fails(answer):
    from bilatu.backends import Crw
    seen = []

    def handle(req):
        seen.append((req.method, req.url.path))
        if req.method == "POST":
            return httpx.Response(200, json={"success": True, "id": "j1"})
        if req.method == "DELETE":
            return httpx.Response(200, json={"success": True})
        return answer(req)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as c:
        with pytest.raises(Exception):
            await Crw("http://crw", c).crawl_job("https://docs.example/", 5, 1)
    assert ("DELETE", "/v1/crawl/j1") in seen
@pytest.mark.parametrize("status,body", [(404, ""), (410, "410 Gone"), (404, "# Not Found")])
async def test_a_missing_page_is_gone_not_blocked(status, body):
    crw = lambda req: httpx.Response(200, json={"success": True, "data": {"markdown": body,
                                                                          "metadata": {"statusCode": status}}})
    trawl = lambda req: httpx.Response(200, json={"html": body, "status": status, "tier": 1})
    routes = {(h, "/v1/scrape"): crw for h in ("pia-crw", "nord-crw")}
    routes.update({(h, "/scrape"): trawl for h in ("pia-trawl", "nord-trawl")})
    calls = []
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        page = await Fetcher(cfg(), c).fetch("https://shop.example/old")
    assert not page.ok and not page.blocked and page.reason == "gone" and page.status == status
    assert "the page is gone" in page.error
    assert not any(host == "camofox" for host, _ in calls)          # no browser for a missing page


async def test_a_404_app_shell_still_goes_to_the_browser():
    shell = "<html><body><noscript>You need to enable JavaScript to run this app.</noscript></body></html>"
    crw = lambda req: httpx.Response(200, json={"success": True, "data": {
        "markdown": "You need to enable JavaScript to run this app.", "rawHtml": shell, "metadata": {"statusCode": 404}}})
    routes = {(h, "/v1/scrape"): crw for h in ("pia-crw", "nord-crw")}
    async with httpx.AsyncClient(transport=transport(routes, [])) as c:
        page = await Fetcher(cfg(), c).fetch("https://spa.example/route")
    assert page.reason != "gone"


def test_firecrawl_markdown_scrape_keeps_crws_description_and_language(tmp_path, monkeypatch):
    md = "# Hedgehogs\n\n" + "Hedgehogs eat beetles and caterpillars. " * 20
    crw = lambda req: httpx.Response(200, json={"success": True, "data": {"markdown": md, "metadata": {
        "statusCode": 200, "title": "Hedgehogs", "description": "What hedgehogs eat", "language": "en"}}})
    with make_client(tmp_path, monkeypatch, {("pia-crw", "/v1/scrape"): crw}, tokens=False) as client:
        meta = client.post("/v2/scrape", json={"url": "https://e.example/h"}).json()["data"]["metadata"]
    assert meta["description"] == "What hedgehogs eat" and meta["language"] == "en"


def _crw_gone(status):
    return lambda req: httpx.Response(200, json={"success": True, "data": {"markdown": "",
                                                                           "metadata": {"statusCode": status}}})


def _trawl_proxy_failed(req):
    # trawl 1.13.0 through a lane proxy reads a bare 404 or 410 as a proxy failure, with no status of the site's.
    return httpx.Response(500, json={"error": "proxy-connection-failed", "timings": []})


@pytest.mark.parametrize("status", [404, 410])
async def test_gone_ends_the_lane_walk(status):
    routes = {(h, "/v1/scrape"): _crw_gone(status) for h in ("pia-crw", "nord-crw")}
    routes.update({(h, "/scrape"): _trawl_proxy_failed for h in ("pia-trawl", "nord-trawl")})
    calls = []
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        page = await Fetcher(cfg(ladder="crw-first"), c).fetch("https://httpbin.example/status")
    assert page.reason == "gone" and page.status == status and not page.blocked
    assert calls == [("pia-crw", "/v1/scrape")]                  # no other exit asked


@pytest.mark.parametrize("status", [404, 410])
async def test_gone_outranks_an_earlier_lane_error(status):
    # A proxied trawl that goes first fails in its own way; the site's answer from the next lane wins.
    lanes = (Lane("pia", "", "http://pia-trawl"), Lane("nord", "http://nord-crw", "http://nord-trawl"))
    routes = {("nord-crw", "/v1/scrape"): _crw_gone(status),
              ("pia-trawl", "/scrape"): _trawl_proxy_failed, ("nord-trawl", "/scrape"): _trawl_proxy_failed}
    calls = []
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        page = await Fetcher(cfg(lanes=lanes), c).fetch("https://httpbin.example/status")
    assert page.reason == "gone" and page.status == status and "the page is gone" in page.error
    assert ("nord-trawl", "/scrape") not in calls and not any(h == "camofox" for h, _ in calls)
    assert any("proxy-connection-failed" in step for step in page.tried)


async def test_a_failed_trawl_scrape_reports_no_status_of_its_own():
    from bilatu.backends import Trawl
    async with httpx.AsyncClient(transport=httpx.MockTransport(_trawl_proxy_failed)) as c:
        page = await Trawl("http://trawl", c).scrape("https://httpbin.example/status/404", proxy="http://exit:8888")
    assert not page.ok and page.status == 0 and page.reason == "failed" and "proxy-connection-failed" in page.error


async def test_crws_own_404_is_not_the_page_being_gone():
    from bilatu.backends import Crw
    route = lambda req: httpx.Response(404, json={"error": "no route"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(route)) as c:
        page = await Crw("http://crw", c).scrape("https://example.org/a")
    assert page.status == 0 and page.error
