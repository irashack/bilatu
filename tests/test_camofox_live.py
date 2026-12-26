"""Scanned-PDF download through a real camofox-browser (Camoucat), not a stand-in (homelab-ops #5972).

Camoucat evaluates Bilatu's expressions in an isolated world that sees the page through Xrays, so a
page-made Uint8Array (pdf.js's getData(), a fetch stream's chunks) cannot be read element by element
there. The stand-in tests in test_ocr_boilerplate.py cannot catch that; these run only where CI's
camofox-live job starts the bilatu-camofox image and serves tests/fixtures/live:

  BILATU_LIVE_CAMOFOX   camofox-browser's base URL (http://camofox:9377)
  BILATU_LIVE_KEY_FILE  a file holding its API key
  BILATU_LIVE_FILES     base URL of the served fixtures (ocr-check.pdf, page.html)
"""
import os
import uuid
from pathlib import Path

import httpx
import pytest

from bilatu import ocr
from bilatu.backends import Camofox
from bilatu.fetcher import Fetcher
from test_bilatu import cfg

BASE = os.environ.get("BILATU_LIVE_CAMOFOX", "")
KEY_FILE = os.environ.get("BILATU_LIVE_KEY_FILE", "")
FILES = os.environ.get("BILATU_LIVE_FILES", "").rstrip("/")
SCAN = (Path(__file__).parent.parent / "src" / "bilatu" / "data" / "ocr-check.pdf").read_bytes()
PAGE = (Path(__file__).parent / "fixtures" / "live" / "page.html").read_bytes()

pytestmark = pytest.mark.skipif(not (BASE and KEY_FILE and FILES), reason="needs CI's camofox-live job")


def key() -> str:
    return Path(KEY_FILE).read_text().strip()


async def explain(resp: httpx.Response) -> None:
    raise AssertionError(f"camofox-browser answered {resp.status_code} to {resp.request.method} "
                         f"{resp.request.url.path}: {resp.text[:500]}")


def live_client() -> httpx.AsyncClient:
    async def check(resp: httpx.Response) -> None:
        # Only calls the reader cannot do without; the client tolerates failed waits and cleanups.
        path = resp.request.url.path
        if resp.status_code >= 400 and (path == "/tabs" or path.endswith(("/evaluate", "/snapshot"))):
            await resp.aread()
            await explain(resp)
    return httpx.AsyncClient(event_hooks={"response": [check]})


async def read(url: str, max_bytes: int = 25_000_000) -> tuple[bytes, str, str]:
    async with live_client() as client:
        cam = Camofox(BASE, client, key(), user=f"bilatu-live-{uuid.uuid4().hex[:12]}")
        try:
            tab = await cam.open(url, "ocr")
            try:
                data, source = await cam.pdf_bytes(tab, max_bytes, timeout_ms=60000)
            finally:
                await cam._close_quietly(tab)
        finally:
            await cam.drop_session()
        return data, source, cam.pdf_source


async def test_pdfjs_copy_of_a_scanned_pdf_reads_through_camoufox():
    data, source, how = await read(f"{FILES}/ocr-check.pdf")
    print(f"read {len(data)} bytes via {how} from {source}")
    assert how == "pdfjs", how                     # pdf.js's own copy, not a second download
    assert data == SCAN
    assert source == f"{FILES}/ocr-check.pdf"
    text, done, total = await ocr.ocr_pdf(data, max_pages=15, timeout=60)
    words = " ".join(text.lower().split())
    assert (done, total) == (2, 2)
    assert "quick brown fox" in words and "five dozen liquor jugs" in words


async def test_fetch_fallback_reads_through_camoufox():
    # No pdf.js document in an HTML tab: the reader fetches the URL again in the page, and that
    # stream's chunks are page-made typed arrays too. (The fetcher refuses a non-PDF afterwards.)
    data, source, how = await read(f"{FILES}/page.html")
    print(f"read {len(data)} bytes via {how} from {source}")
    assert how == "fetch", how
    assert data == PAGE


async def test_fetcher_downloads_the_scan_for_ocr():
    async with live_client() as c:
        f = Fetcher(cfg(camofox=BASE, camofox_key_file=KEY_FILE, allow_private_targets=True), c)
        data = await f._pdf_bytes(f"{FILES}/ocr-check.pdf")
    assert data == SCAN


async def test_this_job_reproduces_the_xray_failure():
    # The way v0.11.1 read pdf.js's copy, element by element, must still fail here: otherwise this
    # job no longer runs where the live failure happened, and the tests above prove nothing.
    async with live_client() as client:
        cam = Camofox(BASE, client, key(), user=f"bilatu-live-{uuid.uuid4().hex[:12]}")
        try:
            tab = await cam.open(f"{FILES}/ocr-check.pdf", "ocr")
            await cam.pdf_bytes(tab, 25_000_000, timeout_ms=60000)    # pdf.js has the document
            old = ("(async () => { const app = window.PDFViewerApplication || window.wrappedJSObject.PDFViewerApplication;"
                   " const b = await app.pdfDocument.getData();"
                   " return String.fromCharCode.apply(null, b.subarray(0, 4)); })()")
            with pytest.raises(RuntimeError, match="Xrays"):
                await cam.evaluate(tab, old, 30000)
        finally:
            await cam.drop_session()


async def test_byte_cap_and_chunks_in_camoufox(monkeypatch):
    from bilatu import backends
    monkeypatch.setattr(backends, "PDF_CHUNK", 1000)      # several evaluate reads, each checked
    data, _, how = await read(f"{FILES}/ocr-check.pdf", max_bytes=len(SCAN))
    assert data == SCAN and how == "pdfjs"
    with pytest.raises(RuntimeError, match="over"):
        await read(f"{FILES}/ocr-check.pdf", max_bytes=len(SCAN) - 1)
    with pytest.raises(RuntimeError, match="over"):
        await read(f"{FILES}/page.html", max_bytes=len(PAGE) - 1)


async def test_browse_title_and_close_of_an_unknown_tab_in_camoufox():
    """camofox-browser's snapshot has no title and it answers 200 to closing a tab it does not
    have: Bilatu reads document.title, and its checked close refuses a tab it does not have."""
    async with httpx.AsyncClient() as client:
        cam = Camofox(BASE, client, key(), user=f"bilatu-live-{uuid.uuid4().hex[:12]}")
        try:
            tab = await cam.open(f"{FILES}/page.html", "browse")
            info = await cam.snapshot_info(tab)
            print(f"snapshot title {info['title']!r}, document.title {await cam.title(tab)!r}")
            assert await cam.title(tab) == "Not a PDF"
            bogus = await client.request("DELETE", f"{BASE}/tabs/bogus-{uuid.uuid4().hex[:8]}",
                                         json={"userId": cam.user}, headers=cam.headers, timeout=30)
            assert bogus.status_code == 200, bogus.status_code   # what the stand-in in test_browse.py copies
            with pytest.raises(httpx.HTTPStatusError) as err:
                await cam.close(f"bogus-{uuid.uuid4().hex[:8]}", check=True)
            assert err.value.response.status_code == 404
            await cam.close(tab, check=True)
            with pytest.raises(httpx.HTTPStatusError):
                await cam.close(tab, check=True)
        finally:
            await cam.drop_session()


async def test_refs_outlive_a_change_in_camoufox():
    """camofox-browser numbers a snapshot's refs afresh each time; the browse tools' refs stay valid."""
    import json
    import re

    from mcp.server.mcpserver.exceptions import ToolError

    from bilatu import server
    mcp, state = server.build(cfg(camofox=BASE, camofox_key_file=KEY_FILE))

    async def call(name, **args):
        text = (await mcp.call_tool(name, args)).content[0].text
        return json.loads(text) if text.startswith("{") else text
    first = await call("browse_open", url=f"{FILES}/changes.html", session="live-changes")
    tab = first["tab_id"]
    try:
        ref = lambda name: re.search(rf'"{name}" \[(e\d+)\]', first["snapshot"])[1]
        out = await call("browse_act", tab_id=tab, action="click", ref=ref("Load more"), wait_for="Beta arrived")
        print(f"snapshot {len(first['snapshot'])} characters, changes {len(out['changes'])}: {out['changes']}")
        assert out["wait_for"] == "found" and "Close notice" in out["changes"] and "Section 7" not in out["changes"]
        assert len(out["changes"]) < len(first["snapshot"]) / 3
        # Every section link has another number in the browser now; a ref held since the first snapshot
        # still finds its own one, as the address shows.
        finish = re.search(r'\+\s+- button "Finish" \[(e\d+)\]', out["changes"])[1]
        out = await call("browse_act", tab_id=tab, action="click", ref=ref("Section 20"))
        assert out["url"].endswith("#s20")
        # "Finish" stands beside the list that grew: its old ref is refused, the one in `changes` works.
        with pytest.raises(ToolError, match="no element"):
            await call("browse_act", tab_id=tab, action="click", ref=ref("Finish"))
        out = await call("browse_act", tab_id=tab, action="click", ref=finish, wait_for="All finished")
        assert out["wait_for"] == "found" and out["changed"] is True
        assert "Beta arrived" in (await call("browse_read", tab_id=tab))["markdown"]
    finally:
        await call("browse_close", tab_id=tab)
        await state.client.aclose()


# The camofox-live job checks camofox-browser's own log after these tests: no line holds this, and
# the "tab created" line for page.html is there without its query string and fragment.
LOG_MARKER = "bilatu-search-text-marker"


async def test_tab_with_a_query_string_in_camoufox():
    async with live_client() as client:
        cam = Camofox(BASE, client, key(), user=f"bilatu-live-{uuid.uuid4().hex[:12]}")
        try:
            tab = await cam.open(f"{FILES}/page.html?q={LOG_MARKER}&x=1#{LOG_MARKER}", "browse")
            assert await cam.title(tab) == "Not a PDF"
            await cam._close_quietly(tab)
        finally:
            await cam.drop_session()
