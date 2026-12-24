"""A PDF that was not read whole is never handed over as the document.

fixtures/pdf-viewer.html is what a browser holds after opening a 12-page PDF in pdf.js 6's own viewer
(head, scripts, styles and dialogs removed); pdf-viewer.snapshot is its accessibility snapshot."""
import re
from pathlib import Path

import httpx
import pytest

from bilatu import pdfview
from bilatu.fetcher import Fetcher
from test_bilatu import cfg, crw_blocked, crw_md, crw_ok, make_client, transport, trawl_ok

FIXTURES = Path(__file__).parent / "fixtures"
VIEWER = (FIXTURES / "pdf-viewer.html").read_text()
SNAPSHOT = (FIXTURES / "pdf-viewer.snapshot").read_text()
URL = "https://example.com/report.pdf"


def whole_viewer() -> str:
    """The same viewer, of a PDF that has only the pages it drew."""
    html = VIEWER.replace("&quot;pagesCount&quot;:12", "&quot;pagesCount&quot;:2")
    return re.sub(r'<div class="page" data-page-number="(?:[3-9]|1\d)".*?</div>', "", html, flags=re.S)


def viewer(html=VIEWER):
    return lambda req: httpx.Response(200, json={"html": html, "statusCode": 200, "tier": 4})


def too_large(req):
    """crw 0.52.0's answer when the PDF does not fit in its sandbox."""
    return httpx.Response(200, json={
        "success": False, "error_code": "no_usable_content",
        "error": "pdf_too_large: document decompresses beyond the allowed size (possible decompression bomb)",
        "data": {"markdown": "", "metadata": {"statusCode": 200, "renderedWith": "pdf", "numPages": 0}}})


def lanes(crw, trawl, **more):
    return {**{(h, "/v1/scrape"): crw for h in ("pia-crw", "nord-crw")},
            **{(h, "/scrape"): trawl for h in ("pia-trawl", "nord-trawl")}, **more}


async def fetch(routes, calls=None, times=1, raw=False, **kw):
    async with httpx.AsyncClient(transport=transport(routes, [] if calls is None else calls)) as c:
        f = Fetcher(cfg(**kw), c)
        for _ in range(times):
            page = await f.fetch(URL, raw=raw)
    return page


def camofox(snapshot):
    return {("camofox", "/tabs"): lambda r: httpx.Response(200, json={"tabId": "t"}),
            ("camofox", "/tabs/t/wait"): lambda r: httpx.Response(200, json={}),
            ("camofox", "/tabs/t/snapshot"): lambda r: httpx.Response(200, json={"snapshot": snapshot, "url": URL}),
            ("camofox", "/tabs/t"): lambda r: httpx.Response(200, json={})}


@pytest.mark.parametrize("ladder", ["lane-first", "crw-first"])
@pytest.mark.parametrize("raw", [False, True])
async def test_a_pdf_too_large_for_crw_is_a_clear_refusal(ladder, raw):
    calls = []
    page = await fetch(lanes(too_large, viewer()), calls, times=2, raw=raw, ladder=ladder)
    assert not page.ok and not page.markdown and not page.raw
    assert page.reason == "pdf_too_large" and not page.blocked and page.status == 200
    assert page.error == "the PDF is too large to read"
    # Every lane's crw is asked, no trawl is, and the refusal is not cached.
    assert calls == [("pia-crw", "/v1/scrape"), ("nord-crw", "/v1/scrape")] * 2


@pytest.mark.parametrize("ladder", ["lane-first", "crw-first"])
async def test_a_crw_with_more_memory_still_reads_it(ladder):
    routes = lanes(too_large, viewer())
    routes["nord-crw", "/v1/scrape"] = crw_ok()
    page = await fetch(routes, ladder=ladder)
    assert page.ok and page.via.startswith("nord/crw")


@pytest.mark.parametrize("raw", [False, True])
async def test_the_browsers_first_pages_are_not_the_document(raw):
    page = await fetch(lanes(crw_blocked, viewer()), times=2, raw=raw)
    assert not page.ok and not page.markdown and not page.raw
    assert page.reason == "pdf_incomplete" and not page.blocked
    assert page.error == "a PDF of 12 pages, of which the browser showed only the first 2"


async def test_a_pdf_the_browser_showed_whole_is_read_without_the_toolbar():
    page = await fetch(lanes(crw_blocked, viewer(whole_viewer())))
    assert page.ok and page.markdown.startswith("Page 1 line 1 holds words")
    assert "Page 2 line 6 holds words" in page.markdown
    assert "Highlight All" not in page.markdown and "Automatic Zoom" not in page.markdown


@pytest.mark.parametrize("html", [
    whole_viewer().replace("endOfContent", "x", 1),                      # a page still being drawn
    re.sub(r'<div class="page".*', "", VIEWER, flags=re.S).replace(":12}", ":0}"),     # nothing loaded yet
])
async def test_a_viewer_that_is_not_done_is_incomplete(html):
    page = await fetch(lanes(crw_blocked, viewer(html)))
    assert not page.ok and page.reason == "pdf_incomplete"


async def test_the_viewer_as_markdown_or_a_snapshot_is_incomplete():
    from bilatu.htmlmd import html_markdown
    page = await fetch(lanes(crw_md(html_markdown(VIEWER)), trawl_ok))
    assert not page.ok and page.reason == "pdf_incomplete"
    shell = crw_md("You need to enable JavaScript to run this app.")
    page = await fetch({**lanes(shell, crw_blocked), **camofox(SNAPSHOT)})
    assert not page.ok and page.reason == "pdf_incomplete" and "12 pages" in page.error


@pytest.mark.parametrize("html", [
    "<html><body><main><h1>Firefox's PDF viewer</h1><p>Press Highlight All or Match Case, and pick Automatic "
    "Zoom.</p>" + "<p>Words about the viewer.</p>" * 20 + "</main></body></html>",
    '<html><body><p>' + "An article with a PDF in it. " * 20 + '</p><div id="viewer" class="pdfViewer">'
    '<div class="page" data-page-number="1"></div></div></body></html>',
])
def test_a_page_about_or_around_a_viewer_is_not_one(html):
    from bilatu.htmlmd import html_markdown
    assert pdfview.from_html(html) is None and pdfview.from_text(html_markdown(html)) is None
    assert pdfview.from_text('- spinbutton "Page": "1"\n- text: of 150\n- table') is None


def test_every_interface_reports_it_as_a_failure(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch, lanes(too_large, viewer())) as c:
        auth = {"Authorization": "Bearer tok-123"}
        r = c.get("/v1/fetch", params={"url": URL}, headers=auth)
        assert r.status_code == 502 and r.json()["reason"] == "pdf_too_large" and r.json()["blocked"] is False
        assert "markdown" not in r.json()
        r = c.post("/v1/scrape", json={"url": URL}, headers=auth)
        assert r.status_code == 422 and r.json()["error"] == "the PDF is too large to read"
        r = c.post("/extract", json={"urls": [URL]}, headers=auth)
        assert not r.json()["results"] and "pdf_too_large" in r.json()["failed_results"][0]["error"]
