"""What a backend sent, made into the page a caller gets: Markdown, tidied and judged.

This is plain computation, about a second for each megabyte of HTML, and the server has one event loop.
A large page is therefore converted in a child process (`python -m bilatu.convert`): the server goes on
answering, a fetch that is cancelled or out of time kills its child, and the child's memory limit holds
for a page built to use a lot of it. A small page is converted where it is, which is faster than
starting a process."""
from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import pickle
import re
import sys

from . import boilerplate, pdfview
from .backends import FAILED, GONE, GONE_STATUS, Page, judge, not_html, readable_chars, teaser
from .htmlmd import html_markdown
from .tidy import tidy

# Failures a full browser may fix: a JavaScript shell, an app shell, a cookie banner or CSS alone.
RENDER_CLASS = re.compile(r"needs JavaScript|app shell|boilerplate page")
PDF_INCOMPLETE = "pdf_incomplete"

# Characters above which a child process does the work. Raw mode only judges the page, ten times faster.
INLINE_MAX = 200_000
INLINE_MAX_RAW = 2_000_000
# Tags take longer than text: a page with more of them is large, however few its characters.
INLINE_MAX_TAGS = 10_000
# Address space of one child. A 12 MB page needs about 300 MiB.
MEMORY_LIMIT = 768 * 1024 * 1024
# The children running at once: this many, and this many characters between them. One page alone always runs.
MAX_CHILDREN = 4
MAX_CHARS = 16_000_000


def judged(page: Page, raw: bool, min_chars: int) -> Page:
    """A page the backend called a success but that holds no content (empty, a JavaScript
    shell, a challenge) is a refusal: the next tool or lane is tried and it is not cached."""
    if (page.status in GONE_STATUS and page.reason in ("", FAILED) and not page.blocked
            and (page.error or not (page.markdown or page.raw))):
        # A missing page is the site's answer, not a refusal: no "blocked", no browser.
        page.blocked, page.reason = False, GONE
        page.error = f"the site answered {page.status} (the page is gone)"
        return page
    if page.blocked or page.error:
        return page
    if not raw and (view := pdfview.from_text(page.markdown)):
        return pdf_fragment(page, view)
    why = judge(page.status, page.raw if raw else page.markdown, html=page.raw,
                raw_mode=raw, min_chars=min_chars, content_type=page.content_type)
    if why and page.status in GONE_STATUS and not RENDER_CLASS.search(why):
        # A short "404 Not Found" page: gone, not a refusal. A 404 that is an app shell (a
        # single-page app's 404.html) still goes to a browser.
        page.reason = GONE
        page.error = f"the site answered {page.status} (the page is gone)"
    elif why:
        page.blocked, page.error = True, why
        if RENDER_CLASS.search(why):
            page.reason = "needs_render"
    elif not raw and page.markdown and not not_html(page.content_type, page.markdown, page.raw):
        page.markdown = boilerplate.strip(page.markdown)
        if teaser(page.markdown):
            page.partial = page.paywalled = True
            page.note = page.note or "the start only: the site asks for a subscription or an account for the rest"
    return page


def pdf_fragment(page: Page, view: pdfview.View) -> Page:
    """The browser's PDF viewer with only some pages drawn: a failure, never the document."""
    page.markdown = page.raw = ""
    page.blocked, page.reason, page.error = False, PDF_INCOMPLETE, view.error
    return page


def prepare(page: Page, raw: bool, rendered: bool, min_chars: int) -> Page:
    """`page` as a backend sent it, converted (unless `raw`), cleaned and judged. `rendered`: its HTML
    is a browser's (trawl), not the site's own source."""
    if page.raw and (rendered or not raw) and not page.blocked and not page.error:
        view = pdfview.from_html(page.raw)
        if view is not None:
            if raw or not view.whole:
                return pdf_fragment(page, view)
            page.raw, page.title = view.html, ""        # every page is there: drop the toolbar
    if not raw and page.raw and not page.markdown:
        page.markdown = html_markdown(page.raw)
        if rendered and (chars := readable_chars(page.markdown)) < 200:
            plain = html_markdown(page.raw, everything=True)
            if readable_chars(plain) > chars:
                page.markdown = plain
    if not raw and not page.blocked and not page.error:
        page.markdown = tidy(page.markdown)
    return judged(page, raw, min_chars)


class ConversionFailed(ValueError):
    """The child gave no page: over its memory limit, or a page the converter cannot read."""


class Converter:
    """prepare() without holding up the event loop."""

    def __init__(self):
        self._sizes: list[int] = []
        self._room = asyncio.Condition()

    async def prepare(self, page: Page, raw: bool, rendered: bool, min_chars: int) -> Page:
        size = len(page.raw) + len(page.markdown)
        small = size <= INLINE_MAX_RAW if raw else (
            size <= INLINE_MAX and page.raw.count("<") <= INLINE_MAX_TAGS)
        if page.blocked or page.error or small:
            try:
                return prepare(page, raw, rendered, min_chars)
            except RecursionError:
                raise ConversionFailed("the page is nested too deeply to read") from None
        async with self._room:
            await self._room.wait_for(lambda: not self._sizes or (
                len(self._sizes) < MAX_CHILDREN and sum(self._sizes) + size <= MAX_CHARS))
            self._sizes.append(size)
        try:
            changed = await _in_child(pickle.dumps((page, raw, rendered, min_chars)))
        finally:
            self._sizes.remove(size)
            await asyncio.shield(self._freed())
        return dataclasses.replace(page, **changed)

    async def _freed(self) -> None:
        async with self._room:
            self._room.notify_all()


async def _in_child(job: bytes) -> dict:
    env = {k: os.environ[k] for k in ("PATH", "PYTHONPATH", "LD_LIBRARY_PATH") if k in os.environ}
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-P", "-m", "bilatu.convert", env=env, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await proc.communicate(job)
    except BaseException:
        if proc.returncode is None:
            proc.kill()
            await asyncio.shield(proc.wait())
        raise
    if proc.returncode != 0:
        raise ConversionFailed("the page could not be converted")
    try:
        changed = json.loads(out)       # plain data: the child has read a page's text
    except ValueError:
        changed = None
    if not isinstance(changed, dict):
        raise ConversionFailed("the page could not be converted")
    return changed


def main() -> None:
    """The child: a pickled job on stdin, the page's changed fields on stdout, as JSON."""
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT, MEMORY_LIMIT))
    os.nice(5)          # the server's own work goes first
    page, raw, rendered, min_chars = pickle.loads(sys.stdin.buffer.read())
    before = dataclasses.replace(page)
    done = prepare(page, raw, rendered, min_chars)
    changed = {f.name: value for f in dataclasses.fields(Page)
               if (value := getattr(done, f.name)) != getattr(before, f.name)}
    sys.stdout.write(json.dumps(changed))


async def off_loop(size: int, work, *args):
    """work(*args), in a thread when it reads a text of more than INLINE_MAX characters. For passes
    over finished Markdown (an excerpt, a table of contents), which are many short steps, so the
    event loop gets its turns between them."""
    return work(*args) if size <= INLINE_MAX else await asyncio.to_thread(work, *args)


if __name__ == "__main__":
    main()
