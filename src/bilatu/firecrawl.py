"""Firecrawl-compatible endpoints: scrape, search, map and crawl in Firecrawl's v1 and v2 request
and response shapes, so a client or SDK that speaks Firecrawl works with its API URL pointed at
Bilatu and a Bilatu token as its API key.

Pages are read through Bilatu's lane ladder, so a scrape gets the same exits, blocked-page
detection, pacing and cache as /v1/fetch. What Bilatu has no counterpart for is accepted and left
out, with a `warning`: formats other than markdown, html, rawHtml and links (screenshots, JSON
extraction, summaries, change tracking), page actions, location and time filters. Usage is
reported as zero credits.

Errors carry fixed messages: what a backend said stays in Bilatu's log, never in a response."""
from __future__ import annotations

import asyncio
import hmac
import html as html_lib
import logging
import os
import re
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from urllib.parse import urldefrag, urljoin, urlsplit

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .backends import BACKEND_BUSY, GONE, TIMEOUT, Crw, html_title, readable_crawl_page
from .convert import off_loop
from .excerpt import excerpt
from .fetcher import PDF_UNREAD
from .htmlmd import html_markdown
from .engines import SearchDegraded
from .limits import CRAWLS_PER_TOKEN
from .guard import TargetRefused, check_landing, check_target, host_of, site_of
from .paths import MAX_PATTERN_CHARS, MAX_PATTERNS, PathFilter, PatternError, matching_links
from .search import host_matches

log = logging.getLogger("bilatu.firecrawl")

FORMATS = ("markdown", "html", "rawHtml", "links")
FETCHES_AT_ONCE = 4
MAX_SEARCH = 20
MAX_MAP = 1000
MAX_CRAWL_PAGES = 50
MAX_CRAWL_DEPTH = 3
CRAWL_KEEP_SECONDS = 3600
# Finished crawls kept, in all, and the characters of them for one token (four full ones).
CRAWLS_KEPT = 100
CRAWL_CHARS_PER_TOKEN = 12_000_000
# Path filters run Python regular expressions on the event loop: keep them small.
MAX_PATH_CHARS = 2048


class FirecrawlError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _error(status: int, message: str) -> Response:
    """Firecrawl's error shape: the SDKs read `error`."""
    return JSONResponse({"success": False, "error": message}, status_code=status,
                        headers={"Retry-After": "30"} if status == 503 else None)


def _int(body: dict, key: str, default: int, low: int, high: int) -> int:
    value = body.get(key, default)
    if value is None:
        return default
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise FirecrawlError(400, f"{key} must be a whole number")
    return max(low, min(value, high))


def _bool(body: dict, key: str, default: bool) -> bool:
    """An unset option that an SDK sends as null keeps its default."""
    value = body.get(key)
    return default if value is None else bool(value)


def _strings(body: dict, key: str) -> list[str]:
    value = body.get(key) or []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        raise FirecrawlError(400, f"{key} must be a list of strings")
    return [str(v).strip() for v in value if str(v).strip()]


def formats_of(options: dict, default: tuple[str, ...] = ("markdown",)) -> tuple[list[str], list[str]]:
    """(the formats Bilatu serves, the ones it does not) from Firecrawl's `formats`, whose items
    are names (v1, v2) or objects with a `type` (v2)."""
    raw = options.get("formats")
    if raw is None:
        return list(default), []
    if not isinstance(raw, list):
        raise FirecrawlError(400, "formats must be a list")
    names = []
    for item in raw:
        name = item.get("type") if isinstance(item, dict) else item
        if isinstance(name, str) and name and name not in names:
            names.append(name)
    return [n for n in names if n in FORMATS], [n for n in names if n not in FORMATS]


def _timeout_seconds(body: dict, default_ms: int) -> float:
    if not isinstance(body, dict):
        return default_ms / 1000
    try:
        ms = float(body.get("timeout") or default_ms)
    except (TypeError, ValueError):
        raise FirecrawlError(400, "timeout must be a number of milliseconds")
    return max(1.0, min(ms / 1000, 110.0))


def title_of(markdown: str, raw: str) -> str:
    if title := html_title(raw):
        return title[:300]
    m = re.search(r"(?m)^#{1,2}\s+(\S[^\n]*)", markdown or "")
    text = m.group(1).rstrip() if m else ""
    return (text.rstrip("#").rstrip() or text[:1])[:300]


META = re.compile(r"<meta\b[^<>]*>", re.I)
META_CONTENT = re.compile(r"""\scontent\s*=\s*(["'])(.*?)\1""", re.I | re.S)


def _meta(raw: str, *names: str) -> str:
    """A <meta name|property=...>'s content. Each tag's scan stops at the next "<", so hostile
    markup costs linear time."""
    tags = META.findall(raw or "")
    for name in names:
        named = re.compile(rf"""\s(?:name|property)\s*=\s*["']{re.escape(name)}["']""", re.I)
        for tag in tags:
            m = named.search(tag) and META_CONTENT.search(tag)
            if m and m.group(2).strip():
                return html_lib.unescape(m.group(2)).strip()[:500]
    return ""


def links_of(markdown: str, raw: str, base: str) -> list[str]:
    targets = re.findall(r"""<a\s[^<>]*href=["']([^"'#][^"']*)["']""", raw or "", re.I)
    targets += re.findall(r"(?<!!)\[[^\[\]]*\]\(\s*<?([^)\s>]+)", markdown or "")
    seen: dict[str, None] = {}
    for t in targets:
        try:
            link = urldefrag(urljoin(base, html_lib.unescape(t)))[0]
        except ValueError:
            continue
        if link.startswith(("http://", "https://")):
            seen.setdefault(link, None)
    return list(seen)


def _patterns(body: dict, key: str) -> list[str]:
    values = _strings(body, key)
    if len(values) > MAX_PATTERNS or any(len(v) > MAX_PATTERN_CHARS for v in values):
        raise FirecrawlError(400, f"{key} takes at most {MAX_PATTERNS} patterns of {MAX_PATTERN_CHARS} characters")
    return values


def _path_filter(body: dict) -> PathFilter:
    try:
        return PathFilter(_patterns(body, "includePaths"), _patterns(body, "excludePaths"))
    except PatternError as exc:
        raise FirecrawlError(400, f"a path pattern is not a regular expression: {exc}")


def _host_ok(url: str, base: str, subdomains: bool, external: bool) -> bool:
    if external:
        return True
    try:
        host = host_of(url)
    except ValueError:
        return False
    root = host_of(base).removeprefix("www.")
    if host.removeprefix("www.") == root:
        return True
    return subdomains and host.endswith("." + root)


@dataclass
class Crawl:
    id: str
    client: str
    url: str
    created: float = field(default_factory=time.time)
    status: str = "scraping"
    data: list[dict] = field(default_factory=list)
    error: str = ""
    coverage: dict = field(default_factory=dict)
    finished: float = 0.0
    task: asyncio.Task | None = None

    def end(self, status: str, error: str = "") -> None:
        if self.status == "scraping":
            self.status, self.error, self.finished = status, error, time.time()

    @property
    def chars(self) -> int:
        """About how much text the crawl's pages hold."""
        return sum(len(d.get("markdown", "")) + sum(map(len, d.get("links", ()))) for d in self.data)

    @property
    def expires(self) -> float:
        return (self.finished or time.time()) + CRAWL_KEEP_SECONDS


class Firecrawl:
    def __init__(self, state):
        self.state = state
        self.cfg = state.cfg
        self.crawls: dict[str, Crawl] = {}
        from .changes import Snapshots
        changes = self.cfg.changes_dir or (os.path.join(os.path.dirname(self.cfg.state_file) or ".", "changes")
                                           if self.cfg.state_file else None)
        self.snapshots = Snapshots(changes, self.cfg.max_chars)

    # --- shared ----------------------------------------------------------------------------

    @staticmethod
    async def body_of(request: Request) -> dict:
        try:
            body = await request.json()
        except (ValueError, RecursionError):
            raise FirecrawlError(400, "the body must be a JSON object")
        if not isinstance(body, dict):
            raise FirecrawlError(400, "the body must be a JSON object")
        return body

    async def document(self, url: str, formats: list[str], timeout: float, fresh: bool = False,
                       excerpt_requested: bool = False, tracking: bool = False) -> dict:
        """One page as a Firecrawl document. Raises FirecrawlError or TargetRefused when no lane
        returned it. Tracking accepts a 404 or 410 to record a removal, but an interrupted
        read must leave the previous snapshot intact."""
        want_raw = any(f in formats for f in ("html", "rawHtml"))
        want_md = "markdown" in formats or "links" in formats or not formats
        started = time.monotonic()

        async def read(raw: bool):
            left = timeout - (time.monotonic() - started)
            if left <= 0:
                raise FirecrawlError(408, f"timed out after {timeout:g} seconds")
            try:
                page = await asyncio.wait_for(self.state.fetcher.fetch(url, raw=raw, fresh=fresh), left)
            except asyncio.TimeoutError:
                raise FirecrawlError(408, f"timed out after {timeout:g} seconds")
            if tracking and page.interrupted:
                raise FirecrawlError(503, "the page read was interrupted; retry shortly")
            if not page.ok and page.reason == GONE:
                if tracking:
                    return page
                raise FirecrawlError(502, f"the site answered {page.status}: the page is gone")
            if not page.ok:
                # page.error can quote a backend: it goes to the log, not to the client.
                log.info("firecrawl scrape of %s failed: %s", site_of(url), page.error)
                if page.blocked:
                    raise FirecrawlError(403, "the site blocked every lane")
                if page.reason == "pdf_scanned":
                    raise FirecrawlError(422, "a scanned PDF with no text layer, and OCR did not read it")
                if page.reason in PDF_UNREAD:
                    raise FirecrawlError(422, page.error)       # Bilatu's own words
                if page.reason == BACKEND_BUSY:
                    # Bilatu's own browsers are all busy: the site refused nothing.
                    raise FirecrawlError(503, "the fetch backends are busy; retry shortly")
                if page.reason == TIMEOUT or "out of time" in (page.error or ""):
                    raise FirecrawlError(408, f"timed out after {timeout:g} seconds")
                raise FirecrawlError(502, "no lane returned the page")
            return page

        md_page = await read(False) if want_md else None
        raw_page = md_page if want_raw and md_page and md_page.raw else (await read(True) if want_raw else None)
        page = md_page or raw_page
        markdown = (md_page.markdown or html_markdown(md_page.raw)) if md_page else ""
        raw = raw_page.raw if raw_page else (md_page.raw if md_page else "")
        landed = page.landed or page.url
        size = len(markdown) + len(raw)
        doc: dict = {}
        if "markdown" in formats or not formats:
            doc["markdown"] = markdown
        if "html" in formats:
            doc["html"] = raw
        if "rawHtml" in formats:
            doc["rawHtml"] = raw
        if "links" in formats:
            doc["links"] = await off_loop(size, links_of, markdown, raw, landed)
        title = (page.title if excerpt_requested else "") or await off_loop(size, title_of, markdown, raw)
        meta = {"title": title, "sourceURL": url, "url": landed,
                "statusCode": page.status or 200}
        if desc := _meta(raw, "description", "og:description") or page.description:
            meta["description"] = desc
        if lang := (re.search(r"<html\b[^<>]*\slang=[\"']([^\"']+)", raw or "", re.I) or [None, ""])[1] or page.language:
            meta["language"] = lang
        if page.content_type:
            meta["contentType"] = page.content_type
        doc["metadata"] = meta
        return doc

    # --- POST /v1/scrape, /v2/scrape ---------------------------------------------------------

    async def scrape(self, body: dict, version: int, request: Request) -> dict:
        url = str(body.get("url") or "").strip()
        if not url:
            raise FirecrawlError(400, "url is required")
        if "://" not in url:
            url = "https://" + url
        formats, unsupported = formats_of(body)
        from .changes import options_of
        tracking = options_of(body, version)
        if tracking is not None:
            unsupported.remove("changeTracking")
            unsupported += [f"changeTracking mode {m}" for m in tracking["modes"] if m != "git-diff"]
            if "markdown" not in formats:
                formats.append("markdown")         # what is compared
        timeout = _timeout_seconds(body, 60000 if version == 2 else 30000)
        requested = any(key in body for key in ("query", "maxChars", "max_chars"))
        query = body.get("query", "")
        limit = body.get("maxChars", body.get("max_chars", self.cfg.max_chars))
        if not isinstance(query, str) or type(limit) is not int or limit <= 0:
            raise FirecrawlError(400, "query must be a string and maxChars a positive integer")
        if requested and "markdown" not in formats:
            formats.append("markdown")
        # A tracked scrape compares the page as it is now, never a cached copy.
        doc = await self.document(url, formats, timeout, fresh=body.get("maxAge") == 0 or tracking is not None,
                                  excerpt_requested=requested, tracking=tracking is not None)
        if tracking is not None:
            doc["changeTracking"] = self.snapshots.track(
                _owner(request), url, doc["markdown"], doc["metadata"]["statusCode"], tracking)
        if requested:
            doc["markdown"], doc["excerpt"] = await off_loop(
                len(doc["markdown"]), excerpt, doc["markdown"], query, min(limit, self.cfg.max_chars),
                doc["metadata"]["title"])
        out: dict = {"success": True, "data": doc}
        ignored = unsupported + [k for k in ("actions", "jsonOptions", "extract", "location") if body.get(k)]
        if ignored:
            doc["warning"] = out["warning"] = f"not supported by Bilatu, left out: {', '.join(ignored)}"
        return out

    # --- POST /v1/search, /v2/search ---------------------------------------------------------

    async def search(self, body: dict, version: int, request: Request) -> dict:
        timeout = _timeout_seconds(body, 60000)
        try:
            return await asyncio.wait_for(self._search(body, version, timeout), timeout)
        except asyncio.TimeoutError:
            raise FirecrawlError(408, f"timed out after {timeout:g} seconds")

    async def _search(self, body: dict, version: int, deadline_s: float) -> dict:
        started = time.monotonic()
        query = str(body.get("query") or "").strip()
        if not query:
            raise FirecrawlError(400, "query is required")
        limit = _int(body, "limit", 5, 1, MAX_SEARCH)
        raw_sources = body.get("sources") or ["web"]
        if not isinstance(raw_sources, list):
            raise FirecrawlError(400, "sources must be a list")
        sources = []
        for s in raw_sources:
            name = s.get("type") if isinstance(s, dict) else s
            if not isinstance(name, str):
                raise FirecrawlError(400, "each source must be a name or an object with a type")
            if name not in sources:
                sources.append(name)
        warnings = [f"{s} search is not supported by Bilatu" for s in sources if s not in ("web", "news")]
        warnings += [f"{k} is not supported by Bilatu" for k in ("location", "tbs", "country") if body.get(k)]

        include = _strings(body, "includeDomains")
        exclude = _strings(body, "excludeDomains")

        def keep(r: dict) -> bool:
            return ((not include or host_matches(r["url"], include))
                    and not (exclude and host_matches(r["url"], exclude)))

        async def rows_for(kind: str) -> list[dict]:
            rows = await self.state.search(query, 30 if (include or exclude) else max(limit, 10), kind)
            return [r for r in rows if keep(r)][:limit]

        options = body.get("scrapeOptions")
        options = {} if options is None else options
        if not isinstance(options, dict):
            raise FirecrawlError(400, "scrapeOptions must be an object")
        formats, unsupported = formats_of(options, default=())
        warnings += [f"format {f} is not supported by Bilatu" for f in unsupported]
        per_page = _timeout_seconds(options, 30000)
        gate = asyncio.Semaphore(FETCHES_AT_ONCE)

        async def enrich(item: dict) -> None:
            async with gate:
                # Each page gets what is left of the request's own timeout, at most its own.
                left = min(per_page, deadline_s - (time.monotonic() - started))
                try:
                    if left <= 0:
                        raise FirecrawlError(408, "timed out")
                    doc = await self.document(item["url"], formats, left)
                except (FirecrawlError, TargetRefused) as exc:
                    item.setdefault("metadata", {})["error"] = str(exc)[:200]
                    return
                except (httpx.HTTPError, OSError, ValueError, RuntimeError) as exc:
                    log.info("firecrawl search enrichment failed: %s", type(exc).__name__)
                    item.setdefault("metadata", {})["error"] = "no lane returned the page"
                    return
            item.update(doc)

        found: dict[str, list[dict]] = {}
        degraded: list[SearchDegraded] = []
        for kind in ("web", "news"):
            if kind in sources:
                try:
                    found[kind] = await rows_for(kind)
                except SearchDegraded as exc:
                    found[kind] = []
                    degraded.append(exc)
                    warnings.append(f"{kind} {exc}")
        if degraded and len(degraded) == len([k for k in ("web", "news") if k in sources]):
            raise degraded[0]         # nothing was found anywhere: an error, not an empty success
        web = [{"url": r["url"], "title": r["title"], "description": r["snippet"], "position": i + 1}
               for i, r in enumerate(found.get("web", []))]
        news = [{"url": r["url"], "title": r["title"], "snippet": r["snippet"], "position": i + 1}
                for i, r in enumerate(found.get("news", []))]
        if formats:
            await asyncio.gather(*(enrich(item) for item in web + news))

        if version == 1:
            # v1 has one list: web results, then news.
            out: dict = {"success": True, "data": web + news}
        else:
            data: dict = {}
            if "web" in sources:
                data["web"] = web
            if "news" in sources:
                data["news"] = news
            if "images" in sources:
                data["images"] = []
            out = {"success": True, "data": data, "creditsUsed": 0, "id": str(uuid.uuid4())}
        if warnings:
            out["warning"] = "; ".join(warnings)
        return out

    # --- POST /v1/map, /v2/map ---------------------------------------------------------------

    async def map(self, body: dict, version: int, request: Request) -> dict:
        url = await self._target(body)
        limit = _int(body, "limit", 200, 1, MAX_MAP)
        search = str(body.get("search") or "").strip().lower()
        subdomains = _bool(body, "includeSubdomains", True)
        timeout = _timeout_seconds(body, 30000)
        want = min(MAX_MAP, limit * 5) if search else limit
        try:
            found, missing = await asyncio.wait_for(self.state.site_map(url, want, timeout), timeout)
        except asyncio.TimeoutError:
            raise FirecrawlError(408, f"timed out after {timeout:g} seconds")
        links = [u for u in found if isinstance(u, str) and u and _host_ok(u, url, subdomains, external=False)]
        if search:
            links = matching_links(links, search)
            if len(found) >= want:
                missing = f"only the first {want} links of the site were searched"
        links = links[:limit]
        out = {"success": True, "links": links if version == 1 else [{"url": u} for u in links]}
        if missing:
            out["warning"] = missing
        return out

    # --- POST /v1/crawl, /v2/crawl and the job's status --------------------------------------

    async def _target(self, body: dict) -> str:
        raw = str(body.get("url") or "").strip()
        if not raw:
            raise FirecrawlError(400, "url is required")
        if "://" not in raw:
            raw = "https://" + raw
        return await check_target(raw, self.cfg.allow_private_targets)

    def _expire(self) -> None:
        """Forget finished crawls past their expiry."""
        now = time.time()
        for job_id, job in list(self.crawls.items()):
            if job.status != "scraping" and job.expires < now:
                del self.crawls[job_id]

    def _finished(self, owner: str | None = None) -> list[Crawl]:
        """The finished crawls (of one token), oldest first."""
        return sorted((j for j in self.crawls.values() if j.status != "scraping" and owner in (None, j.client)),
                      key=lambda j: j.finished)

    def _make_room(self) -> None:
        """Room for one more crawl: the oldest of the token that keeps the most goes."""
        finished = self._finished()
        if len(self.crawls) >= CRAWLS_KEPT and finished:
            most = Counter(j.client for j in finished).most_common(1)[0][0]
            del self.crawls[self._finished(most)[0].id]

    def _trim(self, owner: str) -> None:
        """Drop the token's oldest finished crawls while it keeps too much text, never its newest."""
        kept = self._finished(owner)
        over = sum(j.chars for j in kept) - CRAWL_CHARS_PER_TOKEN
        for job in kept[:-1]:
            if over <= 0:
                break
            over -= job.chars
            del self.crawls[job.id]

    async def crawl(self, body: dict, version: int, request: Request) -> dict:
        url = await self._target(body)
        self._expire()
        owner = _owner(request)
        paths = _path_filter(body)
        limit = _int(body, "limit", 10, 1, MAX_CRAWL_PAGES)
        depth_key = "maxDiscoveryDepth" if version == 2 and "maxDiscoveryDepth" in body else "maxDepth"
        depth = _int(body, depth_key, 2, 0, MAX_CRAWL_DEPTH)
        external = _bool(body, "allowExternalLinks", False)
        subdomains = _bool(body, "allowSubdomains", False)
        options = body.get("scrapeOptions")
        options = {} if options is None else options
        if not isinstance(options, dict):
            raise FirecrawlError(400, "scrapeOptions must be an object")
        formats, unsupported = formats_of(options)
        # crw crawls in markdown only.
        unsupported += [f for f in formats if f in ("html", "rawHtml")]
        lane = self.state.fetcher.crw_lane(site_of(url))
        # crw does not take these filters: they apply to the pages it returns, so ask it for more.
        filtered = bool(paths)
        ask = MAX_CRAWL_PAGES if filtered else limit
        warnings = [f"format {f} is not supported by Bilatu's crawl" for f in unsupported]
        if filtered or external or subdomains:
            warnings.append("path and host options filter the pages found; they do not steer the crawl")

        job = Crawl(id=str(uuid.uuid4()), client=owner, url=url)

        def keep(page_url: str) -> bool:
            path = (urlsplit(page_url).path or "/")[:MAX_PATH_CHARS]
            if not paths.keep(path):
                return False
            return _host_ok(page_url, url, subdomains, external)

        async def run() -> None:
            try:
                status, pages = await Crw(lane.crw, self.state.client, lane.backend_key("crw")).crawl_job(url, ask, depth)
                budget = self.cfg.max_chars
                for p in pages:
                    if len(job.data) >= limit:
                        break
                    if not p["url"] or not keep(p["url"]) or not keep(p["landed"]):
                        continue
                    try:
                        await check_landing(p["url"], self.cfg.allow_private_targets)
                        await check_landing(p["landed"], self.cfg.allow_private_targets)
                    except TargetRefused:
                        continue
                    if not readable_crawl_page(p, self.cfg.min_content_chars):
                        continue
                    markdown = p["markdown"][:budget]
                    doc: dict = {}
                    if "markdown" in formats or not formats:
                        doc["markdown"] = markdown
                    if "links" in formats:
                        doc["links"] = links_of(markdown, "", p["landed"])
                    doc["metadata"] = {"title": title_of(markdown, ""), "sourceURL": p["url"],
                                       "url": p["landed"], "statusCode": p["status"]}
                    job.data.append(doc)
                job.coverage = paths.coverage()
                if status == "completed":
                    job.end("completed")
                elif status == "timeout":
                    job.end("failed", "the crawl ran out of time")
                elif status == "cancelled":
                    job.end("cancelled")
                else:
                    job.end("failed", "the crawl failed")
            except asyncio.CancelledError:
                job.end("cancelled")
                raise
            except Exception as exc:  # the task's boundary: a crawl never stays "scraping"
                log.info("crawl of %s failed: %s", site_of(url), type(exc).__name__)
                job.end("failed", "the crawl failed")

        # Only a validated new job needs a slot. Lookups never evict unexpired jobs.
        slots = self.state.crawl_slots
        if not slots.take(owner):
            if slots.full_for(owner):
                raise FirecrawlError(429, f"this token already runs {CRAWLS_PER_TOKEN} crawls: wait for one to finish")
            raise FirecrawlError(429, "too many crawls at once: wait for one to finish")
        self._make_room()
        self.crawls[job.id] = job
        job.task = asyncio.create_task(run())

        def ended(_task) -> None:       # also when it was cancelled before its first step
            job.task = None             # a cancelled one keeps the answers it had read
            slots.give(owner)
            self._trim(owner)
        job.task.add_done_callback(ended)
        base = str(request.base_url).rstrip("/")
        out = {"success": True, "id": job.id, "url": f"{base}/v{version}/crawl/{job.id}"}
        if warnings:
            out["warning"] = "; ".join(warnings)
        return out

    def _job(self, request: Request) -> Crawl:
        self._expire()
        job = self.crawls.get(request.path_params.get("job_id", ""))
        if job is None or not hmac.compare_digest(job.client, _owner(request)):
            raise FirecrawlError(404, "crawl not found")
        return job

    async def crawl_status(self, request: Request) -> dict:
        job = self._job(request)
        out = {"success": True, "status": job.status, "total": len(job.data), "completed": len(job.data),
               "creditsUsed": 0, "expiresAt": _iso(job.expires), "next": None,
               "data": job.data if job.status != "scraping" else []}
        out.update(job.coverage)
        if job.error:
            out["error"] = job.error
        return out

    async def crawl_cancel(self, request: Request) -> dict:
        job = self._job(request)
        if job.task is not None and not job.task.done():
            job.task.cancel()
        job.end("cancelled")
        return {"success": True, "status": job.status}


def _owner(request: Request) -> str:
    """Which token made the request (TokenAuth puts it on the request; anyone, with no tokens)."""
    return request.scope.get("state", {}).get("bilatu_token_id", "anonymous")


def _iso(when: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(when))


def register(mcp, state) -> Firecrawl:
    api = Firecrawl(state)

    async def guarded(call) -> Response:
        try:
            return JSONResponse(await call())
        except FirecrawlError as exc:
            return _error(exc.status, str(exc))
        except TargetRefused as exc:
            return _error(400, str(exc))
        except SearchDegraded as exc:
            return _error(503, str(exc))
        except (httpx.HTTPError, RuntimeError, ValueError, OSError) as exc:
            # The exception's text can name internal backends: it stays in the log.
            log.info("firecrawl request failed: %s", type(exc).__name__)
            if isinstance(exc, RuntimeError) and ("not configured" in str(exc) or "need a lane" in str(exc)):
                return _error(501, "this server has no backend configured for that")
            return _error(502, "a backend failed")
        except Exception:
            log.exception("firecrawl request failed")
            return _error(500, "internal error")

    def post(path: str, handler, version: int):
        async def endpoint(request: Request) -> Response:
            async def call():
                return await handler(await api.body_of(request), version, request)
            return await guarded(call)
        mcp.custom_route(path, methods=["POST"])(endpoint)

    for version in (1, 2):
        post(f"/v{version}/scrape", api.scrape, version)
        post(f"/v{version}/search", api.search, version)
        post(f"/v{version}/map", api.map, version)
        post(f"/v{version}/crawl", api.crawl, version)

        async def status(request: Request) -> Response:
            return await guarded(lambda: api.crawl_status(request))

        async def cancel(request: Request) -> Response:
            return await guarded(lambda: api.crawl_cancel(request))
        mcp.custom_route(f"/v{version}/crawl/{{job_id}}", methods=["GET"])(status)
        mcp.custom_route(f"/v{version}/crawl/{{job_id}}", methods=["DELETE"])(cancel)
    return api
