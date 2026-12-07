"""Fetching across lanes: crw first, trawl as the fallback, the next lane when a site says no.

Each site remembers the lane that last got through, so later fetches go there first."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path

import httpx

from .backends import Crw, Page, Trawl, _scrub, html_text, judge, readable_chars
from .htmlmd import html_markdown
from .tidy import tidy
from .config import Config, Lane
from .guard import Pacer, TTLCache, check_landing, check_target, site_of

log = logging.getLogger("bilatu.fetch")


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
            for lane, tool in self.steps(site):
                left = deadline - time.monotonic()
                if left <= 0:
                    return out_of_time(f"{lane.name}/{tool}")
                cap = self.cfg.crw_timeout if tool == "crw" else self.cfg.trawl_timeout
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
                    page.tried = tried
                    page.via = f"{lane.name}/{page.via}"
                    self._remember(site, lane.name)
                    self.cache.put(key, page, self.cfg.fetch_cache_ttl)
                    return page
        if last is None:
            return Page(url, error="no lane has a tool configured", tried=tried)
        last.tried = tried
        if not last.error:
            last.error = "no lane returned the page"
        return last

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
        return page


def html_to_text(html: str) -> str:
    """A plain-text fallback for trawl's HTML (crw already returns markdown)."""
    return html_text(html)
