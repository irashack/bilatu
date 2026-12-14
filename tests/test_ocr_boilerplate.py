"""Scanned PDFs read with OCR (not "blocked"), and cookie banners, CSS and app shells that count as
failures and go to a rendering tool."""
import base64
import json
import os
import stat
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

from bilatu import boilerplate, ocr, server
from bilatu.backends import judge, snapshot_markdown
from bilatu.fetcher import Fetcher
from test_bilatu import cfg, transport

FIX = Path(__file__).parent / "fixtures"
OKTA_SHELL = (FIX / "okta-lightpanda.md").read_text()      # crw/lightpanda's answer, 2026-12-08
OKTA_SNAPSHOT = (FIX / "okta-snapshot.txt").read_text()    # camofox-browser's snapshot of the same page
ONETRUST_CSS = (FIX / "onetrust-css.md").read_text()
SCAN = (Path(__file__).parent.parent / "src" / "bilatu" / "data" / "ocr-check.pdf").read_bytes()
ARTICLE = ("# Okta Launches In-Line Detection of Known Phishing Infrastructure\n\n"
           + "Sign-in requests from malicious infrastructure will be blocked at the point of authentication. " * 20)
OKTA = ("https://support.okta.com/help/s/article/okta-launches-in-line-detection-of-known-phishing-infrastructure"
        "?language=en_US")
DOJ = "https://www.justice.gov/opa/media/1475421/dl?inline"


# --- boilerplate ---------------------------------------------------------------------------------

def test_okta_shell_and_cookie_panel_is_not_content():
    why = judge(200, OKTA_SHELL)
    assert why and ("app shell" in why or "boilerplate" in why)
    left = boilerplate.strip(OKTA_SHELL)
    assert "Privacy Preference Center" not in left and "Strictly Necessary Cookies" not in left
    assert "Powered by Onetrust" not in left and "Confirm My Choices" not in left
    assert "Knowledge Base" in left                      # the page's own chrome stays


def test_css_dump_is_boilerplate_and_stripped():
    why = judge(200, ONETRUST_CSS)
    assert why.startswith("boilerplate page") and "CSS" in why
    assert "{" not in boilerplate.strip(ONETRUST_CSS)


def test_cookie_banner_is_stripped_from_a_real_article():
    md = ARTICLE + "\n\n" + OKTA_SHELL[OKTA_SHELL.index("We use cookies"):]
    assert judge(200, md) == ""
    out = boilerplate.strip(md)
    assert out.startswith("# Okta Launches") and "Privacy Preference Center" not in out
    assert "Cookies Details" not in out and "Select All Vendors" not in out


def test_articles_about_cookies_and_css_are_left_alone():
    recipe = ("# Chocolate chip cookies\n\n" + "Cream the butter and sugar, then fold in the chips. " * 30
              + "\n\nThese cookies keep for a week. Our privacy policy is linked below.\n")
    assert judge(200, recipe) == "" and boilerplate.strip(recipe) == recipe
    css = ("# Centering a div\n\n" + "Flexbox makes this short. " * 40
           + "\n\n```css\n.box{display:flex;align-items:center}\n```\n")
    assert judge(200, css) == "" and boilerplate.strip(css) == css


def test_snapshot_markdown_reads_the_article():
    md = snapshot_markdown(OKTA_SNAPSHOT)
    assert md.startswith("# Okta Launches In-Line Detection of Known Phishing Infrastructure")
    assert "## Frequently Asked Questions" in md and "### What is IoC protection" in md
    assert "[e" not in md and "/url:" not in md and "Log in" not in md
    assert judge(200, md) == ""


# --- the rendered fallbacks ----------------------------------------------------------------------

def crw_answer(md, renderer="lightpanda"):
    return {"success": True, "data": {"markdown": md, "metadata": {"statusCode": 200, "renderedWith": renderer}}}


def camofox_routes(snapshot=OKTA_SNAPSHOT, url=OKTA, evaluate=None):
    def snap(req):
        return httpx.Response(200, json={"snapshot": snapshot, "url": url})
    routes = {("camofox", "/tabs"): lambda r: httpx.Response(200, json={"tabId": "t1"}),
              ("camofox", "/tabs/t1/wait"): lambda r: httpx.Response(200, json={}),
              ("camofox", "/tabs/t1/snapshot"): snap,
              ("camofox", "/tabs/t1"): lambda r: httpx.Response(200, json={})}
    if evaluate:
        routes[("camofox", "/tabs/t1/evaluate")] = evaluate
    return routes


async def test_app_shell_is_retried_in_camoufox_on_the_same_lane():
    bodies, calls = [], []

    def crw(req):
        body = json.loads(req.content)
        bodies.append(body)
        if body.get("renderer") == "camoufox":
            return httpx.Response(200, json=crw_answer(ARTICLE, "camoufox"))
        return httpx.Response(200, json=crw_answer(OKTA_SHELL))
    routes = {("pia-crw", "/v1/scrape"): crw}
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        page = await Fetcher(cfg(), c).fetch(OKTA)
    assert page.ok and page.via == "pia/crw/camoufox" and page.markdown.startswith("# Okta Launches")
    assert bodies[1]["renderer"] == "camoufox" and bodies[1]["waitFor"] == 5000
    assert [t.split(":")[0] for t in page.tried] == ["pia/crw", "pia/render"]
    assert "app shell" in page.tried[0] or "boilerplate" in page.tried[0]


async def test_every_tool_gets_the_shell_then_camofox_reads_the_page():
    calls = []
    shell = lambda req: httpx.Response(200, json=crw_answer(OKTA_SHELL))
    trawl = lambda req: httpx.Response(200, json={"html": "<html><body>" + ONETRUST_CSS + "</body></html>",
                                                  "status": 200, "tier": 4})
    routes = {("pia-crw", "/v1/scrape"): shell, ("nord-crw", "/v1/scrape"): shell,
              ("pia-trawl", "/scrape"): trawl, ("nord-trawl", "/scrape"): trawl, **camofox_routes()}
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        f = Fetcher(cfg(ladder="crw-first"), c)
        page = await f.fetch(OKTA)
        assert page.ok and page.via == "camofox/browser" and page.note == "rendered in the browser"
        assert page.title == "Okta Launches In-Line Detection of Known Phishing Infrastructure"
        assert "Frequently Asked Questions" in page.markdown
        assert [t.split(":")[0] for t in page.tried] == [
            "pia/crw", "pia/render", "nord/crw", "nord/render", "pia/trawl", "nord/trawl", "camofox/browser"]
        assert ("camofox", "/tabs/t1") in calls              # the tab was closed
        calls.clear()
        assert (await f.fetch(OKTA)).ok and calls == []      # and the answer cached


async def test_lane_without_a_browser_is_not_retried():
    calls = []
    routes = {("pia-crw", "/v1/scrape"): lambda req: httpx.Response(200, json=crw_answer(OKTA_SHELL))}
    from bilatu.config import Lane
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        page = await Fetcher(cfg(lanes=(Lane("pia", "http://pia-crw", render=False),), camofox=None), c).fetch(OKTA)
    assert not page.ok and page.reason == "needs_render" and page.blocked
    assert [t.split(":")[0] for t in page.tried] == ["pia/crw"]


# --- scanned PDFs --------------------------------------------------------------------------------

def crw_scanned(req):
    return httpx.Response(200, json={
        "success": False, "error": "pdf_scanned: document has no embedded text layer; OCR is not supported, "
                                   "try a text PDF", "data": {"metadata": {"statusCode": 200}}})


def pdf_evaluate(data=SCAN, chunk=None):
    """camofox-browser's evaluate route answering Bilatu's PDF expressions."""
    b64 = base64.b64encode(data).decode()

    def fn(req):
        expr = json.loads(req.content)["expression"]
        if expr.startswith("(async"):
            assert "PDFViewerApplication" in expr and "25000000" in expr
            return httpx.Response(200, json={"ok": True, "result": {"length": len(b64), "url": DOJ}})
        if expr.startswith("window.__bilatuPdf.slice("):
            a, b = (int(x) for x in expr[len("window.__bilatuPdf.slice("):-1].split(", "))
            return httpx.Response(200, json={"ok": True, "result": b64[a:b]})
        return httpx.Response(200, json={"ok": True, "result": True})
    return fn


@pytest.fixture
def fake_ocr(tmp_path, monkeypatch):
    """pdfinfo, pdftoppm and tesseract stand-ins on PATH (CI's test job runs the real ones too)."""
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    scripts = {
        "pdfinfo": 'head -c 5 "$1" | grep -q %PDF- || { echo "not a pdf" >&2; exit 1; }; echo "Pages:          2"',
        "pdftoppm": 'for a; do last=$a; done; echo png > "$last.png"',
        "tesseract": 'case "$1" in *p1.png) echo "MEMORANDUM FOR ALL AGENTS";; *) echo "Page two";; esac',
    }
    for name, body in scripts.items():
        p = bin_ / name
        p.write_text("#!/bin/sh\n" + body + "\n")
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    return bin_


async def test_scanned_pdf_is_ocrd_not_blocked(fake_ocr):
    calls = []
    routes = {("pia-crw", "/v1/scrape"): crw_scanned, ("nord-crw", "/v1/scrape"): crw_scanned,
              **camofox_routes(snapshot="- region \"Page 1\"", url=DOJ, evaluate=pdf_evaluate())}
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        page = await Fetcher(cfg(ladder="crw-first"), c).fetch(DOJ)
    assert page.ok and not page.blocked and page.via == "camofox/ocr"
    assert page.note == "no text layer, OCR'd (2 of 2 pages)"
    assert "## Page 1\n\nMEMORANDUM FOR ALL AGENTS" in page.markdown and "## Page 2" in page.markdown
    # No trawl and no second crw: every exit downloads the same page images.
    assert not any(host.endswith("trawl") for host, _ in calls)
    assert [t.split(":")[0] for t in page.tried] == ["pia/crw", "ocr"]


async def test_large_pdf_is_read_in_chunks(fake_ocr, monkeypatch):
    from bilatu import backends
    monkeypatch.setattr(backends, "PDF_CHUNK", 1000)
    reads = []
    inner = pdf_evaluate()

    def evaluate(req):
        reads.append(json.loads(req.content)["expression"][:30])
        return inner(req)
    routes = {("pia-crw", "/v1/scrape"): crw_scanned,
              **camofox_routes(snapshot="", url=DOJ, evaluate=evaluate)}
    async with httpx.AsyncClient(transport=transport(routes, [])) as c:
        page = await Fetcher(cfg(), c).fetch(DOJ)
    assert page.ok
    assert sum(r.startswith("window.__bilatuPdf.slice") for r in reads) == -(-len(base64.b64encode(SCAN)) // 1000)


async def test_scanned_pdf_without_ocr_says_so_and_is_not_blocked(monkeypatch):
    routes = {("pia-crw", "/v1/scrape"): crw_scanned}
    async with httpx.AsyncClient(transport=transport(routes, [])) as c:
        page = await Fetcher(cfg(ocr=False), c).fetch(DOJ)
    assert not page.ok and not page.blocked and page.reason == "pdf_scanned"
    assert page.error == "scanned PDF with no text layer; OCR is off"


async def test_scanned_pdf_the_browser_cannot_download(fake_ocr):
    bad = lambda req: httpx.Response(200, json={"ok": True, "result": {"error": "the PDF answered 403"}})
    calls = []
    routes = {("pia-crw", "/v1/scrape"): crw_scanned, **camofox_routes(snapshot="", url=DOJ, evaluate=bad)}
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        page = await Fetcher(cfg(), c).fetch(DOJ)
    assert not page.ok and not page.blocked and page.reason == "pdf_scanned"
    assert "403" in page.error and ("camofox", "/tabs/t1") in calls     # the tab was closed


def test_rest_and_mcp_report_the_scan(tmp_path, monkeypatch, fake_ocr):
    routes = {("pia-crw", "/v1/scrape"): crw_scanned, ("nord-crw", "/v1/scrape"): crw_scanned,
              **camofox_routes(snapshot="", url=DOJ, evaluate=pdf_evaluate())}
    real = httpx.AsyncClient
    monkeypatch.setattr(server.httpx, "AsyncClient", lambda **kw: real(transport=transport(routes, []), **kw))
    app = server.asgi_app(cfg())
    with TestClient(app) as client:
        r = client.get("/v1/fetch", params={"url": DOJ})
    body = r.json()
    assert r.status_code == 200 and body["ok"] and body["note"].startswith("no text layer, OCR'd")
    assert body["via"] == "camofox/ocr" and "MEMORANDUM" in body["markdown"]


def test_rest_reports_pdf_scanned_reason(monkeypatch):
    routes = {("pia-crw", "/v1/scrape"): crw_scanned, ("nord-crw", "/v1/scrape"): crw_scanned}
    real = httpx.AsyncClient
    monkeypatch.setattr(server.httpx, "AsyncClient", lambda **kw: real(transport=transport(routes, []), **kw))
    with TestClient(server.asgi_app(cfg(ocr=False))) as client:
        body = client.get("/v1/fetch", params={"url": DOJ}).json()
    assert body["ok"] is False and body["blocked"] is False and body["reason"] == "pdf_scanned"


# --- OCR bounds ----------------------------------------------------------------------------------

async def test_ocr_stops_at_the_page_cap(fake_ocr):
    text, done, total = await ocr.ocr_pdf(SCAN, max_pages=1, timeout=20)
    assert (done, total) == (1, 2) and text.rstrip().endswith("[OCR stopped after page 1 of 2]")


async def test_ocr_stops_at_the_time_cap(fake_ocr):
    (fake_ocr / "tesseract").write_text("#!/bin/sh\nexec sleep 30\n")
    with pytest.raises(ocr.OcrError, match="ran out of time"):
        await ocr.ocr_pdf(SCAN, timeout=2)


async def test_ocr_refuses_what_is_not_a_pdf(fake_ocr):
    with pytest.raises(ocr.OcrError, match="not a PDF"):
        await ocr.ocr_pdf(b"<html>no</html>")


@pytest.mark.skipif(bool(ocr.available()), reason="poppler and tesseract are not installed")
async def test_real_ocr_reads_the_bundled_scan():
    text, done, total = await ocr.ocr_pdf(SCAN, timeout=60)
    words = " ".join(text.lower().split())
    assert (done, total) == (2, 2)
    assert "memorandum for all agents" in words and "five dozen liquor jugs" in words


# --- from the GPT and Gemini review --------------------------------------------------------------

import asyncio
import time

from bilatu.backends import Camofox
from bilatu.guard import TargetRefused


def test_short_javascript_shell_goes_to_a_browser():
    assert "needs JavaScript" in judge(200, "You need to enable JavaScript to run this app.")


def test_short_complete_answer_survives_a_long_consent_panel():
    answer = "# Reset your password\n\n" + "Open Settings, choose Security, then select Reset password. " * 9
    md = answer + "\n\n" + OKTA_SHELL[OKTA_SHELL.index("We use cookies"):]
    assert judge(200, md) == ""
    assert boilerplate.strip(md).startswith("# Reset your password")


def test_a_cookie_policy_page_is_not_a_banner():
    policy = ("# Cookie Policy\n\nWe use cookies to run this site. This cookie policy explains each one.\n\n"
              + "\n".join(f"## Cookie {i}\n\nThis cookie stores your consent preference for {i} days. "
                           "Advertising partners never read it; opt-out is in your browser." for i in range(30))
              + "\n\nCookie list last reviewed in 2026. Cookies details are on request.\n")
    assert judge(200, policy) == "" and boilerplate.strip(policy) == policy


def test_css_tutorial_keeps_its_fenced_examples():
    css = "\n".join(f".card-{i}{{display:grid;gap:{i}px;padding:{i}px}}" for i in range(80))
    md = "# Grid cards\n\nEighty card variants, one rule each:\n\n```css\n" + css + "\n```\n"
    assert boilerplate.strip(md) == md and judge(200, md) == ""


async def test_json_is_never_stripped():
    body = json.dumps({"items": [{"a": i, "b": {"c": "x: y"}} for i in range(50)]})
    routes = {("pia-crw", "/v1/scrape"): lambda req: httpx.Response(200, json={
        "success": True, "data": {"markdown": body, "contentType": "application/json",
                                  "metadata": {"statusCode": 200, "renderedWith": "http"}}})}
    async with httpx.AsyncClient(transport=transport(routes, [])) as c:
        page = await Fetcher(cfg(), c).fetch("https://api.example.org/items")
    assert page.ok and page.markdown == body


@pytest.mark.parametrize("text", [
    ("a" * 50 + "{" + "w" * 3000 + " ") * 20,                     # braces with no declaration
    "```\n" + "\n" * 60 + "code\n",                              # blank lines in a fence
    "\n".join(["cookie settings here", "article text " * 5, "accept all", "reject all"] * 2000),
])
def test_boilerplate_scans_stay_fast(text):
    started = time.monotonic()
    judge(200, text)
    boilerplate.strip(text)
    assert time.monotonic() - started < 5


async def test_automatic_browser_fetches_get_their_own_context():
    users, deleted = [], []

    def tabs(req):
        users.append(json.loads(req.content)["userId"])
        return httpx.Response(200, json={"tabId": "t1"})

    def sessions(req):
        deleted.append(req.url.path)
        return httpx.Response(200, json={"ok": True})
    shell = lambda req: httpx.Response(200, json=crw_answer(OKTA_SHELL))
    routes = {("pia-crw", "/v1/scrape"): shell, ("nord-crw", "/v1/scrape"): shell,
              **camofox_routes(), ("camofox", "/tabs"): tabs}

    def handle(request):
        if request.url.path.startswith("/sessions/"):
            return sessions(request)
        fn = routes.get((request.url.host, request.url.path))
        return fn(request) if fn else httpx.Response(404, json={})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as c:
        f = Fetcher(cfg(), c)
        await f.fetch(OKTA)
        await f.fetch(OKTA + "&x=1")
    assert len(users) == 2 and users[0] != users[1] and all(u.startswith("bilatu-auto-") for u in users)
    assert deleted == [f"/sessions/{u}" for u in users]


async def test_a_cancelled_open_closes_its_tab():
    closed = []

    async def handle(request):
        if request.method == "DELETE":
            closed.append(request.url.path)
            return httpx.Response(200, json={})
        if request.url.path == "/tabs":
            return httpx.Response(200, json={"tabId": "t9"})
        await asyncio.sleep(10)                                   # the readiness wait
        return httpx.Response(200, json={})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as c:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(Camofox("http://camofox", c, user="u").open("https://x.org", "s"), 0.5)
    assert closed == ["/tabs/t9"]


async def test_snapshot_pages_are_joined():
    pages = {0: {"snapshot": "- heading \"One\" [level=1]", "url": OKTA, "hasMore": True, "nextOffset": 5},
             5: {"snapshot": "- paragraph: two", "url": OKTA, "hasMore": False}}
    handler = lambda req: httpx.Response(200, json=pages[int(req.url.params["offset"])])
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        text, url, complete = await Camofox("http://camofox", c).snapshot_all("t1")
    assert "One" in text and "two" in text and url == OKTA and complete


async def test_firefox_error_page_is_not_cached_as_the_site():
    shell = lambda req: httpx.Response(200, json=crw_answer(OKTA_SHELL))
    routes = {("pia-crw", "/v1/scrape"): shell, ("nord-crw", "/v1/scrape"): shell,
              **camofox_routes(snapshot="- heading \"Hmm. We're having trouble finding that site.\" [level=1]\n"
                                        + "- paragraph: " + "Try again later. " * 30,
                               url="about:neterror?e=dnsNotFound")}
    async with httpx.AsyncClient(transport=transport(routes, [])) as c:
        page = await Fetcher(cfg(), c).fetch(OKTA)
    assert not page.ok and "camofox/browser: the browser could not load it (about:neterror)" in page.tried


async def test_a_pdf_size_the_page_made_up_is_refused(fake_ocr):
    lie = lambda req: httpx.Response(200, json={"ok": True, "result": {"length": 10 ** 9, "url": DOJ}})
    routes = {("pia-crw", "/v1/scrape"): crw_scanned, **camofox_routes(snapshot="", url=DOJ, evaluate=lie)}
    async with httpx.AsyncClient(transport=transport(routes, [])) as c:
        page = await Fetcher(cfg(), c).fetch(DOJ)
    assert not page.ok and page.reason == "pdf_scanned" and "impossible PDF size" in page.error


async def test_pdf_bytes_from_a_private_address_are_refused(fake_ocr):
    def evaluate(req):
        expr = json.loads(req.content)["expression"]
        if expr.startswith("(async"):
            return httpx.Response(200, json={"ok": True, "result": {"length": 12, "url": "http://127.0.0.1/a.pdf"}})
        return httpx.Response(200, json={"ok": True, "result": base64.b64encode(b"%PDF-1.4").decode()})
    routes = camofox_routes(snapshot="", url="", evaluate=evaluate)
    async with httpx.AsyncClient(transport=transport(routes, [])) as c:
        with pytest.raises(TargetRefused):
            await Fetcher(cfg(allow_private_targets=False), c)._pdf_bytes(DOJ)


async def test_ocr_keeps_the_pages_it_read_when_time_runs_out(fake_ocr):
    (fake_ocr / "tesseract").write_text('#!/bin/sh\ncase "$1" in *p1.png) echo "PAGE ONE TEXT";; *) exec sleep 30;; esac\n')
    text, done, total = await ocr.ocr_pdf(SCAN, timeout=3)
    assert (done, total) == (1, 2) and "PAGE ONE TEXT" in text and "stopped after page 1 of 2" in text


async def test_pages_are_rendered_at_a_bounded_size(fake_ocr, tmp_path):
    log = tmp_path / "args"
    (fake_ocr / "pdftoppm").write_text(f'#!/bin/sh\necho "$@" >> {log}\nfor a; do last=$a; done; echo png > "$last.png"\n')
    await ocr.ocr_pdf(SCAN, max_pixels=1800)
    assert "-scale-to 1800" in log.read_text() and "-r " not in log.read_text()


async def test_a_pdf_that_shrinks_while_read_is_refused(fake_ocr, monkeypatch):
    # A page that empties window.__bilatuPdf mid-read: later slices are short, which would decode to
    # a cut-off PDF. Every slice must be exactly as long as the reported length says.
    from bilatu import backends
    monkeypatch.setattr(backends, "PDF_CHUNK", 1000)
    full = pdf_evaluate()
    def shrinking(req):
        expr = json.loads(req.content)["expression"]
        if expr.startswith("window.__bilatuPdf.slice(1000"):
            return httpx.Response(200, json={"ok": True, "result": ""})
        return full(req)
    routes = {("pia-crw", "/v1/scrape"): crw_scanned, **camofox_routes(snapshot="", url=DOJ, evaluate=shrinking)}
    async with httpx.AsyncClient(transport=transport(routes, [])) as c:
        page = await Fetcher(cfg(), c).fetch(DOJ)
    assert not page.ok and page.reason == "pdf_scanned" and "changed while it was read" in page.error


async def test_a_pdf_length_that_is_not_a_number_is_refused(fake_ocr):
    lie = lambda req: httpx.Response(200, json={"ok": True, "result": {"length": True, "url": DOJ}})
    routes = {("pia-crw", "/v1/scrape"): crw_scanned, **camofox_routes(snapshot="", url=DOJ, evaluate=lie)}
    async with httpx.AsyncClient(transport=transport(routes, [])) as c:
        page = await Fetcher(cfg(), c).fetch(DOJ)
    assert not page.ok and "impossible PDF size" in page.error


async def test_snapshot_window_that_fails_marks_the_read_incomplete():
    """A later snapshot window that fails, or the window cap, leaves the read incomplete: the page
    is partial, so a phrase past it is unverified rather than absent."""
    def handler(req):
        if req.url.params["offset"] == "0":
            return httpx.Response(200, json={"snapshot": "- heading \"One\" [level=1]", "url": OKTA,
                                             "hasMore": True, "nextOffset": 5})
        return httpx.Response(500, json={"error": "boom"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        text, url, complete = await Camofox("http://camofox", c).snapshot_all("t1")
    assert "One" in text and url == OKTA and not complete

    endless = lambda req: httpx.Response(200, json={"snapshot": "- paragraph: more", "url": OKTA, "hasMore": True,
                                                    "nextOffset": int(req.url.params["offset"]) + 1})
    async with httpx.AsyncClient(transport=httpx.MockTransport(endless)) as c:
        text, url, complete = await Camofox("http://camofox", c).snapshot_all("t1", pages=3)
    assert text.count("more") == 3 and not complete


async def test_ocr_cut_short_by_time_is_not_cached(fake_ocr):
    (fake_ocr / "tesseract").write_text('#!/bin/sh\ncase "$1" in *p1.png) echo "PAGE ONE TEXT";; *) exec sleep 30;; esac\n')
    calls = []
    routes = {("pia-crw", "/v1/scrape"): crw_scanned,
              **camofox_routes(snapshot="", url=DOJ, evaluate=pdf_evaluate())}
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        f = Fetcher(cfg(ocr_timeout=3), c)
        page = await f.fetch(DOJ)
        assert page.ok and page.partial and page.interrupted and "1 of 2 pages" in page.note
        calls.clear()
        await f.fetch(DOJ)
    assert ("pia-crw", "/v1/scrape") in calls          # read again, not served from the cache


async def test_ocr_stopped_at_the_page_cap_is_cached(fake_ocr):
    calls = []
    routes = {("pia-crw", "/v1/scrape"): crw_scanned,
              **camofox_routes(snapshot="", url=DOJ, evaluate=pdf_evaluate())}
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        f = Fetcher(cfg(ocr_max_pages=1), c)
        page = await f.fetch(DOJ)
        assert page.ok and page.partial and not page.interrupted
        calls.clear()
        again = await f.fetch(DOJ)
    assert calls == [] and again.markdown == page.markdown
