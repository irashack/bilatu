"""A PDF as a browser shows it: Firefox's viewer (pdf.js), its toolbar and the pages drawn so far.

The viewer draws only the pages near the one on screen, so what a browser hands back for a long PDF is
its toolbar and the first page or two. That is never the document: it counts as a failed step, unless
every page was drawn."""
from __future__ import annotations

import re
from dataclasses import dataclass

VIEWER = re.compile(r"<div\b[^<>]*\bid=\"viewer\"[^<>]*\bclass=\"[^\"<>]*\bpdfViewer\b[^<>]*>")
PAGE = re.compile(r"<div\b[^<>]*\bclass=\"page\"[^<>]*\bdata-page-number=\"(\d+)\"")
# pdf.js adds this mark to a page's text layer once all of its text is there.
DRAWN = re.compile(r"<div\b[^<>]*\bclass=\"endOfContent\b")
# The count the toolbar shows: a very long PDF has fewer page boxes than pages.
COUNT = re.compile(r"\bid=\"numPages\"[^<>]*\bpagesCount(?:&quot;|\")\s*:\s*(\d+)")
# The same viewer once it is text: a markdown answer, or an accessibility snapshot.
TOOLBAR = ("Highlight All", "Match Case", "Automatic Zoom")
CONTROLS = ('spinbutton "Page"', 'button "Zoom Out"', 'button "Zoom In"')
# "of 150" or, for a PDF with page labels, "(1 of 150)"; the number may sit in Unicode isolates.
OF_PAGES = re.compile(r"\bof[\s\u2066-\u2069]{1,3}(\d+)")
HEAD = 4000


@dataclass
class View:
    pages: int = 0          # pages in the PDF, 0 when the viewer does not say
    drawn: int = 0          # pages whose text is all there, 0 when that cannot be told
    html: str = ""          # the pages alone, without the toolbar

    @property
    def whole(self) -> bool:
        return 0 < self.pages <= self.drawn

    @property
    def error(self) -> str:
        what = f"a PDF of {self.pages} pages" if self.pages > 1 else "a PDF"
        part = f"the first {self.drawn}" if self.drawn > 1 else "the start"
        return f"{what}, of which the browser showed only {part}"


def from_html(html: str) -> View | None:
    """The viewer in a page's HTML, or None when the page is not one."""
    m = VIEWER.search(html)
    if m is None or 'id="numPages"' not in html[:m.start()]:
        return None         # a page that embeds pdf.js without its toolbar is a page of its own
    count = COUNT.search(html, 0, m.start())
    numbers = {int(n) for n in PAGE.findall(html, m.end())}
    return View(max(len(numbers), int(count.group(1)) if count else 0),
                len(DRAWN.findall(html, m.end())), html[m.start():])


def from_text(text: str) -> View | None:
    """The viewer in markdown or in an accessibility snapshot. Never `whole`: text does not say
    which pages were drawn."""
    head = text[:HEAD]
    if not (all(w in head for w in TOOLBAR) or all(w in head for w in CONTROLS)):
        return None
    m = OF_PAGES.search(head)
    return View(int(m.group(1))) if m else None
