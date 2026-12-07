"""Thin clients for the services Bilatu sits on: Degoog, crw, trawl and camofox-browser."""
from __future__ import annotations

import html as html_lib
import re
from dataclasses import dataclass, field

import httpx

# Words a wall puts near the top of the page it serves instead of the content.
BLOCK_WORDS = re.compile(
    r"just a moment|attention required|verify you are (a )?human|are you a robot|robot or human|"
    r"unusual traffic|access denied|pardon our interruption|px-captcha|captcha-delivery|"
    r"enable javascript and cookies|request unsuccessful|sorry, you have been blocked|"
    r"checking your browser|performing security verification|blocked by network security|"
    r"vercel security checkpoint|ddos-guard|making sure you(?:'|\u2019)re not a bot|"
    r"please enable js and disable any ad ?blocker|incapsula incident id|why have i been blocked|"
    r"press (?:and|&) hold|checking if the site connection is secure|one more step",
    re.I,
)
# Markup only a challenge or interstitial carries. Ordinary pages behind the same walls load some
# of the walls' scripts too (Cloudflare's challenge-platform beacon, say), so these count only on
# a page with little text of its own.
CHALLENGE_MARKUP = re.compile(
    r"_cf_chl_opt|cf-chl-|cf_chl_|/cdn-cgi/challenge-platform/h/|captcha-delivery\.com|"
    r"px-captcha|_Incapsula_Resource|awswaf|aws-waf-token|sgcaptcha|ddos-guard\.net|"
    r"id=\"anubis_|within\.website/x/cmd/anubis|vercel-challenge|kpsdk|geo\.captcha-delivery",
    re.I,
)
# A page that is only a "turn JavaScript on" notice: the content never rendered.
NEEDS_JS = re.compile(
    r"enable javascript|javascript is (?:required|disabled|not enabled)|turn (?:on )?javascript|"
    r"requires javascript|you need javascript|doesn(?:'|\u2019)t work properly without javascript|"
    r"loading\.\.\.",
    re.I,
)
BLOCK_STATUS = {401, 403, 407, 429, 503}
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
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)          # markdown images
    text = re.sub(r"\]\([^)]*\)", "]", text)                     # markdown link targets
    text = re.sub(r"https?://\S+", " ", text)
    return len(re.findall(r"\w", text))


# How a browser shows a JSON or plain-text response: a document whose body is one <pre>.
BROWSER_TEXT_VIEW = re.compile(r"<body[^>]*>\s*<pre[^>]*>(.*?)</pre>\s*(?:<div[^>]*></div>\s*)*</body>", re.S | re.I)


def not_html(content_type: str, body: str, html: str = "") -> bool:
    """A body that is data, not a page: declared JSON, XML, a feed or plain text, a body that
    parses as JSON whatever was declared, or a browser's view of a text response (trawl renders
    in a browser). Data is content however short (an IP echo, a status)."""
    ct = content_type.split(";")[0].strip().lower()
    if ct and ct != "text/html" and not ct.endswith("+html") and ct != "application/xhtml+xml":
        return True
    if html and (m := BROWSER_TEXT_VIEW.search(html[:200000])) and m.group(1).strip():
        return True
    stripped = body.strip()
    if stripped[:1] in "{[" and stripped[-1:] in "}]":
        import json
        try:
            json.loads(stripped)
            return True
        except ValueError:
            pass
    return False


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
    if chars < min_chars:
        return f"empty page ({status or 'no status'}, {chars} characters)"
    if chars < 600 and NEEDS_JS.search(body[:4000] + html[:20000]):
        return f"empty page ({status or 'no status'}: it needs JavaScript)"
    return ""


HTMLISH = re.compile(r"(?i)<!doctype html|<html\b|<body\b|<head\b")


def html_text(html: str) -> str:
    """Plain text from HTML: scripts and styles dropped, tags stripped."""
    import html as h
    html = re.sub(r"(?is)<(script|style|noscript|svg|template|head)[^>]*>.*?</\1>", " ", html)
    html = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h[1-6]|tr|section|article)>", "\n", html)
    text = h.unescape(re.sub(r"<[^>]+>", " ", html))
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


class Degoog:
    def __init__(self, base: str, client: httpx.AsyncClient):
        self.base, self.client = base.rstrip("/"), client

    async def search(self, query: str, kind: str = "web") -> list[dict]:
        r = await self.client.get(f"{self.base}/api/search", params={"q": query, "type": kind},
                                  headers={"Accept": "application/json"}, timeout=45)
        r.raise_for_status()
        rows = r.json().get("results") or []
        return [{"title": str(x.get("title", "")), "url": str(x.get("url", "")),
                 "snippet": str(x.get("snippet") or x.get("content") or ""),
                 "engines": list(x.get("sources") or [])} for x in rows if x.get("url")]


class SearXNG:
    """A SearXNG instance's JSON API (`format=json` must be enabled in its settings.yml). Degoog
    serves the same shape in its compatibility mode."""

    CATEGORIES = {"web": "general", "news": "news", "images": "images"}

    def __init__(self, base: str, client: httpx.AsyncClient):
        self.base, self.client = base.rstrip("/"), client

    async def search(self, query: str, kind: str = "web") -> list[dict]:
        r = await self.client.get(f"{self.base}/search",
                                  params={"q": query, "format": "json",
                                          "categories": self.CATEGORIES.get(kind, "general")},
                                  headers={"Accept": "application/json"}, timeout=45)
        r.raise_for_status()
        rows = r.json().get("results") or []
        return [{"title": str(x.get("title", "")), "url": str(x.get("url", "")),
                 "snippet": str(x.get("content") or x.get("snippet") or ""),
                 "engines": list(x.get("engines") or ([x["engine"]] if x.get("engine") else []))}
                for x in rows if x.get("url")]


class Crw:
    def __init__(self, base: str, client: httpx.AsyncClient):
        self.base, self.client = base.rstrip("/"), client

    async def scrape(self, url: str, raw: bool = False) -> Page:
        body = {"url": url, "formats": ["rawHtml"] if raw else ["markdown"]}
        r = await self.client.post(f"{self.base}/v1/scrape", json=body, timeout=130)
        try:
            d = r.json()
        except ValueError:
            return Page(url, status=r.status_code, error=f"crw answered {r.status_code}")
        data = d.get("data") or {}
        meta = data.get("metadata") or {}
        status = int(meta.get("statusCode") or meta.get("status_code") or r.status_code or 0)
        error = "" if d.get("success", r.is_success) else _scrub(str(d.get("error") or f"crw answered {r.status_code}"))
        page = Page(url, status=status, title=str(meta.get("title") or ""), markdown=data.get("markdown") or "",
                    raw=data.get("rawHtml") or data.get("html") or "",
                    content_type=str(data.get("contentType") or meta.get("contentType") or ""),
                    via=f"crw/{meta.get('renderedWith') or meta.get('renderer') or '?'}", error=error[:300],
                    landed=str(meta.get("url") or meta.get("finalUrl") or ""))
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
        `markdown`. Cancelling the caller cancels crw's job too."""
        import asyncio
        r = await self.client.post(f"{self.base}/v1/crawl", json={
            "url": url, "limit": limit, "maxDepth": depth,
            "scrapeOptions": {"formats": ["markdown"]}}, timeout=30)
        r.raise_for_status()
        job = r.json().get("id")
        if not job:
            raise RuntimeError(f"crw did not start a crawl: {r.text[:200]}")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + poll_seconds
        status = "timeout"
        try:
            while True:
                resp = await self.client.get(f"{self.base}/v1/crawl/{job}", timeout=30)
                resp.raise_for_status()
                s = resp.json()
                if not isinstance(s, dict):
                    raise ValueError("crw's crawl status is not an object")
                done = s.get("status") in ("completed", "failed", "cancelled")
                if done or loop.time() > deadline:
                    status = str(s["status"]) if done else "timeout"
                    break
                await asyncio.sleep(2)
        except asyncio.CancelledError:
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
                          "markdown": str(p.get("markdown") or "")})
        return status, pages

    async def _cancel(self, job: str) -> None:
        try:
            await self.client.delete(f"{self.base}/v1/crawl/{job}", timeout=10)
        except httpx.HTTPError:
            pass

    async def map(self, url: str, limit: int = 200, timeout: float = 60) -> list[str]:
        r = await self.client.post(f"{self.base}/v1/map", json={"url": url, "limit": limit}, timeout=timeout)
        r.raise_for_status()
        d = r.json()
        links = d.get("links") or (d.get("data") or {}).get("links") or []
        return [x if isinstance(x, str) else x.get("url", "") for x in links][:limit]


class Trawl:
    def __init__(self, base: str, client: httpx.AsyncClient):
        self.base, self.client = base.rstrip("/"), client

    async def scrape(self, url: str, proxy: str | None = None) -> Page:
        body: dict = {"url": url, "maxTimeout": 75000}
        if proxy:
            body["proxy"] = proxy
        r = await self.client.post(f"{self.base}/scrape", json=body, timeout=100)
        try:
            d = r.json()
        except ValueError:
            return Page(url, status=r.status_code, error=f"trawl answered {r.status_code}")
        html = d.get("html") or d.get("content") or ""
        status = int(d.get("status") or d.get("statusCode") or r.status_code or 0)
        error = "" if html else _scrub(str(d.get("error") or d.get("message") or f"trawl answered {r.status_code}"))
        match = re.search(r"<title\b[^>]*>(.*?)</title\s*>", html, re.I | re.S)
        title = " ".join(html_lib.unescape(match[1]).split()) if match else ""
        page = Page(url, status=status, title=title, raw=html, via=f"trawl/tier{d.get('tier', '?')}", error=error[:300],
                    landed=str(d.get("url") or ""))
        page.blocked = bool(error) or looks_blocked(status, html)
        if page.blocked:
            page.error = page.error or f"blocked ({status})"
        return page


class Camofox:
    """camofox-browser's REST API: tabs, accessibility snapshots with element refs, actions."""

    USER = "bilatu"

    def __init__(self, base: str, client: httpx.AsyncClient, key: str | None = None):
        self.base, self.client = base.rstrip("/"), client
        # camofox-browser's API key (CAMOFOX_API_KEY), sent on every call.
        self.headers = {"Authorization": f"Bearer {key}"} if key else {}

    async def _post(self, path: str, body: dict, timeout: float = 60) -> dict:
        r = await self.client.post(f"{self.base}{path}", json={"userId": self.USER, **body},
                                   headers=self.headers, timeout=timeout)
        r.raise_for_status()
        return r.json() if r.content else {}

    async def open(self, url: str, session: str) -> str:
        d = await self._post("/tabs", {"sessionKey": session, "url": url}, timeout=90)
        tab = d.get("tabId") or d.get("id")
        if not tab:
            raise RuntimeError("camofox-browser did not return a tab")
        try:
            await self._post(f"/tabs/{tab}/wait", {"timeout": 15000}, timeout=30)
        except httpx.HTTPError:
            pass
        return str(tab)

    async def snapshot(self, tab: str, offset: int = 0) -> tuple[str, str]:
        """The tab's snapshot and the URL it is on."""
        r = await self.client.get(f"{self.base}/tabs/{tab}/snapshot",
                                  params={"userId": self.USER, "offset": offset}, headers=self.headers, timeout=60)
        r.raise_for_status()
        d = r.json()
        return str(d.get("snapshot") or d.get("tree") or d), str(d.get("url") or "")

    async def act(self, tab: str, action: str, **kw) -> None:
        paths = {"click": "click", "type": "type", "press": "press", "scroll": "scroll",
                 "navigate": "navigate", "back": "back", "forward": "forward", "refresh": "refresh"}
        if action not in paths:
            raise ValueError(f"unknown action {action!r}; one of {', '.join(paths)}")
        await self._post(f"/tabs/{tab}/{paths[action]}", {k: v for k, v in kw.items() if v is not None})
        try:
            await self._post(f"/tabs/{tab}/wait", {"timeout": 10000}, timeout=20)
        except httpx.HTTPError:
            pass

    async def screenshot(self, tab: str) -> bytes:
        r = await self.client.get(f"{self.base}/tabs/{tab}/screenshot", params={"userId": self.USER},
                                  headers=self.headers, timeout=60)
        r.raise_for_status()
        return r.content

    async def close(self, tab: str) -> None:
        await self.client.request("DELETE", f"{self.base}/tabs/{tab}", json={"userId": self.USER},
                                  headers=self.headers, timeout=30)


def _scrub(text: str) -> str:
    """Drop credentials from any URL a backend echoes back."""
    return re.sub(r"//[^/@\s]*@", "//***@", text)
