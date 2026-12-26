"""OCR for scanned PDFs (no text layer): poppler's pdftoppm renders each page, tesseract reads it.

Bounded three ways: the PDF's size (checked before it is read), the number of pages read (the rest
are named as skipped) and the time all pages may take together. Each page is its own pair of
processes, killed when the time runs out, so a hostile PDF cannot hold the server."""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import tempfile
import time


class OcrError(Exception):
    """OCR could not run, or read nothing."""


def available() -> str:
    """"" when pdftoppm, pdfinfo and tesseract are all on PATH, else what is missing."""
    missing = [tool for tool in ("pdftoppm", "pdfinfo", "tesseract") if not shutil.which(tool)]
    return ", ".join(missing)


def is_pdf(data: bytes) -> bool:
    return data[:1024].lstrip().startswith(b"%PDF-")


# Address space each OCR process may use: a hostile page fails its own process, not the server.
MEMORY_LIMIT = 1536 * 1024 * 1024


def _limit_memory() -> None:
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT, MEMORY_LIMIT))


async def _run(argv: list[str], timeout: float, cwd: str | None = None) -> bytes:
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "OMP_THREAD_LIMIT": "1", "LC_ALL": "C.UTF-8"}
    proc = await asyncio.create_subprocess_exec(*argv, cwd=cwd, env=env, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                preexec_fn=_limit_memory)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), max(0.1, timeout))
    except (asyncio.TimeoutError, asyncio.CancelledError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        raise
    if proc.returncode != 0:
        raise OcrError(f"{argv[0]} failed ({proc.returncode}): {err.decode(errors='replace').strip()[:200]}")
    return out


async def page_count(path: str, timeout: float = 10) -> int:
    out = (await _run(["pdfinfo", path], timeout)).decode(errors="replace")
    m = re.search(r"(?m)^Pages:\s+(\d+)", out)
    if not m:
        raise OcrError("pdfinfo found no page count")
    return int(m.group(1))


async def ocr_pdf(data: bytes, max_pages: int = 15, timeout: float = 60, max_pixels: int = 2200,
                  lang: str = "eng") -> tuple[str, int, int]:
    """(markdown, pages read, pages in the PDF). Pages are headed `## Page N`. Raises OcrError
    when the tools are missing, the PDF is unreadable or no page yields text."""
    if missing := available():
        raise OcrError(f"OCR tools missing: {missing}")
    if not is_pdf(data):
        raise OcrError("not a PDF")
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryDirectory(prefix="bilatu-ocr-") as tmp:
        src = os.path.join(tmp, "in.pdf")
        with open(src, "wb") as f:
            f.write(data)
        total = await page_count(src, min(10, timeout))
        want = min(total, max(1, max_pages))
        parts: list[str] = []
        done = 0
        for n in range(1, want + 1):
            left = deadline - time.monotonic()
            if left <= 1:
                break
            stem = os.path.join(tmp, f"p{n}")
            try:
                # -scale-to: the page's longer side in pixels, whatever size the PDF claims.
                await _run(["pdftoppm", "-f", str(n), "-l", str(n), "-scale-to", str(max_pixels), "-gray", "-png",
                            "-singlefile", src, stem], left)
                left = deadline - time.monotonic()
                if left <= 0.5:
                    break
                text = (await _run(["tesseract", stem + ".png", "stdout", "-l", lang, "--psm", "3"],
                                   left)).decode(errors="replace")
            except asyncio.TimeoutError:
                break
            finally:
                try:
                    os.unlink(stem + ".png")
                except OSError:
                    pass
            done = n
            text = re.sub(r"(?<![ \t])[ \t]++\n", "\n", text)
            text = re.sub(r"\n{3,}", "\n\n", text).strip()
            if text:
                parts.append(f"## Page {n}\n\n{text}")
        if not parts:
            raise OcrError("OCR read no text" if done else "OCR ran out of time before the first page")
        if done < total:
            parts.append(f"[OCR stopped after page {done} of {total}]")
        return "\n\n".join(parts) + "\n", done, total


def check(path: str | None = None) -> None:
    """`bilatu ocr-check`: the image's OCR tools read the bundled scanned PDF (no text layer)."""
    import sys
    path = path or os.path.join(os.path.dirname(__file__), "data", "ocr-check.pdf")
    with open(path, "rb") as f:
        data = f.read()
    started = time.monotonic()
    text, done, total = asyncio.run(ocr_pdf(data, max_pages=15, timeout=60))
    words = " ".join(text.lower().split())
    want = ("memorandum for all agents", "quick brown fox", "page two", "five dozen liquor jugs")
    missing = [w for w in want if w not in words]
    print(f"ocr-check: {done} of {total} pages in {time.monotonic() - started:.1f} s; "
          f"{len(text)} characters; missing: {missing or 'none'}")
    if missing or done != total:
        sys.exit(1)
