"""Scanned-PDF download through a real camofox-browser (Camoufox), not a stand-in (homelab-ops #5972).

Camoufox evaluates Bilatu's expressions in an isolated world that sees the page through Xrays, so a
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


def client() -> httpx.AsyncClient:
    async def check(resp: httpx.Response) -> None:
        # Only calls the reader cannot do without; the client tolerates failed waits and cleanups.
        path = resp.request.url.path
        if resp.status_code >= 400 and (path == "/tabs" or path.endswith(("/evaluate", "/snapshot"))):
            await resp.aread()
            await explain(resp)
    return httpx.AsyncClient(event_hooks={"response": [check]})


async def read(url: str) -> tuple[bytes, str, str]:
    async with client() as client_:
        client = client_
        cam = Camofox(BASE, client, key(), user=f"bilatu-live-{uuid.uuid4().hex[:12]}")
        try:
            tab = await cam.open(url, "ocr")
            try:
                data, source = await cam.pdf_bytes(tab, 25_000_000, timeout_ms=60000)
            finally:
                await cam._close_quietly(tab)
        finally:
            await cam.drop_session()
        return data, source, cam.pdf_source


async def test_pdfjs_copy_of_a_scanned_pdf_reads_through_camoufox():
    data, source, how = await read(f"{FILES}/ocr-check.pdf")
    print(f"read {len(data)} bytes via {how} from {source}")
    assert how.startswith("pdfjs/"), how          # pdf.js's own copy, not a second download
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
    assert how.startswith("fetch/"), how
    assert data == PAGE


async def test_fetcher_downloads_the_scan_for_ocr():
    async with client() as c:
        f = Fetcher(cfg(camofox=BASE, camofox_key_file=KEY_FILE, allow_private_targets=True), c)
        data = await f._pdf_bytes(f"{FILES}/ocr-check.pdf")
    assert data == SCAN
