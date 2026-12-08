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
            return httpx.Response(200, json={"ok": True, "result": {"length": len(b64)}})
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
