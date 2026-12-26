"""Thin clients for the services Bilatu sits on: Degoog, crw, trawl and camofox-browser."""
from __future__ import annotations

import asyncio
import html as html_lib
import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

import httpx

from .markup import words_only
from .search import publication_fields

# Words a wall puts near the top of the page it serves instead of the content.
BLOCK_WORDS = re.compile(
    r"just a moment|attention required|verify you are (a )?human|are you a robot|robot or human|"
    r"unusual traffic|access denied|pardon our interruption|px-captcha|captcha-delivery|"
    r"enable javascript and cookies|request unsuccessful|sorry, you have been blocked|"
    r"checking your browser|performing security verification|blocked by network security|"
    r"vercel security checkpoint|ddos-guard|making sure you(?:'|\u2019)re not a bot|"
    r"please enable js and disable any ad ?blocker|incapsula incident id|why have i been blocked|"
    r"press (?:and|&) hold|checking if the site connection is secure|one more step|"
    r"verification required|i(?:'|’)m not a robot|protected by altcha",
    re.I,
)
# Markup only a challenge or interstitial carries. Ordinary pages behind the same walls load some
# of the walls' scripts too (Cloudflare's challenge-platform beacon, say), so these count only on
# a page with little text of its own.
CHALLENGE_MARKUP = re.compile(
    r"_cf_chl_opt|cf-chl-|cf_chl_|/cdn-cgi/challenge-platform/h/|captcha-delivery\.com|"
    r"px-captcha|_Incapsula_Resource|awswaf|aws-waf-token|sgcaptcha|ddos-guard\.net|"
    r"id=\"anubis_|within\.website/x/cmd/anubis|vercel-challenge|kpsdk|geo\.captcha-delivery|"
    r"<altcha-widget|altcha\.org",
    re.I,
)
# A page that is only a "turn JavaScript on" notice: the content never rendered.
NEEDS_JS = re.compile(
    r"enable javascript|javascript is (?:required|disabled|not enabled)|turn (?:on )?javascript|"
    r"requires javascript|you need javascript|doesn(?:'|\u2019)t work properly without javascript|"
    r"loading\.\.\.",
    re.I,
)
# A page that asks the reader to sign in instead of showing the content (old Reddit, a login page a
# link redirected to). donsetch (github.com/dondai44423/donsetch) names this outcome apart from a
# challenge (its wall.auth); the patterns here are our own. Counted only on a short page, so an
# article that mentions signing in, or a page with a sign-in link beside its content, still passes.
LOGIN_WALL = re.compile(
    r"(?:log|sign) ?in to (?:continue|use|view|see|read|access)\b|accounts? (?:is|are) required|"
    r"you (?:must|need to) (?:be )?(?:log|sign)(?:ged)? ?in\b|please (?:log|sign) ?in\b|"
    r"log ?in or sign ?up|(?:login|sign ?in) (?:is )?required|join (?:now )?to (?:view|see)\b",
    re.I,
)
PASSWORD_FIELD = re.compile(r"<input\b[^<>]*\btype\s*=\s*[\"']?password", re.I)
LOGIN_WALL_CHARS = 1200
# A password box alone is a weaker sign (a site's header may carry one): a shorter page only.
LOGIN_FORM_CHARS = 600
BLOCK_STATUS = {401, 403, 407, 429, 503}

# Why a fetch failed, as callers see it (`reason`). Only SITE_BLOCKED means the site refused
# Bilatu; the retryable ones are Bilatu's own side, and asking again later may well work.
SITE_BLOCKED = "site_blocked"
BACKEND_BUSY = "backend_busy"
TIMEOUT = "timeout"
BACKEND_UNAVAILABLE = "backend_unavailable"
FAILED = "failed"             # a step failed and nothing says whose fault it was
GONE = "gone"                 # the site answered 404 or 410 with no page worth reading
GONE_STATUS = (404, 410)
PDF_TOO_LARGE = "pdf_too_large"   # crw has the PDF, but reading it takes more memory than crw may use
RETRYABLE = frozenset({BACKEND_BUSY, TIMEOUT, BACKEND_UNAVAILABLE})
# A backend saying it has no browser or worker free (trawl: "Browser pool saturated, retry shortly").
BUSY_WORDS = re.compile(r"saturat|pool (?:is )?(?:busy|full|exhausted)|retry shortly|too busy|"
                        r"no (?:free|available|idle) (?:browser|worker|slot)", re.I)
# trawl's own words for a site that refused every one of its tiers (a challenge, a 403, a captcha).
TRAWL_REFUSED = re.compile(r"tiers? exhausted|http-(?:401|403|407|429|503)\b|captcha|challenge|anti-?bot|"
                           r"cloudflare|blocked|access denied", re.I)
TIMEOUT_WORDS = re.compile(r"\btime(?:d)? ?out\b|timeout", re.I)


def backend_busy(http_status: int, target_status: int, message: str) -> bool:
    """The backend itself (not the site) is busy: it answered 429 or 503 without a status of the
    site's, or said so in words."""
    return (http_status in (429, 503) and not target_status) or bool(BUSY_WORDS.search(message))
# A page whose readable text is shorter than this came back empty, whatever its status said.
MIN_CONTENT_CHARS = 64


@dataclass
class Page:
    url: str
    status: int = 0
    markdown: str = ""
    raw: str = ""
    content_type: str = ""
    via: str = ""          # "<lane>/<tool>[/<renderer>]"
    landed: str = ""       # the URL the backend ended on, when it says
    blocked: bool = False
    error: str = ""
    tried: list[str] = field(default_factory=list)
    title: str = ""
    # Why it failed: "pdf_scanned" (a PDF with no text layer), "pdf_too_large" (a PDF crw may not
    # read), "pdf_incomplete" (a browser showed its first pages only), "needs_render" (an app shell,
    # banner or CSS that a full browser may render), or one of SITE_BLOCKED, BACKEND_BUSY, TIMEOUT,
    # BACKEND_UNAVAILABLE, FAILED. On one step "" with `blocked` set is the site refusing; the
    # fetch's final answer always carries one (Fetcher.summarize).
    reason: str = ""
    # What was done to get the text, for the caller ("no text layer, OCR'd (9 of 9 pages)").
    note: str = ""
    # Bilatu read part of the content only (comments it did not open, OCR pages it did not
    # reach): a phrase not found in it is unverified, not absent.
    partial: bool = False
    # The site gave the start of an article and asks for a subscription or an account for the rest.
    paywalled: bool = False
    # The read was cut short (a page or window that did not answer), not just capped: such a
    # page is not cached, so the next fetch reads it again.
    interrupted: bool = False
    # The page's own description and language, when the backend read them from its <head> (crw's
    # markdown answer carries no HTML to read them from).
    description: str = ""
    language: str = ""

    @property
    def ok(self) -> bool:
        return not self.blocked and not self.error and bool(self.markdown or self.raw)


def looks_blocked(status: int, text: str, error: str = "") -> bool:
    if "anti-bot" in error.lower() or "blocked" in error.lower():
        return True
    if status in BLOCK_STATUS:
        return True
    head = text[:3000]
    return bool(BLOCK_WORDS.search(head)) and len(text) < 6000


def readable_chars(text: str) -> int:
    """Letters and digits a reader would see: markup, link targets and image URLs left out."""
    if HTMLISH.search(text[:2000]):
        text = html_text(text)
    return len(re.findall(r"\w", words_only(text)))


# How a browser shows a JSON or plain-text response: a document whose body is one <pre>.
TEXT_VIEW_START = re.compile(r"<body\b[^<>]*>\s*<pre\b[^<>]*>", re.I)
TEXT_VIEW_END = re.compile(r"</pre>\s*(?:<div\b[^<>]*></div>\s*)*</body>", re.I)


def browser_text(html: str) -> str:
    """The text of a response that a browser shows in its text view, or ""."""
    start = TEXT_VIEW_START.search(html)
    end = TEXT_VIEW_END.search(html, start.end()) if start else None
    return html[start.end():end.start()].strip() if end else ""


# What an article's teaser ends with. Phrases that also stand in the header of an open page
# ("already a subscriber? log in") are not enough.
PAYWALL = re.compile(
    r"(?:subscribe|sign in|log in|sign up|register|create (?:a|your) (?:free )?account)(?: now| today)? to "
    r"(?:(?:continue|keep) reading|read (?:the (?:full|rest)|this (?:article|story|post)))|"
    r"to (?:continue|keep) reading(?: this (?:article|story|post))?, (?:please )?(?:subscribe|sign|log|register|create|become)|"
    r"this (?:article|story|content|post) is (?:only |exclusively )?(?:available (?:only )?)?"
    r"(?:for|to|reserved for|exclusive to) (?:paid |paying |registered )?(?:subscribers|members)|"
    r"you(?:'|’)?(?:ve| have) (?:(?:reached|hit|used(?: up)?) (?:all )?(?:of )?(?:your|the) (?:\w+ ){0,3}article limit|"
    r"(?:read|used(?: up)?) (?:all )?(?:of )?your (?:\w+ ){0,3}free (?:\w+ )?(?:articles?|stor(?:y|ies))\b)|"
    r"keep reading with a (?:[\w-]+ )?free trial|unlock (?:(?:just |only )?this|the full|the rest of this) (?:article|story|post)\b(?!['’]s)", re.I)
# Longer than this, the page is taken as the whole article with an offer under it.
TEASER_CHARS = 4000


def teaser(markdown: str) -> bool:
    """The start of an article, cut off by a paywall or a sign-up wall."""
    text = re.sub(r"\]\([^()\s]{0,2000}\)|[*_`\[\]]", "", markdown)     # "[Subscribe](/plans) to continue"
    return bool(PAYWALL.search(" ".join(text.split()))) and readable_chars(markdown) < TEASER_CHARS


def not_html(content_type: str, body: str, html: str = "") -> bool:
    """A body that is data, not a page: declared JSON, XML, a feed or plain text, a body that
    parses as JSON whatever was declared, or a browser's view of a text response (trawl renders
    in a browser). Data is content however short (an IP echo, a status)."""
    ct = content_type.split(";")[0].strip().lower()
    if ct and ct != "text/html" and not ct.endswith("+html") and ct != "application/xhtml+xml":
        return True
    if html and browser_text(html[:200000]):
        return True
    stripped = body.strip()
    if stripped[:1] in "{[" and stripped[-1:] in "}]":
        try:
            json.loads(stripped)
            return True
        except ValueError:
            pass
    return False


# Control characters no text or HTML holds (tab, newline, form feed, return and escape do occur).
CONTROL = re.compile(r"[\x00-\x08\x0b\x0e-\x1a\x1c-\x1f]")
BINARY_SAMPLE = 65536
BINARY_MIN = 10  # so one stray NUL in a short text is not a file


def binary_body(text: str) -> bool:
    """A file's bytes handed over as text (trawl does this with a PDF or an MP3): nothing readable
    survives the decoding, and converting megabytes of it takes seconds and hundreds of MB."""
    head = text[:BINARY_SAMPLE]
    if head.lstrip()[:5] == "%PDF-":
        return True
    controls = len(CONTROL.findall(head))
    return controls >= BINARY_MIN and controls * 100 > len(head)


def judge(status: int, text: str, html: str = "", raw_mode: bool = False,
          min_chars: int = MIN_CONTENT_CHARS, content_type: str = "") -> str:
    """Why a page that reports success holds no content, or "" when it does.

    `text` is what the caller gets (markdown, or the body as sent in raw mode); `html` is the
    page's HTML when the backend gave it. An empty or near-empty page, a "turn JavaScript on"
    shell and a challenge interstitial all count as failures, so the next tool or lane gets its
    turn and nothing is cached. In raw mode only an HTML body is judged beyond being empty: a
    feed, JSON or plain text is the content however short."""
    if not (text or html).strip():
        return f"empty page ({status or 'no status'})"
    if not_html(content_type, text or html, html or (text if raw_mode else "")):
        return ""
    if raw_mode:
        if not HTMLISH.search(text[:2000]):
            return ""
        html = html or text
    body = text or html_text(html)
    chars = readable_chars(body)
    if html and CHALLENGE_MARKUP.search(html[:60000]) and chars < 2000:
        return f"challenge page ({status or 'no status'})"
    if BLOCK_WORDS.search(body[:3000]) and chars < 1500:
        return f"challenge page ({status or 'no status'})"
    # A sign-in page is a refusal like a challenge: another lane may be shown the content.
    if ((chars < LOGIN_WALL_CHARS and LOGIN_WALL.search(body[:3000]))
            or (chars < LOGIN_FORM_CHARS and html and PASSWORD_FIELD.search(html[:200000]))):
        return f"login wall ({status or 'no status'})"
    # A short "turn JavaScript on" shell is named as such, so a browser gets its turn.
    if chars < 600 and NEEDS_JS.search(body[:4000] + html[:20000]):
        return f"empty page ({status or 'no status'}: it needs JavaScript)"
    if chars < min_chars:
        return f"empty page ({status or 'no status'}, {chars} characters)"
    if not raw_mode:
        from .boilerplate import verdict
        return verdict(body, status or "no status")
    return ""


HTMLISH = re.compile(r"(?i)<!doctype html|<html\b|<body\b|<head\b")


# Page bytes come from any site, so every scan here stays linear in the page's length:
# a tag's body stops at the next "<" as well as at ">", and a closing tag is found with str.find,
# never with a lazy `.*?` that rescans the rest of the page from every unclosed opening tag.
DROPPED = re.compile(r"<(script|style|noscript|svg|template|head)\b[^<>]*>", re.I)
TITLE = re.compile(r"<title\b[^<>]*>", re.I)


def _drop_blocks(html: str) -> str:
    out, pos, low = [], 0, html.lower()
    while m := DROPPED.search(html, pos):
        out.append(html[pos:m.start()])
        end = low.find("</" + m.group(1).lower(), m.end())
        close = html.find(">", end) if end >= 0 else -1
        if close < 0:  # never closed: the rest is script, as in a browser
            pos = len(html)
            break
        out.append(" ")
        pos = close + 1
    out.append(html[pos:])
    return "".join(out)


def html_title(raw: str) -> str:
    """The first <title>'s text, whitespace folded, or ""."""
    m = TITLE.search(raw or "")
    end = raw.lower().find("</title", m.end()) if m else -1
    return " ".join(html_lib.unescape(raw[m.end():end]).split()) if end >= 0 else ""


def html_text(html: str) -> str:
    """Plain text from HTML: scripts and styles dropped, tags stripped."""
    import html as h
    html = _drop_blocks(html)
    html = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h[1-6]|tr|section|article)>", "\n", html)
    text = h.unescape(re.sub(r"<[^<>]+>", " ", html))
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def sniff_type(body: str, declared: str = "") -> str:
    if declared:
        return declared
    head = body.lstrip()[:400].lower()
    if head.startswith("<?xml") or head.startswith("<rss") or head.startswith("<feed"):
        if "<feed" in head and "atom" in head:
            return "application/atom+xml; charset=utf-8"
        if "<rss" in head or "<rdf" in head:
            return "application/rss+xml; charset=utf-8"
        return "application/xml; charset=utf-8"
    if head.startswith("{") or head.startswith("["):
        return "application/json; charset=utf-8"
    return "text/html; charset=utf-8"


def search_rows(payload, engines: str) -> list[dict]:
    """A search API's `results` as Bilatu's rows. A malformed row (not an object, no http(s) URL)
    is skipped, odd field types are coerced, and only an answer that is not an object at all is
    an error (ValueError), so one bad row never costs the whole answer or the fallback."""
    if not isinstance(payload, dict):
        raise ValueError("the search answer is not an object")
    rows = payload.get("results")
    out: list[dict] = []
    for x in rows if isinstance(rows, list) else []:
        if not isinstance(x, dict):
            continue
        url = x.get("url")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            continue
        names = x.get(engines)
        if isinstance(names, str):
            names = [names]
        elif not isinstance(names, list):
            names = [x["engine"]] if isinstance(x.get("engine"), str) else []
        out.append({"title": _text(x.get("title")), "url": url,
                    "snippet": _text(x.get("snippet")) or _text(x.get("content")),
                    "engines": [n for n in names if isinstance(n, str)], **publication_fields(x)})
    return out


def _text(value) -> str:
    return str(value) if isinstance(value, (str, int, float)) and not isinstance(value, bool) else ""


class Degoog:
    def __init__(self, base: str, client: httpx.AsyncClient):
        self.base, self.client = base.rstrip("/"), client

    async def search(self, query: str, kind: str = "web", dates: tuple[str, str] | None = None) -> list[dict]:
        """`dates`: the first and last day asked for. Degoog hands them to its engines, and one that
        has no date filter ignores them, so the rows still need their own dates."""
        params = {"q": query, "type": kind}
        if dates:
            params.update(time="custom", dateFrom=dates[0], dateTo=dates[1])
        r = await self.client.get(f"{self.base}/api/search", params=params,
                                  headers={"Accept": "application/json"}, timeout=45)
        r.raise_for_status()
        return search_rows(r.json(), "sources")


class SearXNG:
    """A SearXNG instance's JSON API (`format=json` must be enabled in its settings.yml). Degoog
    serves the same shape in its compatibility mode."""

    CATEGORIES = {"web": "general", "news": "news", "images": "images"}

    def __init__(self, base: str, client: httpx.AsyncClient):
        self.base, self.client = base.rstrip("/"), client

    @staticmethod
    def time_range(dates: tuple[str, str]) -> str | None:
        """The smallest of SearXNG's windows, which all end today, that holds the whole range."""
        days = (datetime.now(timezone.utc).date() - date.fromisoformat(dates[0])).days
        return "day" if days < 1 else "month" if days < 28 else "year" if days < 365 else None

    async def search(self, query: str, kind: str = "web", dates: tuple[str, str] | None = None) -> list[dict]:
        params = {"q": query, "format": "json", "categories": self.CATEGORIES.get(kind, "general")}
        if dates and (window := self.time_range(dates)):
            params["time_range"] = window
        r = await self.client.get(f"{self.base}/search", params=params,
                                  headers={"Accept": "application/json"}, timeout=45)
        r.raise_for_status()
        return search_rows(r.json(), "engines")


def _invalid_reply(url: str, reader: str, status: int) -> Page:
    """Without a reader response object, the HTTP status belongs only to the reader."""
    reason = BACKEND_BUSY if status in (429, 503) else BACKEND_UNAVAILABLE
    return Page(url, error=f"{reader} answered {status}", reason=reason)


def readable_crawl_page(page: dict, min_chars: int) -> bool:
    """A custom error page may have enough readable text to pass the content checks."""
    return page["status"] not in GONE_STATUS and not judge(page["status"], page["markdown"], min_chars=min_chars)


# The most of a crw answer that is read: one page or a map, and all pages of a crawl.
CRW_ANSWER_MAX = 16 * 1024 * 1024
CRW_CRAWL_MAX = 32 * 1024 * 1024
# How long canceling a crawl may take in all.
CANCEL_SECONDS = 10.0


class AnswerTooLarge(RuntimeError):
    def __init__(self, what: str, limit: int):
        super().__init__(f"{what} is over {limit >> 20} MiB, too large to read")


class Crw:
    def __init__(self, base: str, client: httpx.AsyncClient, key: str | None = None):
        self.base, self.client = base.rstrip("/"), client
        self.headers = {"Authorization": f"Bearer {key}"} if key else {}

    async def _ask(self, method: str, path: str, what: str, limit: int, timeout: float,
                   body: dict | None = None) -> httpx.Response:
        """crw's answer, read whole. AnswerTooLarge as soon as it is over `limit` bytes."""
        async with self.client.stream(method, f"{self.base}{path}", headers=self.headers, json=body,
                                      timeout=timeout) as r:
            content = bytearray()
            async for chunk in r.aiter_bytes():
                if len(content) + len(chunk) > limit:
                    raise AnswerTooLarge(what, limit)
                content += chunk
        return httpx.Response(r.status_code, content=bytes(content), request=r.request)

    async def scrape(self, url: str, raw: bool = False, renderer: str | None = None,
                     wait_for: int | None = None) -> Page:
        """`renderer` pins crw to one renderer (camoufox), `wait_for` waits that many ms after
        the page loads for client-side content."""
        body: dict = {"url": url, "formats": ["rawHtml"] if raw else ["markdown"]}
        if renderer:
            body["renderer"] = renderer
        if wait_for:
            body["waitFor"] = wait_for
        try:
            r = await self._ask("POST", "/v1/scrape", "the page", CRW_ANSWER_MAX, 130, body)
        except AnswerTooLarge as exc:
            return Page(url, reason=FAILED, error=str(exc))
        try:
            d = r.json()
        except ValueError:
            return _invalid_reply(url, "crw", r.status_code)
        if not isinstance(d, dict):
            return _invalid_reply(url, "crw", r.status_code)
        data = d.get("data") or {}
        meta = data.get("metadata") or {}
        error = "" if d.get("success", r.is_success) else _scrub(str(d.get("error") or f"crw answered {r.status_code}"))
        # crw's v1 API names the address a redirect led to in a warning only.
        warnings = data.get("warnings")
        warnings = [*(warnings if isinstance(warnings, list) else []), data.get("warning"), d.get("warning")]
        landed = next((w.removeprefix("redirected_to:").strip() for w in warnings
                       if isinstance(w, str) and w.startswith("redirected_to:")), "")
        status = _int(meta.get("statusCode")) or _int(meta.get("status_code"))
        if not status:
            # Without a status of the site's, crw's own answer stands in only as a refusal word:
            # crw's own 404 (a route it does not have) or 500 is not the page being gone.
            status = r.status_code if not error or r.status_code in BLOCK_STATUS else 0
        page = Page(url, status=status, title=str(meta.get("title") or ""), markdown=data.get("markdown") or "",
                    raw=data.get("rawHtml") or data.get("html") or "",
                    content_type=str(data.get("contentType") or meta.get("contentType") or ""),
                    via=f"crw/{meta.get('renderedWith') or meta.get('renderer') or '?'}", error=error[:300],
                    landed=str(meta.get("url") or meta.get("finalUrl") or landed),
                    description=_text(meta.get("description") or meta.get("ogDescription")),
                    language=_text(meta.get("language")))
        if re.match(r"\s*pdf_scanned\b", error):
            # The PDF downloaded, but it is page images with no text: not a refusal.
            page.reason = "pdf_scanned"
            return page
        if re.match(r"\s*pdf_too_large\b", error):
            page.reason, page.error = PDF_TOO_LARGE, "the PDF is too large to read"
            return page
        target = _int(meta.get("statusCode")) or _int(meta.get("status_code"))
        if error and backend_busy(r.status_code, target, error):
            page.reason = BACKEND_BUSY
            return page
        page.blocked = looks_blocked(status, page.markdown or page.raw, error)
        if page.blocked:
            page.error = page.error or f"blocked ({status})"
        return page

    async def crawl(self, url: str, limit: int, depth: int, poll_seconds: float = 120) -> list[dict]:
        return (await self.crawl_job(url, limit, depth, poll_seconds))[1]

    async def crawl_job(self, url: str, limit: int, depth: int,
                        poll_seconds: float = 120) -> tuple[str, list[dict]]:
        """(crw's final status, or "timeout" when polling ran out, and the pages so far). Each page
        has `url` (where the crawl asked), `landed` (where it ended, after redirects) and
        `status` and `markdown`. Cancelling the caller cancels crw's job too."""
        start = asyncio.ensure_future(self._start(url, limit, depth))
        try:
            job = await asyncio.shield(start)
        except asyncio.CancelledError:
            await asyncio.shield(self._cancel_start(start))
            raise
        loop = asyncio.get_running_loop()
        deadline = loop.time() + poll_seconds
        status = "timeout"
        try:
            while True:
                resp = await self._ask("GET", f"/v1/crawl/{job}", "the crawl", CRW_CRAWL_MAX, 30)
                resp.raise_for_status()
                s = resp.json()
                if not isinstance(s, dict):
                    raise ValueError("crw's crawl status is not an object")
                done = s.get("status") in ("completed", "failed", "cancelled")
                if done or loop.time() > deadline:
                    status = str(s["status"]) if done else "timeout"
                    break
                await asyncio.sleep(2)
        except BaseException:
            # Cancelled, or polling failed (an error answer, a body of the wrong shape): crw's
            # job would otherwise go on crawling with nobody to read it.
            await asyncio.shield(self._cancel(job))
            raise
        if status == "timeout":
            await self._cancel(job)
        pages = []
        for p in s.get("data") or []:
            if not isinstance(p, dict):
                continue
            meta = p.get("metadata") if isinstance(p.get("metadata"), dict) else {}
            source = str(meta.get("sourceURL") or meta.get("url") or "")
            pages.append({"url": source, "landed": str(meta.get("url") or source),
                          "status": _int(meta.get("statusCode")) or _int(meta.get("status_code")) or 200,
                          "markdown": str(p.get("markdown") or "")})
        return status, pages

    async def _start(self, url: str, limit: int, depth: int) -> str:
        r = await self._ask("POST", "/v1/crawl", "crw's answer", CRW_ANSWER_MAX, 30, {
            "url": url, "limit": limit, "maxDepth": depth, "scrapeOptions": {"formats": ["markdown"]}})
        r.raise_for_status()
        job = r.json().get("id")
        if not job:
            raise RuntimeError(_scrub(f"crw did not start a crawl: {r.text[:200]}"))
        return job

    async def _cancel_start(self, start: asyncio.Future) -> None:
        """Cancel a crawl that crw may have taken on, though its id has not arrived yet."""
        try:
            async with asyncio.timeout(CANCEL_SECONDS):
                job = await start
        except (TimeoutError, httpx.HTTPError, RuntimeError, ValueError, AttributeError):
            return              # it did not start, or crw does not say
        await self._cancel(job)

    async def _cancel(self, job: str) -> None:
        try:
            # Only the answer's head is waited for.
            async with (asyncio.timeout(CANCEL_SECONDS),
                        self.client.stream("DELETE", f"{self.base}/v1/crawl/{job}", headers=self.headers)):
                pass
        except (httpx.HTTPError, TimeoutError):
            pass

    @staticmethod
    def map_seconds(timeout: float) -> int:
        """The time crw is given for a map: whole seconds, and enough to look at all."""
        return max(3, int(timeout))

    @classmethod
    def map_ends(cls, timeout: float) -> float:
        """Seconds after which crw stops looking for links and answers with those it has."""
        return cls.map_seconds(timeout) - 2

    async def map(self, url: str, limit: int = 200, timeout: float = 60) -> list[str]:
        """The site's links, or those found by map_ends(). Without `timeout` in the request crw goes
        on for 120 s, and hanging up on it loses every link."""
        r = await self._ask("POST", "/v1/map", "the map", CRW_ANSWER_MAX, timeout,
                            {"url": url, "limit": limit, "timeout": self.map_seconds(timeout)})
        r.raise_for_status()
        d = r.json()
        links = d.get("links") or (d.get("data") or {}).get("links") or []
        return [x if isinstance(x, str) else x.get("url", "") for x in links][:limit]


def _text(value) -> str:
    """A metadata field as one short line ("" for a list, a number or nothing)."""
    return " ".join(value.split())[:500] if isinstance(value, str) else ""


def _int(value) -> int:
    """A status field as a number; 0 for "error", None or anything else that is not one."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


# The most of a trawl answer that is kept, its byte map (below) left out.
TRAWL_ANSWER_MAX = 16 * 1024 * 1024
# The content types trawl decodes into `html` (its TEXT_CONTENT_MARKERS).
TEXT_TYPE = re.compile(r"^text/|html|xml|json|javascript|ecmascript|x-www-form-urlencoded")
BYTE_MAP = b'"body":{"0":'


async def without_byte_map(chunks: AsyncIterator[bytes], limit: int) -> bytes | None:
    """trawl's answer without its `body` field, or None when the rest is over `limit` bytes.

    Beside `html`, trawl sends the page's bytes as an object with one key a byte,
    {"0":37,"1":80,...}: 14 times the page's size as JSON, and about 180 times as a Python dict (a
    13 MB PDF took 2.3 GB). Nothing here reads it, so it is dropped as it arrives, never held or
    parsed. The marker's bare quotes cannot occur inside a JSON string, and the map holds only
    digits, so its first "}" ends it."""
    kept, held, skipping = bytearray(), b"", False
    async for chunk in chunks:
        data, pos, held = held + chunk, 0, b""
        while pos < len(data):
            if skipping:
                end = data.find(b"}", pos)
                if end < 0:
                    break
                skipping, pos = False, end          # the "}" closes the empty object kept below
            start = data.find(BYTE_MAP, pos)
            if start < 0:
                # The marker may be split over two chunks: hold back what could be its start.
                cut = max(pos, len(data) - len(BYTE_MAP) + 1)
                kept += data[pos:cut]
                held = data[cut:]
                break
            kept += data[pos:start] + b'"body":{'
            skipping, pos = True, start + len(BYTE_MAP)
        if len(kept) > limit:
            return None
    return bytes(kept + held)


class Trawl:
    def __init__(self, base: str, client: httpx.AsyncClient, key: str | None = None):
        self.base, self.client = base.rstrip("/"), client
        self.headers = {"Authorization": f"Bearer {key}"} if key else {}

    async def scrape(self, url: str, proxy: str | None = None) -> Page:
        body: dict = {"url": url, "maxTimeout": 75000}
        if proxy:
            body["proxy"] = proxy
        async with self.client.stream("POST", f"{self.base}/scrape", headers=self.headers, json=body,
                                      timeout=100) as r:
            answer = await without_byte_map(r.aiter_bytes(), TRAWL_ANSWER_MAX)
        if answer is None:
            return Page(url, reason=FAILED, error=f"the page is over {TRAWL_ANSWER_MAX >> 20} MiB, too large to read")
        try:
            d = json.loads(answer)
        except ValueError:
            return _invalid_reply(url, "trawl", r.status_code)
        del answer
        if not isinstance(d, dict):
            return _invalid_reply(url, "trawl", r.status_code)
        html = d.get("html") or d.get("content") or ""
        # A pool-saturated trawl (429) answers with FlareSolverr's envelope, {"status": "error", ...}:
        # a failed step like any other, so the next tool or lane gets its turn.
        failed = not html or d.get("status") == "error"
        # trawl's own HTTP status is not the site's: a failed scrape answers 500 without one of
        # the site's, and that 500 must not be reported as the page's status (as for crw).
        status = (_int(d.get("statusCode")) or _int(d.get("status"))
                  or (r.status_code if not failed or r.status_code in BLOCK_STATUS else 0))
        error = _scrub(str(d.get("error") or d.get("message") or f"trawl answered {r.status_code}")) if failed else ""
        via = f"trawl/tier{d.get('tier', '?')}"
        # trawl gives a file it recognizes no `html`, only its type; one declared as text comes decoded.
        kind = _text(d.get("contentType")).split(";")[0].strip().lower()
        file = (not html and not d.get("error") and r.is_success and kind and not TEXT_TYPE.search(kind))
        if file or (not error and binary_body(html)):
            landed = str(d.get("url") or "")
            if status in BLOCK_STATUS:  # still the site refusing, whatever its body holds
                return Page(url, status=status, via=via, landed=landed, blocked=True, error=f"blocked ({status})")
            return Page(url, status=status, via=via, landed=landed, reason=FAILED,
                        error=f"the site sent a file, not a page ({kind[:60] if file else 'binary content'} trawl cannot read)")
        title = html_title(html)
        page = Page(url, status=status, title=title, raw=html, via=via, error=error[:300],
                    landed=str(d.get("url") or ""))
        target = _int(d.get("statusCode")) or _int(d.get("status"))
        if error and backend_busy(r.status_code, target, error):
            # trawl's browser pool is full: Bilatu is busy, the site said nothing.
            page.reason = BACKEND_BUSY
            return page
        page.blocked = looks_blocked(status, html, error) or bool(TRAWL_REFUSED.search(error))
        if error and not page.blocked:
            page.reason = TIMEOUT if TIMEOUT_WORDS.search(error) else FAILED
        if page.blocked:
            page.error = page.error or f"blocked ({status})"
        return page


TAB_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


def _tab_path(tab: str) -> str:
    """The browser API's path of a tab. Anything else in an id would name another path."""
    if not TAB_ID.fullmatch(str(tab)):
        raise ValueError("not a tab id")
    return f"/tabs/{tab}"


# Windows of 75,000 characters that whole_snapshot reads of one page.
SNAPSHOT_WINDOWS = 6


def _window_tail(info: dict, at: int) -> str:
    """The snapshot's own last characters, with which camofox-browser ends every window of a long one,
    after a marker or a line break."""
    if not info["has_more"]:
        return ""
    marker = SNAPSHOT_MARKER.match(info["snapshot"], info["next_offset"] - at)
    return info["snapshot"][marker.end():] if marker else ""


SNAPSHOT_MARKER = re.compile(r"\n\[\.\.\. truncated at char \d+ of \d+\.[^\n]*\]\n")


class Camofox:
    """camofox-browser's REST API: tabs, accessibility snapshots with element refs, actions."""

    USER = "bilatu"

    def __init__(self, base: str, client: httpx.AsyncClient, key: str | None = None, user: str | None = None):
        self.base, self.client = base.rstrip("/"), client
        # camofox-browser keeps one browser context (cookies, storage) per user id: the browse
        # tools share USER; each automatic fetch gets a throwaway id of its own (drop_session).
        self.user = user or self.USER
        # camofox-browser's API key (CAMOFOX_API_KEY), sent on every call.
        self.headers = {"Authorization": f"Bearer {key}"} if key else {}
        self.pdf_source = ""

    async def _post(self, path: str, body: dict, timeout: float = 60) -> dict:
        r = await self.client.post(f"{self.base}{path}", json={"userId": self.user, **body},
                                   headers=self.headers, timeout=timeout)
        r.raise_for_status()
        return r.json() if r.content else {}

    async def open(self, url: str, session: str) -> str:
        d = await self._post("/tabs", {"sessionKey": session, "url": url}, timeout=90)
        tab = d.get("tabId") or d.get("id")
        if not tab:
            raise RuntimeError("camofox-browser did not return a tab")
        try:
            await self._post(f"{_tab_path(tab)}/wait", {"timeout": 15000}, timeout=30)
        except httpx.HTTPError:
            pass
        except BaseException:
            # Cancelled (a deadline) after the tab exists: close it, the caller never got its id.
            await asyncio.shield(self._close_quietly(str(tab)))
            raise
        return str(tab)

    async def _close_quietly(self, tab: str) -> None:
        try:
            await self.close(tab)
        except (httpx.HTTPError, ValueError):       # or an id that is not one
            pass

    async def drop_session(self) -> None:
        """Close this user id's browser context, its cookies and downloads (never USER's)."""
        if self.user == self.USER:
            return
        try:
            await self.client.request("DELETE", f"{self.base}/sessions/{self.user}", headers=self.headers, timeout=30)
        except httpx.HTTPError:
            pass

    async def snapshot_all(self, tab: str, pages: int = 4) -> tuple[str, str, bool]:
        """Up to `pages` windows of the tab's snapshot, joined, the URL it is on, and whether that
        is the whole snapshot (False when the window cap was reached or a later window failed)."""
        info = await self.whole_snapshot(tab, pages, automatic=True)
        return info["snapshot"], info["url"], info["whole"]

    async def snapshot(self, tab: str, offset: int = 0) -> tuple[str, str]:
        """The tab's snapshot and the URL it is on."""
        info = await self.snapshot_info(tab, offset)
        return info["snapshot"], info["url"]

    async def snapshot_info(self, tab: str, offset: int = 0) -> dict:
        """One window of the tab's snapshot: `snapshot`, the `url` it is on, its `title` when the
        backend gives one (camofox-browser does not: see title()), and `has_more` with `next_offset`
        when the snapshot goes on. `total` and `count` (characters, refs) tell two snapshots apart."""
        r = await self.client.get(f"{self.base}{_tab_path(tab)}/snapshot",
                                  params={"userId": self.user, "offset": offset}, headers=self.headers, timeout=60)
        r.raise_for_status()
        d = r.json()
        if not isinstance(d, dict):
            raise ValueError("camofox-browser's snapshot is not an object")
        nxt = d.get("nextOffset")
        has_more = bool(d.get("hasMore")) and isinstance(nxt, int) and nxt > offset
        info = {"snapshot": str(d.get("snapshot") or d.get("tree") or ""), "url": str(d.get("url") or ""),
                "title": str(d.get("title") or ""), "has_more": has_more,
                "last": not d.get("hasMore"),
                "total": _int(d.get("totalChars")), "count": _int(d.get("refsCount"))}
        if has_more:
            info["next_offset"] = nxt
        return info

    async def whole_snapshot(self, tab: str, windows: int = SNAPSHOT_WINDOWS, *, automatic: bool = False) -> dict:
        """The tab's snapshot with its windows put back together, as snapshot_info gives one, and
        `whole`: False when it is longer than `windows` windows, or kept changing while it was read.
        camofox-browser takes a new snapshot for every window and forgets the last one's refs, so the
        windows of a page that changed in between do not fit together: read again, once. A change that
        leaves the length and the end alone goes unseen, so `windows` (offset, hash) lets window_is
        check one before its refs are used. Automatic reads need no refs and keep the
        longest consistent prefix if neither attempt finishes."""
        best = None
        for _ in range(2):
            try:
                first = info = await self.snapshot_info(tab)
            except (httpx.HTTPError, ValueError):
                if best is None:
                    raise
                return best
            if best is not None and first["url"] != best["url"]:
                return best
            parts, seen, at, tail = [], [(0, hash(info["snapshot"]))], 0, _window_tail(info, 0)
            # Also accept independent lines without a marker, repeated tail or total size.
            plain = automatic and first["has_more"] and not tail and not first["total"]
            while info["has_more"] and len(parts) < windows - 1:
                parts.append(info["snapshot"] if plain else info["snapshot"][:info["next_offset"] - at])
                at = info["next_offset"]
                try:
                    info = await self.snapshot_info(tab, at)
                except (httpx.HTTPError, ValueError):
                    if not automatic:
                        raise
                    info = None
                if (info is None or info["url"] != first["url"] or info["total"] != first["total"]
                        or (not automatic and info["count"] != first["count"])
                        or (not plain and not info["snapshot"].endswith("\n" + tail))):
                    if automatic:
                        prefix = ("\n" if plain else "").join(parts)
                        if best is None or len(prefix) > len(best["snapshot"]):
                            best = {**first, "snapshot": prefix, "whole": False}
                        if info is None or info["url"] != first["url"]:
                            return best
                    break
                seen.append((at, hash(info["snapshot"])))
            else:
                if plain:
                    parts.append(info["snapshot"])
                elif info["has_more"]:
                    parts.append(info["snapshot"][:info["next_offset"] - at])
                elif not parts:
                    parts.append(info["snapshot"])
                else:
                    chunk = info["snapshot"][:-len(tail) - 1]
                    missing = first["total"] - at - len(chunk)
                    parts.append(chunk + (tail[-missing:] if missing > 0 else ""))
                text = ("\n" if plain else "").join(parts)
                if not info["last"] and best is not None and len(best["snapshot"]) > len(text):
                    return best
                return {**info, "snapshot": text, "whole": info["last"], "windows": seen}
        if best is not None:
            return best
        info = await self.snapshot_info(tab)
        text = info["snapshot"][:info["next_offset"]] if info["has_more"] else info["snapshot"]
        return {**info, "snapshot": text, "whole": info["last"], "windows": []}

    async def window_is(self, tab: str, window: tuple[int, int]) -> bool:
        """Whether one of whole_snapshot's windows still reads the same. The browser's refs are then the
        ones in it: this snapshot is the last it took."""
        return hash((await self.snapshot_info(tab, window[0]))["snapshot"]) == window[1]

    async def act(self, tab: str, action: str, **kw) -> None:
        paths = {"click": "click", "type": "type", "press": "press", "scroll": "scroll",
                 "navigate": "navigate", "back": "back", "forward": "forward", "refresh": "refresh"}
        if action not in paths:
            raise ValueError(f"unknown action {action!r}; one of {', '.join(paths)}")
        await self._post(f"{_tab_path(tab)}/{paths[action]}", {k: v for k, v in kw.items() if v is not None})
        try:
            await self._post(f"{_tab_path(tab)}/wait", {"timeout": 10000}, timeout=20)
        except httpx.HTTPError:
            pass

    async def screenshot(self, tab: str) -> bytes:
        r = await self.client.get(f"{self.base}{_tab_path(tab)}/screenshot", params={"userId": self.user},
                                  headers=self.headers, timeout=60)
        r.raise_for_status()
        return r.content

    async def close(self, tab: str, check: bool = False) -> None:
        """Close a tab; raises httpx.HTTPStatusError when camofox-browser says it did not. camofox
        answers 200 to a DELETE of a tab it does not have, so with `check` the tab is looked up
        first (GET /tabs/<id>/stats, 404 for a tab this user id does not have) and that 404 raised."""
        if check:
            r = await self.client.get(f"{self.base}{_tab_path(tab)}/stats", params={"userId": self.user},
                                      headers=self.headers, timeout=30)
            r.raise_for_status()
        r = await self.client.request("DELETE", f"{self.base}{_tab_path(tab)}", json={"userId": self.user},
                                      headers=self.headers, timeout=30)
        r.raise_for_status()

    async def title(self, tab: str) -> str:
        """The tab's document.title, or "" when it has none or the browser cannot say: camofox's
        snapshot carries no title."""
        try:
            value = await self.evaluate(tab, "document.title", 5000)
        except (httpx.HTTPError, RuntimeError, ValueError):
            return ""
        return " ".join(value.split())[:300] if isinstance(value, str) else ""

    async def evaluate(self, tab: str, expression: str, timeout_ms: int = 30000):
        d = await self._post(f"{_tab_path(tab)}/evaluate", {"expression": expression, "timeout": timeout_ms},
                             timeout=timeout_ms / 1000 + 15)
        if d.get("truncated"):
            raise RuntimeError("camofox-browser cut the result")
        if d.get("ok") is False:
            raise RuntimeError(str(d.get("error") or "evaluate failed")[:200])
        return d.get("result")

    async def pdf_bytes(self, tab: str, max_bytes: int, timeout_ms: int = 30000) -> tuple[bytes, str]:
        """The PDF the tab shows in Firefox's viewer and the URL it came from, read in pieces under
        camofox-browser's 1 MiB evaluate cap: pdf.js's own copy of the document (its size checked
        first), or the URL fetched again in the page, streamed and cut off at `max_bytes`. The
        page is untrusted, so every size it reports is checked here again."""
        import base64
        size = await self.evaluate(tab, PDF_LOAD.replace("MAX_BYTES", str(int(max_bytes))), timeout_ms)
        if not isinstance(size, dict) or size.get("error"):
            raise RuntimeError(str((size or {}).get("error") if isinstance(size, dict) else "no PDF in the tab"))
        cap = (max_bytes + 2) // 3 * 4
        length = size.get("length")
        if type(length) is not int or not 0 < length <= cap:
            raise RuntimeError("the tab reported an impossible PDF size")
        chunks = []
        try:
            for offset in range(0, length, PDF_CHUNK):
                part = await self.evaluate(tab, f"window.__bilatuPdf.slice({offset}, {offset + PDF_CHUNK})",
                                           timeout_ms)
                if not isinstance(part, str) or len(part) != min(PDF_CHUNK, length - offset):
                    raise RuntimeError("the PDF changed while it was read")
                chunks.append(part)
        finally:
            try:
                await asyncio.shield(self.evaluate(tab, "delete window.__bilatuPdf, true", 5000))
            except (httpx.HTTPError, RuntimeError):
                pass
        data = base64.b64decode("".join(chunks), validate=True)
        if len(data) > max_bytes:
            raise RuntimeError(f"the PDF is over {max_bytes} bytes")
        # Where the bytes came from ("pdfjs" or "fetch"), for the live test.
        self.pdf_source = str(size.get("source") or "")
        return data, str(size.get("url") or "")


# Base64 characters per evaluate call: well under camofox-browser's 1 MiB result cap.
PDF_CHUNK = 700_000
# Puts the tab's PDF in window.__bilatuPdf as base64 and returns its length, where it came from and
# the URL, or {error}. Camoucat runs this in an isolated world that sees the page through Xrays,
# and reading a page-made typed array's elements over an Xray throws ("Accessing TypedArray data
# over Xrays is slow, and forbidden", homelab-ops #5972). So no element of a Uint8Array is read
# here: the bytes go into this world's Blob (its constructor copies them natively), FileReader
# encodes it, and only strings and numbers cross. Sizes come from native getters (byteLength,
# Blob size), which a page cannot override through an Xray; Python checks them all again.
# If pdf.js's copy cannot be read, the URL is fetched again in the page, streamed under the cap.
PDF_LOAD = r"""(async () => {
  const max = MAX_BYTES;
  const encode = async (blob, want) => {
    if (blob.size !== want) throw new Error('the PDF is ' + blob.size + ' bytes, not ' + want);
    const url = await new Promise((ok, fail) => {
      const r = new FileReader();
      r.onload = () => ok(String(r.result));
      r.onerror = () => fail(r.error || new Error('FileReader failed'));
      r.readAsDataURL(blob);
    });
    const comma = url.indexOf(',');
    if (comma < 0) throw new Error('FileReader gave no data');
    return url.slice(comma + 1);
  };
  const done = (b64, source) => {
    // Always written afresh: a value the page left there is never read.
    window.__bilatuPdf = b64;
    return {length: b64.length, source: source, url: location.href};
  };
  const msg = e => String(e && e.message || e).slice(0, 120);
  let why = '';
  try {
    const app = window.PDFViewerApplication || (window.wrappedJSObject || {}).PDFViewerApplication;
    for (let i = 0; app && !app.pdfDocument && i < 40; i++) await new Promise(r => setTimeout(r, 250));
    if (app && app.pdfDocument) {
      const info = await app.pdfDocument.getDownloadInfo();
      const size = Number(info && info.length);
      if (!(size > 0)) throw new Error('unknown size');
      if (size > max) return {error: 'the PDF is ' + size + ' bytes, over ' + max};
      const data = await app.pdfDocument.getData();
      if (!ArrayBuffer.isView(data)) throw new Error('pdf.js gave no bytes');
      const n = data.byteLength;
      if (n > max) return {error: 'the PDF is ' + n + ' bytes, over ' + max};
      if (!(n > 0)) throw new Error('pdf.js gave no bytes');
      return done(await encode(new Blob([data]), n), 'pdfjs');
    }
    why = 'no pdf.js document';
  } catch (e) { why = msg(e); }
  try {
    // location.href is where redirects already led: another redirect is refused, not followed.
    const r = await fetch(location.href, {credentials: 'include', redirect: 'error'});
    if (!r.ok || !r.body) {
      if (r.body) r.body.cancel().catch(() => {});
      return {error: 'the PDF answered ' + r.status + ' (pdf.js: ' + why + ')'};
    }
    if (Number(r.headers.get('content-length') || 0) > max) {
      r.body.cancel().catch(() => {});
      return {error: 'the PDF is over ' + max + ' bytes'};
    }
    const reader = r.body.getReader(), parts = [];
    let n = 0;
    for (;;) {
      const {done: end, value} = await reader.read();
      if (end) break;
      n += value.byteLength;
      if (n > max) { reader.cancel().catch(() => {}); return {error: 'the PDF is over ' + max + ' bytes'}; }
      parts.push(value);
    }
    if (n === 0) return {error: 'the PDF was empty (pdf.js: ' + why + ')'};
    return done(await encode(new Blob(parts), n), 'fetch');
  } catch (e) { return {error: 'pdf.js: ' + why + '; fetch: ' + msg(e)}; }
})()"""

# Accessibility-snapshot roles that are controls, not text.
_SNAP_SKIP = {"button", "combobox", "option", "textbox", "searchbox", "spinbutton", "checkbox", "radio",
              "switch", "slider", "img", "separator", "tab", "menuitem", "alert", "status", "progressbar"}
_SNAP_LINE = re.compile(r'^(\s*)- (/?[\w-]+)(?: "((?:[^"\\]|\\.)*)")?((?: \[[^\]]*\])*)(?::\s?(.*))?$')


def snapshot_markdown(snapshot: str) -> str:
    """Readable markdown from camofox-browser's accessibility snapshot: headings, paragraphs, list
    items and links' text; controls, refs and URLs dropped. Only the `main` landmark when the page
    has one with text."""
    lines = snapshot.splitlines()
    for i, line in enumerate(lines):
        m = _SNAP_LINE.match(line)
        if m and m.group(2) == "main":
            indent = len(m.group(1))
            body = [line]
            for rest in lines[i + 1:]:
                n = _SNAP_LINE.match(rest)
                if n and len(n.group(1)) <= indent:
                    break
                body.append(rest)
            if len(body) > 3:
                lines = body
            break
    out: list[str] = []
    skip_below: int | None = None
    for line in lines:
        m = _SNAP_LINE.match(line)
        if not m:
            continue
        indent, role, name, attrs, value = len(m.group(1)), m.group(2), m.group(3), m.group(4) or "", m.group(5)
        if skip_below is not None and indent > skip_below:
            continue
        skip_below = None
        if role in _SNAP_SKIP or role.startswith("/"):
            skip_below = indent
            continue
        text = (value or "").strip()
        if text.startswith('"') and text.endswith('"') and len(text) > 1:
            text = text[1:-1].replace('\\"', '"')
        name = (name or "").replace('\\"', '"')
        if role == "heading":
            level = re.search(r"level=(\d)", attrs)
            words = name or text
            if words:
                out.append("\n" + "#" * int(level.group(1) if level else 2) + " " + words + "\n")
        elif role in ("paragraph", "text", "strong", "emphasis", "time", "code", "cell", "blockquote"):
            words = text or name
            if words:
                out.append(words + ("\n" if role == "paragraph" else ""))
        elif role == "listitem":
            out.append("\n- " + (text or name))
        elif role == "link":
            if name:
                out.append(name)
        elif text or name:
            out.append(text or name)
    md = " ".join(out)
    md = re.sub(r"(?<![ \t])[ \t]++\n", "\n", re.sub(r"\n[ \t]+", "\n", md))
    return re.sub(r"\n{3,}", "\n\n", md).strip() + "\n"


_URL = re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s'\"<>()]+")
# A sidecar named by host and port alone, as httpx and proxies print it ("crw:3000").
_HOST_PORT = re.compile(r"\b(?=[a-zA-Z0-9.-]*[a-zA-Z])[a-zA-Z0-9][a-zA-Z0-9.-]*:\d{2,5}\b|"
                        r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d{2,5})?\b|\[[0-9a-fA-F:.]{2,45}\](?::\d{2,5}\b)?")


def _scrub(text: str) -> str:
    """Drop every URL and host:port from text a backend or an exception echoes back: those name
    Bilatu's sidecars and their proxies (and sometimes credentials), never anything the caller
    needs. An error message is short; of a longer text the start says enough."""
    text = re.sub(r"//[^/@\s]*@", "//***@", text[:2000])
    return _HOST_PORT.sub("<host>", _URL.sub("<url>", text))
