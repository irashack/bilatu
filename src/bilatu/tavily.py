"""Tavily-compatible endpoints: POST /search, /extract, /crawl and /map in Tavily's request and
response shapes, so a client that speaks Tavily's API works with its base URL pointed at Bilatu
and a Bilatu token as its API key.

What Bilatu has no counterpart for is accepted and left out: `include_answer` gives
`"answer": null` (Bilatu runs no language model), `include_images` gives an empty list,
`instructions` and time filters are ignored, and usage is reported as zero credits."""
from __future__ import annotations

import asyncio
import math
import re
import time
import uuid
from urllib.parse import urlsplit

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .backends import BACKEND_BUSY, RETRYABLE, AnswerTooLarge, Crw, html_text, readable_crawl_page
from .convert import off_loop
from .engines import SearchDegraded
from .limits import CRAWL_WAIT_SECONDS, Busy
from .markup import IMAGE, LINK
from .guard import TargetRefused, check_landing, check_target, site_of
from .paths import MAX_PATTERN_CHARS, MAX_PATTERNS, PathFilter, PatternError
from .search import host_matches

MAX_EXTRACT_URLS = 20
FETCHES_AT_ONCE = 4


class TavilyError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _error(status: int, message: str) -> Response:
    """Tavily's error shape: the Python and JS clients read detail.error."""
    return JSONResponse({"detail": {"error": message}}, status_code=status)


def _int(body: dict, key: str, default: int, low: int, high: int) -> int:
    value = body.get(key, default)
    if value is None:
        return default
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise TavilyError(400, f"{key} must be a whole number")
    return max(low, min(value, high))


def _seconds(body: dict, keys: tuple[str, ...], default: float) -> float:
    """A timeout in seconds from the first of `keys` that is set: a positive number, or 400."""
    value = next((body[k] for k in keys if body.get(k) not in (None, "", 0)), default)
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise TavilyError(400, f"{keys[0]} must be a number of seconds")
    if not math.isfinite(value) or value <= 0:
        raise TavilyError(400, f"{keys[0]} must be a positive number of seconds")
    return value


def _list(body: dict, key: str) -> list[str]:
    value = body.get(key) or []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        raise TavilyError(400, f"{key} must be a list of strings")
    return [str(v).strip() for v in value if str(v).strip()]


def _favicon(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}/favicon.ico"


def _as_text(markdown: str) -> str:
    """Tavily's format="text": markdown without its markup."""
    text = LINK.sub(r"\1", IMAGE.sub("", markdown))
    text = re.sub(r"(?m)^\s{0,3}(#{1,6}|[-*+]|>|\d+\.)\s+", "", text)
    text = re.sub(r"[*_`~]{1,3}", "", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _images(markdown: str, base: str) -> list[str]:
    from urllib.parse import urljoin
    seen: dict[str, None] = {}
    for m in re.finditer(r"!\[[^\[\]]*\]\(\s*<?([^)\s>]+)", markdown):
        full = urljoin(base, m[1])
        if full.startswith(("http://", "https://")):
            seen.setdefault(full, None)
            if len(seen) == 20:
                break
    return list(seen)


def pieces_of(text: str, size: int = 500) -> list[str]:
    """`text` cut into passages of about `size` to 2*`size` characters, on paragraph and
    sentence boundaries."""
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if len(p.strip()) > 40]
    pieces: list[str] = []
    for p in paras:
        while len(p) > size * 2:
            cut = p.rfind(". ", 0, size * 2)
            cut = cut + 1 if cut > size // 2 else size * 2
            pieces.append(p[:cut].strip())
            p = p[cut:].strip()
        if p:
            pieces.append(p)
    return [p[: size * 2] for p in pieces]


def chunks(text: str, query: str, count: int, size: int = 500) -> list[str]:
    """The `count` passages of `text` that share the most words with `query`, in page order."""
    pieces = pieces_of(text, size)
    words = {w for w in re.findall(r"\w{3,}", query.lower())}
    if not pieces:
        return []
    scored = [(sum(1 for w in set(re.findall(r"\w{3,}", piece.lower())) if w in words), -i, piece)
              for i, piece in enumerate(pieces)]
    if any(score for score, _, _ in scored):
        scored = [x for x in scored if x[0]]        # passages that share no word with the query go
    best = sorted(scored, reverse=True)[:max(1, count)]
    return [piece for _, _, piece in sorted(best, key=lambda x: -x[1])]


async def best_chunks(reranker, text: str, query: str, count: int, timeout: float) -> list[str]:
    """Like chunks(), scored by the reranker when it is on (word overlap when it is off or fails)."""
    if reranker is not None:
        pieces = await off_loop(len(text), pieces_of, text)
        if len(pieces) > count:
            from .rerank import rerank
            rows = [{"i": i, "text": p} for i, p in enumerate(pieces[:64])]
            ranked = await rerank(reranker, query, rows, timeout, text=lambda r: r["text"])
            if ranked and "score" in ranked[0]:
                keep = sorted(ranked[:count], key=lambda r: r["i"])
                return [r["text"] for r in keep]
    return await off_loop(len(text), chunks, text, query, count)


class Tavily:
    def __init__(self, state):
        self.state = state
        self.cfg = state.cfg

    # --- shared ----------------------------------------------------------------------------

    async def body_of(self, request: Request) -> tuple[dict, str]:
        """The request's body, and whose token came with it (server.token_id)."""
        try:
            body = await request.json()
        except (ValueError, RecursionError):
            raise TavilyError(400, "the body must be a JSON object")
        if not isinstance(body, dict):
            raise TavilyError(400, "the body must be a JSON object")
        from .server import ANYONE, token_from, token_id
        token = token_from(request.headers.get("authorization", "")) or str(body.get("api_key") or "")
        if self.state.authorized(token) is None:
            raise TavilyError(401, "Unauthorized: missing or invalid API key.")
        return body, token_id(token) if self.state.tokens else ANYONE

    async def read(self, url: str, fmt: str, timeout: float) -> tuple[str, list[str]]:
        """A page's text in Tavily's format, and its image URLs. Raises on any failure."""
        try:
            page = await asyncio.wait_for(self.state.fetcher.fetch(url), timeout)
        except asyncio.TimeoutError:
            raise TavilyError(504, f"timed out after {timeout:g} seconds")
        if not page.ok:
            # The reason first (site_blocked, backend_busy, timeout...): only the first means the
            # site refused; the retryable ones are Bilatu's side.
            why = page.error or "no lane returned the page"
            if page.reason in RETRYABLE:
                why = f"{page.reason} (Bilatu's side, retry shortly): {why}"
            elif page.reason:
                why = f"{page.reason}: {why}"
            raise TavilyError(503 if page.reason == BACKEND_BUSY else 502, why)
        markdown = page.markdown or html_text(page.raw)
        def shaped() -> tuple[str, list[str]]:
            return (_as_text(markdown) if fmt == "text" else markdown), _images(markdown, page.url)
        return await off_loop(len(markdown), shaped)

    @staticmethod
    def _envelope(started: float, **fields) -> dict:
        return {**fields, "response_time": round(time.monotonic() - started, 2),
                "request_id": str(uuid.uuid4())}

    # --- POST /search ----------------------------------------------------------------------

    async def search(self, body: dict) -> dict:
        started = time.monotonic()
        query = str(body.get("query") or "").strip()
        if not query:
            raise TavilyError(400, "query is required")
        max_results = _int(body, "max_results", 5, 0, 20)
        depth = str(body.get("search_depth") or "basic")
        chunks_per_source = _int(body, "chunks_per_source", 3, 1, 3)
        include = _list(body, "include_domains")
        exclude = _list(body, "exclude_domains")
        prefer = body.get("include_domains_mode") == "prefer"
        raw_mode = body.get("include_raw_content")
        fmt = "text" if raw_mode == "text" else "markdown"
        kind = "news" if body.get("topic") == "news" else "web"

        q = query
        if include and not prefer and len(include) <= 4:
            q += " (" + " OR ".join(f"site:{d}" for d in include) + ")"
        rows = await self.state.search(q, 30 if (include or exclude) else max(max_results, 10), kind)
        if include and not prefer:
            rows = [r for r in rows if host_matches(r["url"], include)]
        if exclude:
            rows = [r for r in rows if not host_matches(r["url"], exclude)]
        if include and prefer:
            rows = sorted(rows, key=lambda r: 0 if host_matches(r["url"], include) else 1)
        rows = rows[:max_results]

        n = max(1, len(rows))
        results = [{"title": r["title"], "url": r["url"], "content": r["snippet"],
                    "score": round(r.get("score", 1.0 - i / (n + 1)), 4), "raw_content": None,
                    "content_source": "snippet"}
                   for i, r in enumerate(rows)]
        if body.get("include_favicon"):
            for r in results:
                r["favicon"] = _favicon(r["url"])

        # Advanced depth reads each result and gives its most relevant passages as `content`;
        # include_raw_content gives the whole page. Both read through the lane ladder.
        if results and (raw_mode or depth == "advanced"):
            timeout = _seconds(body, ("fetch_timeout", "timeout"), 45)
            gate = asyncio.Semaphore(FETCHES_AT_ONCE)

            async def enrich(r: dict) -> None:
                async with gate:
                    try:
                        text, _ = await self.read(r["url"], fmt, min(timeout, 110))
                    except (TavilyError, TargetRefused, httpx.HTTPError, OSError):
                        return
                if depth == "advanced":
                    picked = await best_chunks(self.state.reranker, text, query, chunks_per_source,
                                               self.cfg.rerank_timeout)
                    if picked:
                        r["content"], r["content_source"] = " [...] ".join(picked), "page"
                if raw_mode:
                    r["raw_content"] = text
            await asyncio.gather(*(enrich(r) for r in results))

        out = self._envelope(started, query=query, follow_up_questions=None, answer=None,
                             images=[], results=results)
        if body.get("include_usage"):
            out["usage"] = {"credits": 0}
        return out

    # --- POST /extract ---------------------------------------------------------------------

    async def extract(self, body: dict) -> dict:
        started = time.monotonic()
        urls = _list(body, "urls")
        if not urls:
            raise TavilyError(400, "urls is required")
        if len(urls) > MAX_EXTRACT_URLS:
            raise TavilyError(400, f"at most {MAX_EXTRACT_URLS} urls per request")
        fmt = "text" if body.get("format") == "text" else "markdown"
        timeout = _seconds(body, ("timeout",), 60)
        query = str(body.get("query") or "").strip()
        chunks_per_source = _int(body, "chunks_per_source", 3, 1, 5)
        gate = asyncio.Semaphore(FETCHES_AT_ONCE)

        async def one(url: str) -> dict:
            async with gate:
                try:
                    text, images = await self.read(url, fmt, min(timeout, 110))
                except TavilyError as exc:
                    return {"url": url, "error": str(exc)}
                except TargetRefused as exc:
                    return {"url": url, "error": str(exc)}
                except (httpx.HTTPError, OSError) as exc:
                    return {"url": url, "error": f"failed: {type(exc).__name__}"}
            if query:
                text = " [...] ".join(await best_chunks(self.state.reranker, text, query, chunks_per_source,
                                                        self.cfg.rerank_timeout)) or text
            row = {"url": url, "raw_content": text, "images": images if body.get("include_images") else []}
            if body.get("include_favicon"):
                row["favicon"] = _favicon(url)
            return row

        done = await asyncio.gather(*(one(u) for u in urls))
        out = self._envelope(started, results=[d for d in done if "error" not in d],
                             failed_results=[d for d in done if "error" in d])
        if body.get("include_usage"):
            out["usage"] = {"credits": 0}
        return out

    # --- POST /crawl and /map --------------------------------------------------------------

    def _keep(self, body: dict, base: str):
        lists = {key: _list(body, key) for key in ("select_paths", "exclude_paths")}
        for key, values in lists.items():
            if len(values) > MAX_PATTERNS or any(len(v) > MAX_PATTERN_CHARS for v in values):
                raise TavilyError(400, f"{key} takes at most {MAX_PATTERNS} patterns of {MAX_PATTERN_CHARS} characters")
        try:
            paths = PathFilter(lists["select_paths"], lists["exclude_paths"])
        except PatternError as exc:
            raise TavilyError(400, f"a path pattern is not a regular expression: {exc}")
        domains = _list(body, "select_domains")
        no_domains = _list(body, "exclude_domains")
        external = bool(body.get("allow_external", True))
        base_site = site_of(base)

        def keep(url: str) -> bool:
            if not paths.keep(urlsplit(url).path or "/"):
                return False
            if domains and not host_matches(url, domains):
                return False
            if no_domains and host_matches(url, no_domains):
                return False
            return external or site_of(url) == base_site
        return keep, paths

    async def _target(self, body: dict) -> str:
        raw = str(body.get("url") or "").strip()
        if not raw:
            raise TavilyError(400, "url is required")
        if "://" not in raw:
            raw = "https://" + raw
        return await check_target(raw, self.cfg.allow_private_targets)

    async def crawl(self, body: dict, owner: str) -> dict:
        started = time.monotonic()
        url = await self._target(body)
        lane = self.state.fetcher.crw_lane(site_of(url))
        crw = Crw(lane.crw, self.state.client, lane.backend_key("crw"))
        keep, paths = self._keep(body, url)
        limit = _int(body, "limit", 50, 1, 50)
        depth = _int(body, "max_depth", 1, 0, 3)
        fmt = "text" if body.get("format") == "text" else "markdown"
        try:
            async with self.state.crawl_slots.hold(owner, CRAWL_WAIT_SECONDS):
                status, pages = await crw.crawl_job(url, limit, depth)
        except Busy:
            raise TavilyError(429, "other crawls are still running: try again shortly")
        except AnswerTooLarge as exc:
            raise TavilyError(502, f"{exc}: ask for fewer pages")
        if status == "timeout":
            raise TavilyError(504, "the crawl timed out")
        if status != "completed":
            raise TavilyError(502, "the crawl was canceled" if status == "cancelled" else "the crawl failed")
        results = []
        for p in pages:
            # The page a redirect landed on is held to the same host and path filters.
            if not p["url"] or not keep(p["url"]) or (p["landed"] and not keep(p["landed"])):
                continue
            try:
                await check_landing(p["url"], self.cfg.allow_private_targets)
                await check_landing(p["landed"], self.cfg.allow_private_targets)
            except TargetRefused:
                continue
            if not readable_crawl_page(p, self.cfg.min_content_chars):
                continue
            row = {"url": p["url"], "raw_content": _as_text(p["markdown"]) if fmt == "text" else p["markdown"],
                   "images": _images(p["markdown"], p["url"]) if body.get("include_images") else []}
            if body.get("include_favicon"):
                row["favicon"] = _favicon(p["url"])
            results.append(row)
        return self._envelope(started, base_url=url, results=results, **paths.coverage())

    async def map(self, body: dict) -> dict:
        started = time.monotonic()
        url = await self._target(body)
        limit = _int(body, "limit", 50, 1, 1000)
        keep, paths = self._keep(body, url)
        filtered = any(body.get(k) for k in ("select_paths", "exclude_paths", "select_domains",
                                              "exclude_domains")) or body.get("allow_external") is False
        # Ask the backend for no more than is needed: Tavily's clients expect map to stop at
        # `limit` and answer fast. A filter needs a few spare links to choose from.
        want = min(1000, limit * 5) if filtered else limit
        timeout = min(_seconds(body, ("timeout",), 30), 110)
        found, missing = await self.state.site_map(url, want, timeout)
        links = [u for u in found if u and keep(u)]
        return self._envelope(started, base_url=url, results=links[:limit], **paths.coverage(missing))


def register(mcp, state) -> None:
    api = Tavily(state)

    def route(path: str, handler):
        async def endpoint(request: Request) -> Response:
            try:
                body, owner = await api.body_of(request)
                return JSONResponse(await (handler(body, owner) if handler == api.crawl else handler(body)))
            except TavilyError as exc:
                return _error(exc.status, str(exc))
            except TargetRefused as exc:
                return _error(400, str(exc))
            except SearchDegraded as exc:
                return _error(503, str(exc))
            except (httpx.HTTPError, RuntimeError) as exc:
                # The exception's text can name internal backends: give only its kind.
                detail = str(exc) if isinstance(exc, RuntimeError) and "not configured" in str(exc) else type(exc).__name__
                return _error(502, f"a backend failed: {detail}")
        mcp.custom_route(path, methods=["POST"])(endpoint)

    route("/search", api.search)
    route("/extract", api.extract)
    route("/crawl", api.crawl)
    route("/map", api.map)
