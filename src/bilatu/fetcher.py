"""Fetching across lanes: crw first, trawl as the fallback, the next lane when a site says no.

Each site remembers the lane that last got through, so later fetches go there first."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path

import httpx

from . import boilerplate, ocr, sites
from .backends import (Camofox, Crw, Page, Trawl, _scrub, html_text, judge, not_html, readable_chars,
                       snapshot_markdown)
from .htmlmd import html_markdown
from .tidy import tidy
from .config import Config, Lane
from .guard import Pacer, TargetRefused, TTLCache, check_landing, check_target, site_of

log = logging.getLogger("bilatu.fetch")

# Failures a full browser may fix: a JavaScript shell, an app shell, a cookie banner or CSS alone.
RENDER_CLASS = re.compile(r"needs JavaScript|app shell|boilerplate page")


class Fetcher:
    def __init__(self, cfg: Config, client: httpx.AsyncClient):
        self.cfg = cfg
        self.client = client
        self.pacer = Pacer(cfg.per_domain_interval)
        self.cache = TTLCache(cfg.cache_entries)
        self.memory: dict[str, str] = self._load_memory()

    # --- lane memory -------------------------------------------------------------------------

    def _load_memory(self) -> dict[str, str]:
        if not self.cfg.state_file or not os.path.exists(self.cfg.state_file):
            return {}
        try:
            data = json.loads(Path(self.cfg.state_file).read_text())
            return {k: v for k, v in data.get("lanes", {}).items() if isinstance(v, str)}
        except (OSError, ValueError):
            return {}

    def _remember(self, site: str, lane: str) -> None:
        if self.memory.get(site) == lane:
            return
        self.memory[site] = lane
        if self.cfg.state_file:
            tmp = Path(self.cfg.state_file + ".tmp")
            tmp.write_text(json.dumps({"lanes": self.memory}, sort_keys=True))
            os.replace(tmp, self.cfg.state_file)

    def lanes_for(self, site: str) -> list[Lane]:
        lanes = list(self.cfg.lanes)
        first = self.memory.get(site)
        lanes.sort(key=lambda lane: 0 if lane.name == first else 1)
        return lanes

    # --- fetching ----------------------------------------------------------------------------

    async def fetch(self, url: str, raw: bool = False, fresh: bool = False) -> Page:
        better = sites.rewrite(url)
        page = await self._fetch(better, raw, fresh)
        if better != url and page.ok and not page.note:
            page.note = f"read from {better} (the address asked for asks for a login)"
        return page

    async def _fetch(self, url: str, raw: bool, fresh: bool) -> Page:
        url = await check_target(url, self.cfg.allow_private_targets)
        key = ("raw" if raw else "md", url)
        if not fresh and (hit := self.cache.get(key)) is not None:
            return hit
        site = site_of(url)
        tried: list[str] = []
        last: Page | None = None
        limit = self.cfg.fetch_deadline
        deadline = time.monotonic() + limit

        def out_of_time(what: str) -> Page:
            tried.append(f"{what}: out of time ({limit:g} s for the whole fetch)")
            return Page(url, error=f"ran out of time after {limit:g} s", tried=tried)

        try:
            turn = await asyncio.wait_for(self.pacer(site), max(0.0, deadline - time.monotonic()))
        except asyncio.TimeoutError:
            return out_of_time(f"waiting for another request to {site}")
        async with turn:
            if not raw and sites.discourse_raw(url):
                found = await self._discourse(url, site, deadline)
                if found is not None:
                    page, lane = found
                    tried.append(f"{lane.name}/crw: ok (Discourse's raw view)")
                    return self._success(page, lane, key, site, tried)
                tried.append("Discourse's raw view: no answer, reading the page")
            steps = self.steps(site)
            rendered: set[str] = set()
            needs_render = False
            i = 0
            while i < len(steps):
                lane, tool = steps[i]
                i += 1
                left = deadline - time.monotonic()
                if left <= 0:
                    return out_of_time(f"{lane.name}/{tool}")
                cap = {"crw": self.cfg.crw_timeout, "trawl": self.cfg.trawl_timeout,
                       "render": self.cfg.crw_timeout + self.cfg.render_wait_ms / 1000}[tool]
                try:
                    page = await asyncio.wait_for(self._one(lane, tool, url, raw, site), min(left, cap))
                except asyncio.TimeoutError:
                    if cap >= left:
                        return out_of_time(f"{lane.name}/{tool}")
                    # This step's own cap: the next step gets its turn.
                    page = Page(url, error=f"no answer in {cap:g} s")
                # A redirect to a private address: refuse, and ask no other lane.
                await check_landing(page.landed, self.cfg.allow_private_targets)
                tried.append(f"{lane.name}/{tool}: {'ok' if page.ok else (page.error or 'empty page')}"[:160])
                last = page
                if page.ok:
                    return self._success(page, lane, key, site, tried)
                if page.reason == "pdf_scanned":
                    # Every tool would download the same page images: OCR them instead.
                    break
                if page.reason == "needs_render":
                    needs_render = True
                    if (tool == "crw" and lane.render and self.cfg.render_renderer and not raw
                            and lane.name not in rendered):
                        rendered.add(lane.name)
                        steps.insert(i, (lane, "render"))
            if (last is not None and last.reason != "pdf_scanned" and needs_render and not raw
                    and self.cfg.camofox and self.cfg.render_renderer):
                left = deadline - time.monotonic()
                if left < 5:
                    tried.append("camofox/browser: out of time")
                else:
                    try:
                        page = await asyncio.wait_for(self._browser(url), left)
                    except asyncio.TimeoutError:
                        page = Page(url, error=f"no answer in {left:.0f} s")
                    except TargetRefused:
                        raise
                    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
                        page = Page(url, error=_scrub(f"camofox unreachable: {type(exc).__name__}"))
                    tried.append(f"camofox/browser: {'ok' if page.ok else (page.error or 'empty page')}"[:160])
                    if page.ok:
                        page.tried = tried
                        page.note = "rendered in the browser"
                        self.cache.put(key, page, self.cfg.fetch_cache_ttl)
                        return page
        if last is None:
            return Page(url, error="no lane has a tool configured", tried=tried)
        if last.reason == "pdf_scanned":
            return await self._scanned_pdf(url, key, tried, raw)
        last.tried = tried
        if not last.error:
            last.error = "no lane returned the page"
        return last

    def _success(self, page: Page, lane: Lane, key, site: str, tried: list[str]) -> Page:
        page.tried = tried
        page.via = f"{lane.name}/{page.via}"
        self._remember(site, lane.name)
        self.cache.put(key, page, self.cfg.fetch_cache_ttl)
        return page

    async def _discourse(self, url: str, site: str, deadline: float) -> tuple[Page, Lane] | None:
        """Every post of a Discourse topic from its raw view, through the site's first crw, or None
        when that view doesn't answer as Discourse's (the page itself is fetched then)."""
        lane = next((lane for lane in self.lanes_for(site) if lane.crw), None)
        if lane is None:
            return None
        pages: list[str] = []
        via, count, posts = "", 0, 0
        for n in range(1, sites.DISCOURSE_MAX_PAGES + 1):
            left = deadline - time.monotonic()
            if left <= 1:
                break
            try:
                page = await asyncio.wait_for(self._one(lane, "crw", sites.discourse_raw(url, n), True, site),
                                              min(left, self.cfg.crw_timeout))
            except asyncio.TimeoutError:
                break
            await check_landing(page.landed, self.cfg.allow_private_targets)
            count = sites.discourse_posts(page.raw or page.markdown) if page.ok else 0
            if not count:
                break
            pages.append(page.raw or page.markdown)
            via, posts = page.via, posts + count
            if count < sites.DISCOURSE_PAGE_SIZE:
                break
        if not pages:
            return None
        more = len(pages) == sites.DISCOURSE_MAX_PAGES and count == sites.DISCOURSE_PAGE_SIZE
        page = Page(url, status=200, markdown=sites.discourse_markdown(url, pages, more), via=via,
                    title=sites.discourse_title(url),
                    note=f"every post ({posts}{'+' if more else ''}), from Discourse's raw view")
        return page, lane

    def camofox(self) -> Camofox:
        """A camofox-browser client with a browser context of its own: cookies a site sets during
        one automatic fetch never reach another caller's (drop_session closes it)."""
        return Camofox(self.cfg.camofox, self.client, self.cfg.camofox_key(), user=f"bilatu-auto-{uuid.uuid4().hex[:16]}")

    async def _browser(self, url: str) -> Page:
        """The page as camofox-browser renders it, from its accessibility snapshot."""
        cam = self.camofox()
        try:
            tab = await cam.open(url, "fetch")
            try:
                snap, landed = await cam.snapshot_all(tab)
                if landed.startswith(("http://", "https://")):
                    await check_landing(landed, self.cfg.allow_private_targets)
            finally:
                await asyncio.shield(cam._close_quietly(tab))
        finally:
            await asyncio.shield(cam.drop_session())
        if not landed.startswith(("http://", "https://")):
            # Firefox's own error page (about:neterror) is not the site's.
            return Page(url, error=f"the browser could not load it ({landed.split('?')[0] or 'no URL'})")
        page = Page(url, status=200, markdown=snapshot_markdown(snap), via="camofox/browser", landed=landed)
        title = re.search(r'(?m)^\s*- heading "((?:[^"\\]|\\.)*)" \[level=1\]', snap)
        page.title = title.group(1) if title else ""
        return self._judged(page, False)

    async def _scanned_pdf(self, url: str, key, tried: list[str], raw: bool) -> Page:
        """A PDF every tool downloaded but that is page images: OCR it, or say why not. Never
        `blocked`: nothing refused us."""
        def failed(why: str) -> Page:
            tried.append(f"ocr: {why}"[:160])
            return Page(url, status=200, error=f"scanned PDF with no text layer; {why}", reason="pdf_scanned",
                        tried=tried)
        if raw:
            return failed("raw mode returns no OCR text")
        if not self.cfg.ocr:
            return failed("OCR is off")
        if not self.cfg.camofox:
            return failed("OCR needs camofox-browser to download it")
        if missing := ocr.available():
            return failed(f"OCR tools missing ({missing})")
        # One budget for the download and every page. The download is cut off at it; OCR keeps
        # the pages it read when time runs out (ocr_pdf owns that deadline).
        deadline = time.monotonic() + self.cfg.ocr_timeout
        try:
            try:
                data = await asyncio.wait_for(self._pdf_bytes(url), self.cfg.ocr_timeout)
            except asyncio.TimeoutError:
                return failed(f"the download ran out of time ({self.cfg.ocr_timeout:g} s)")
            text, done, total = await ocr.ocr_pdf(data, self.cfg.ocr_max_pages, deadline - time.monotonic(),
                                                  self.cfg.ocr_max_pixels, self.cfg.ocr_lang)
        except TargetRefused:
            raise
        except ocr.OcrError as exc:
            return failed(str(exc))
        except (httpx.HTTPError, RuntimeError, ValueError, OSError) as exc:
            return failed(_scrub(f"could not download it in the browser: {type(exc).__name__}: {exc}"[:200]))
        note = f"no text layer, OCR'd ({done} of {total} pages)"
        tried.append(f"ocr: {note}")
        page = Page(url, status=200, markdown=text, content_type="application/pdf", via="camofox/ocr",
                    tried=tried, note=note)
        self.cache.put(key, page, self.cfg.fetch_cache_ttl)
        return page

    async def _pdf_bytes(self, url: str) -> bytes:
        cam = self.camofox()
        try:
            tab = await cam.open(url, "ocr")
            try:
                _, landed = await cam.snapshot(tab)
                await check_landing(landed, self.cfg.allow_private_targets)
                data, source = await cam.pdf_bytes(tab, self.cfg.ocr_max_bytes)
                # The URL the bytes came from, as the tab reported it after reading them.
                await check_landing(source, self.cfg.allow_private_targets)
            finally:
                await asyncio.shield(cam._close_quietly(tab))
        finally:
            await asyncio.shield(cam.drop_session())
        if not ocr.is_pdf(data):
            raise ValueError("the browser's copy is not a PDF")
        return data

    def crw_lane(self, site: str) -> Lane:
        """The lane whose crw crawls and maps `site`: the first with a crw, remembered lane first."""
        for lane in self.lanes_for(site):
            if lane.crw:
                return lane
        raise RuntimeError("crawl and map need a lane with a crw")

    def steps(self, site: str) -> list[tuple[Lane, str]]:
        """(lane, tool) in the order they are tried for `site`: the site's remembered lane first."""
        lanes = self.lanes_for(site)
        if self.cfg.ladder == "lane-first":
            return [(lane, tool) for lane in lanes for tool in ("crw", "trawl") if getattr(lane, tool)]
        return ([(lane, "crw") for lane in lanes if lane.crw]
                + [(lane, "trawl") for lane in lanes if lane.trawl])

    async def _one(self, lane: Lane, tool: str, url: str, raw: bool, site: str = "") -> Page:
        try:
            if tool == "crw":
                page = await Crw(lane.crw, self.client).scrape(url, raw=raw)
            elif tool == "render":
                page = await Crw(lane.crw, self.client).scrape(url, raw=raw, renderer=self.cfg.render_renderer,
                                                               wait_for=self.cfg.render_wait_ms)
            else:
                page = await Trawl(lane.trawl, self.client).scrape(url, proxy=lane.trawl_proxy(site))
            if not raw and page.raw and not page.markdown:
                page.markdown = html_markdown(page.raw)
                if tool == "trawl" and (chars := readable_chars(page.markdown)) < 200:
                    plain = html_text(page.raw)
                    if readable_chars(plain) > chars:
                        page.markdown = plain
        except (httpx.HTTPError, OSError) as exc:
            return Page(url, error=_scrub(f"{lane.name}/{tool} unreachable: {type(exc).__name__}"))
        except TargetRefused:
            raise
        except (ValueError, TypeError, AttributeError) as exc:
            # An answer of an unexpected shape fails this step; the next tool or lane still runs (#6002).
            return Page(url, error=f"{lane.name}/{tool} sent an answer bilatu could not read: {type(exc).__name__}")
        if not raw and not page.blocked and not page.error:
            page.markdown = tidy(page.markdown)
        return self._judged(page, raw)

    def _judged(self, page: Page, raw: bool) -> Page:
        """A page the backend called a success but that holds no content (empty, a JavaScript
        shell, a challenge) is a refusal: the next tool or lane is tried and it is not cached."""
        if page.blocked or page.error:
            return page
        why = judge(page.status, page.raw if raw else page.markdown, html=page.raw,
                    raw_mode=raw, min_chars=self.cfg.min_content_chars, content_type=page.content_type)
        if why:
            page.blocked, page.error = True, why
            if RENDER_CLASS.search(why):
                page.reason = "needs_render"
        elif not raw and page.markdown and not not_html(page.content_type, page.markdown, page.raw):
            page.markdown = boilerplate.strip(page.markdown)
        return page


def html_to_text(html: str) -> str:
    """A plain-text fallback for trawl's HTML (crw already returns markdown)."""
    return html_text(html)
