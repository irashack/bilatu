"""Fetching across lanes: crw first, trawl as the fallback, the next lane when a site says no.

Each site remembers the lane that last got through, so later fetches go there first."""
from __future__ import annotations

import asyncio
import dataclasses
import html
import json
import logging
import os
import re
import time
import uuid
from collections.abc import Awaitable
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from . import ocr, pdfview, reddit, sites, stackexchange, youtube
from .backends import (BACKEND_BUSY, BACKEND_UNAVAILABLE, FAILED, GONE, PDF_TOO_LARGE, RETRYABLE, SITE_BLOCKED,
                       TIMEOUT, Camofox, Crw, Page, Trawl, _scrub, html_text, snapshot_markdown)
from .convert import PDF_INCOMPLETE, ConversionFailed, Converter, judged, pdf_fragment
from .lane_history import LaneHistory
from .metrics import Metrics
from .config import Config, Lane
from .limits import FETCHES_AT_ONCE, Busy, Slots
from .guard import Pacer, TargetRefused, TTLCache, check_landing, check_target, site_of

log = logging.getLogger("bilatu.fetch")

# A PDF that exists but was not read whole. A browser shows only its first pages, so of the steps left
# only another lane's crw (its memory limit may be higher) can still read it.
PDF_UNREAD = (PDF_TOO_LARGE, PDF_INCOMPLETE)


@dataclasses.dataclass
class FetchAttempts:
    deadline: float | None
    count: int = 0


_attempts: ContextVar[FetchAttempts] = ContextVar("fetch_attempts")


OWN_TEXT = "the page's own text"


def ordinary(page: Page, raw: bool) -> Page:
    """A video or a thread that its own reader could not read, so this is the page's text only."""
    urls = [page.url, page.landed]      # a short link lands on the video or the thread
    missing = ("the video's transcript" if any(map(youtube.video_id, urls))
               else "some or all of the thread's comments" if any(map(reddit.thread_url, urls)) else "")
    if missing and not raw:
        page.partial = True
        if any(map(youtube.video_id, urls)):
            page.interrupted = True
        page.note = "; ".join(filter(None, (page.note, f"{OWN_TEXT}: {missing} could not be read")))
    return page


class Fetcher:
    def __init__(self, cfg: Config, client: httpx.AsyncClient, metrics: Metrics | None = None):
        self.cfg = cfg
        self.client = client
        self.metrics = metrics if metrics is not None else Metrics()
        self.history = LaneHistory()
        self._caption_tasks: set[asyncio.Task] = set()
        self.converter = Converter()
        self.pacer = Pacer(cfg.per_domain_interval)
        self.slots = Slots(FETCHES_AT_ONCE)
        self._inflight: dict[tuple, tuple[asyncio.Future[Page], float]] = {}
        self.cache = TTLCache(cfg.cache_entries, cfg.cache_max_bytes, cfg.cache_max_page_bytes, size=page_bytes)
        self.memory: dict[str, str] = self._load_memory()

    # --- site memory -------------------------------------------------------------------------
    # Per site: the lane that last got through (`lanes`), and the step that read it (`steps`:
    # "<lane>/crw", "<lane>/render", "<lane>/trawl" or "browser"). The step goes first next
    # time, so a site only trawl or a renderer can read doesn't pay the failed steps again.

    def _load_memory(self) -> dict[str, str]:
        self.step_memory: dict[str, str] = {}
        if not self.cfg.state_file or not os.path.exists(self.cfg.state_file):
            return {}
        try:
            data = json.loads(Path(self.cfg.state_file).read_text())
            self.step_memory = {k: v for k, v in (data.get("steps") or {}).items() if isinstance(v, str)}
            return {k: v for k, v in data.get("lanes", {}).items() if isinstance(v, str)}
        except (OSError, ValueError, AttributeError):
            return {}

    def _remember(self, site: str, lane: str | None, tool: str) -> None:
        step = f"{lane}/{tool}" if lane else tool
        if (lane is None or self.memory.get(site) == lane) and self.step_memory.get(site) == step:
            return
        if lane:
            self.memory[site] = lane
        self.step_memory[site] = step
        self._save()

    def _save(self) -> None:
        if self.cfg.state_file:
            tmp = Path(self.cfg.state_file + ".tmp")
            tmp.write_text(json.dumps({"lanes": self.memory, "steps": self.step_memory}, sort_keys=True))
            os.replace(tmp, self.cfg.state_file)

    def _remember_lane(self, site: str, lane: str) -> None:
        self.memory[site] = lane
        self._save()

    def remembered(self, site: str, raw: bool) -> tuple[Lane | None, str] | None:
        """The step that last read `site`, when it can still run: (lane, tool), (None, "browser")."""
        step = self.step_memory.get(site, "")
        if step == "browser":
            ok = not raw and self.cfg.camofox and self.cfg.render_renderer
            return (None, "browser") if ok else None
        name, _, tool = step.partition("/")
        lane = next((lane for lane in self.cfg.lanes if lane.name == name), None)
        if lane is None:
            return None
        if tool == "render" and lane.crw and lane.render and self.cfg.render_renderer and not raw:
            return lane, tool
        if tool in ("crw", "trawl") and getattr(lane, tool):
            return lane, tool
        return None

    def lanes_for(self, site: str) -> list[Lane]:
        lanes = list(self.cfg.lanes)
        first = self.memory.get(site)
        lanes.sort(key=lambda lane: 0 if lane.name == first else 1)
        return lanes

    # --- fetching ----------------------------------------------------------------------------

    async def fetch(self, url: str, raw: bool = False, fresh: bool = False, deadline: float | None = None) -> Page:
        """`deadline`: seconds this fetch may take in all, when less than fetch_deadline."""
        started = time.monotonic()
        limit = self.cfg.fetch_deadline if deadline is None else min(deadline, self.cfg.fetch_deadline)
        expires = started + limit
        outcome, reason = "failed", FAILED
        try:
            better = sites.rewrite(url)
            page = await self._fetch(better, raw, fresh, expires, limit, deadline is not None)
            if better != url and page.ok and (not page.note or page.note.startswith(OWN_TEXT)):
                # A copy: the cache may hold this very page.
                page = dataclasses.replace(page, note="; ".join(filter(None, (
                    f"read from {better} (the address asked for asks for a login)", page.note))))
            outcome, reason = metric_outcome(page)
            return page
        except TargetRefused:
            reason = "target_refused"
            raise
        except asyncio.CancelledError:
            outcome = reason = "cancelled"
            raise
        finally:
            self.metrics.inc("bilatu_fetch_requests_total", outcome=outcome, reason=reason)
            self.metrics.observe("bilatu_fetch_duration_seconds", time.monotonic() - started, outcome=outcome)

    async def _fetch(self, url: str, raw: bool, fresh: bool, deadline: float, limit: float, strict: bool) -> Page:
        left = deadline - time.monotonic()
        if left <= 0:
            return fetch_timeout(url, limit, [])
        try:
            url = await asyncio.wait_for(check_target(url, self.cfg.allow_private_targets), left)
        except TimeoutError:
            return fetch_timeout(url, limit, ["validating the target: out of time"])
        key = ("raw" if raw else "md", url)
        hit = None if fresh else self.cache.get(key)
        self.metrics.inc("bilatu_fetch_cache_total", result="bypass" if fresh else "hit" if hit else "miss")
        if hit is not None:
            # A copy: a caller that sets a note or edits `tried` must not edit the cached page.
            return dataclasses.replace(hit, tried=list(hit.tried))
        if fresh:
            return await self._run_fetch(url, key, raw, deadline, limit, strict)

        shared = False
        while (inflight := self._inflight.get(key)) is not None:
            running, leader_deadline = inflight
            if not shared:
                self.metrics.inc("bilatu_fetch_shared_total")
                shared = True
            task = asyncio.current_task()
            cancellations = task.cancelling()
            try:
                async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                    page = await asyncio.shield(running)
            except TimeoutError:
                return fetch_timeout(url, limit, ["waiting for the shared fetch: out of time"])
            except asyncio.CancelledError:
                if task.cancelling() > cancellations or not running.cancelled():
                    raise
                # The owner was cancelled. Recheck in case another waiter has taken over.
                continue
            if page.reason == TIMEOUT and leader_deadline < deadline and time.monotonic() >= leader_deadline:
                # The first caller's budget ran out. Use what is left of this caller's budget.
                continue
            return dataclasses.replace(page, tried=list(page.tried))

        if deadline <= time.monotonic():
            return fetch_timeout(url, limit, ["waiting for the shared fetch: out of time"])
        if shared and (hit := self.cache.get(key)) is not None:
            return dataclasses.replace(hit, tried=list(hit.tried))
        future = asyncio.get_running_loop().create_future()
        self._inflight[key] = future, deadline
        try:
            page = await self._run_fetch(url, key, raw, deadline, limit, strict)
        except Exception as exc:
            future.set_exception(exc)
            future.exception()              # retrieved: no warning when nobody was waiting
            raise
        except BaseException:
            future.cancel()
            raise
        else:
            future.set_result(page)
            return page
        finally:
            del self._inflight[key]

    async def _run_fetch(self, url: str, key: tuple, raw: bool, deadline: float, limit: float, strict: bool) -> Page:
        try:
            return await self._read(url, key, raw, deadline, limit, strict)
        except Busy:
            return fetch_timeout(url, limit, ["waiting for other reads to finish: out of time"])

    async def _read(self, url: str, key: tuple, raw: bool, deadline: float, limit: float, strict: bool) -> Page:
        token = _attempts.set(FetchAttempts(deadline if strict else None))
        try:
            async with asyncio.timeout(max(0.0, deadline - time.monotonic()) if strict else None):
                return await self._fetch_uncached(url, key, raw, deadline, limit)
        except TimeoutError:
            return fetch_timeout(url, limit, [])
        finally:
            _attempts.reset(token)

    async def _fetch_uncached(self, url: str, key: tuple, raw: bool, deadline: float, limit: float) -> Page:
        site = site_of(url)
        tried: list[str] = []
        causes: list[str] = []      # why each failed step failed (step_cause)
        last: Page | None = None
        unread: Page | None = None  # a PDF_UNREAD answer: it outranks what later steps run into

        def out_of_time(what: str) -> Page:
            tried.append(f"{what}: out of time ({limit:g} s for the whole fetch)")
            if unread is not None:
                unread.tried = tried
                return unread
            return fetch_timeout(url, limit, tried)

        def pdf_unread(page: Page, left: list[tuple[Lane, str]]) -> list[tuple[Lane, str]]:
            """Notes `page`, a PDF_UNREAD answer, and gives the steps of `left` that can still read it."""
            nonlocal unread
            if unread is None or page.reason == PDF_TOO_LARGE:
                unread = page
            keep = [step for step in left if step[1] == "crw"]
            if len(keep) < len(left):
                tried.append("trawl: skipped (a browser shows only a PDF's first pages)")
            return keep

        try:
            turn = await asyncio.wait_for(self.pacer(site), max(0.0, deadline - time.monotonic()))
        except asyncio.TimeoutError:
            return out_of_time(f"waiting for another request to {site}")
        # A place only once it is this site's turn: reads that wait for one site hold none.
        async with turn, self.slots.hold(wait=deadline - time.monotonic()):
            if not raw and sites.discourse_raw(url):
                found = await self._discourse(url, site, deadline)
                if found is not None:
                    page, lane = found
                    tried.append(f"{lane.name}/crw: ok (Discourse's raw view)")
                    return self._success(page, lane, key, site, tried)
                tried.append("Discourse's raw view: no answer, reading the page")
            if not raw:
                for route in (self._stackexchange, self._youtube, self._reddit):
                    found = await route(url, site, deadline, tried)
                    if found is not None:
                        page, lane = found
                        if lane is None:
                            page.tried = tried
                            if not page.interrupted:
                                self.cache.put(key, page, self.cfg.fetch_cache_ttl)
                            return page
                        return self._success(page, lane, key, site, tried)
            steps: list[tuple[Lane, str]] = self.steps(site)
            rendered: set[str] = set()
            needs_render = False
            browsed = False
            first = self.remembered(site, raw)
            remembered = first
            if first is not None and first[1] == "browser":
                # A browser read this site last time: it goes first, and the ladder follows.
                browsed = True
                page = await self._try_browser(url, tried, deadline, remembered=True)
                if page.ok:
                    return self._browser_success(ordinary(page, raw), key, site, tried)
                causes.append(step_cause(page))
                if page.reason in PDF_UNREAD:
                    steps = pdf_unread(page, steps)
            elif first is not None:
                lane, tool = first
                if self.cfg.adaptive_lanes and tool != "render":
                    candidates = self._ordered_lanes(site, tool, first=lane)
                    lane = candidates[0]
                    first = lane, tool
                steps = [first] + [s for s in steps if s != first]
                if tool == "render":
                    rendered.add(lane.name)
            i = 0
            while i < len(steps):
                lane, tool = steps[i]
                i += 1
                left = deadline - time.monotonic()
                if left <= 0:
                    return out_of_time(f"{lane.name}/{tool}")
                tool_timeout = {"crw": self.cfg.crw_timeout, "trawl": self.cfg.trawl_timeout,
                                "render": self.cfg.crw_timeout + self.cfg.render_wait_ms / 1000}[tool]
                cap = tool_timeout
                if i < len(steps):
                    # Steps remain: leave them part of the time (half of what is left, up to
                    # STEP_RESERVE s), so one slow lane can't use up a short deadline.
                    cap = min(cap, max(left - min(left / 2, STEP_RESERVE), 1.0))
                try:
                    page = await self._lane_attempt(lane, tool, url, raw, site, min(left, cap), tool_timeout)
                except asyncio.TimeoutError:
                    if cap >= left:
                        return out_of_time(f"{lane.name}/{tool}")
                    # This step's own cap: the next step gets its turn.
                    page = Page(url, error=f"no answer in {cap:g} s", reason=TIMEOUT)
                # A redirect to a private address: refuse, and ask no other lane.
                await check_landing(page.landed, self.cfg.allow_private_targets)
                mark = " (worked last time)" if i == 1 and remembered == (lane, tool) else ""
                tried.append(f"{lane.name}/{tool}{mark}: {'ok' if page.ok else (page.error or 'empty page')}"[:160])
                last = page
                if not page.ok:
                    causes.append(step_cause(page))
                if page.ok:
                    return self._success(ordinary(page, raw), lane, key, site, tried, tool)
                if page.reason == "pdf_scanned":
                    # Every tool would download the same page images: OCR them instead.
                    break
                if page.reason == GONE:
                    # The site said the page is gone: another exit would only hear the same, or
                    # fail in its own way (trawl reads a proxied empty 404 as a proxy failure)
                    # and hide the site's answer.
                    break
                if page.reason in PDF_UNREAD:
                    steps = steps[:i] + pdf_unread(page, steps[i:])
                    continue
                if unread is not None:
                    continue            # a PDF: no browser would show more of it
                if page.reason == "needs_render" or (mark and tool == "render"):
                    needs_render = True
                    if (tool == "crw" and lane.render and self.cfg.render_renderer and not raw
                            and lane.name not in rendered):
                        rendered.add(lane.name)
                        steps.insert(i, (lane, "render"))
            if (last is not None and last.reason not in ("pdf_scanned", GONE) and unread is None and needs_render
                    and not raw and not browsed
                    and self.cfg.camofox and self.cfg.render_renderer):
                page = await self._try_browser(url, tried, deadline)
                if page.ok:
                    return self._browser_success(ordinary(page, raw), key, site, tried)
                causes.append(step_cause(page))
                if page.reason in PDF_UNREAD:
                    unread = page
        if unread is not None and (last is None or last.reason not in ("pdf_scanned", GONE)):
            unread.tried = tried
            return unread
        if last is None:
            return Page(url, error="no lane has a tool configured", tried=tried)
        if last.reason == "pdf_scanned":
            return await self._scanned_pdf(url, key, tried, raw)
        last.tried = tried
        if last.reason == GONE:
            return last             # the site's answer outranks what earlier steps ran into
        if not last.error:
            last.error = "no lane returned the page"
        final = summarize(causes)
        last.blocked = final == SITE_BLOCKED
        # needs_render is the more useful word for a site refusal that was an unrendered shell.
        last.reason = "needs_render" if last.blocked and last.reason == "needs_render" else final
        return last

    def _success(self, page: Page, lane: Lane, key, site: str, tried: list[str], tool: str = "") -> Page:
        page.tried = tried
        page.via = f"{lane.name}/{page.via}"
        if tool:
            self._remember(site, lane.name, tool)
        elif self.memory.get(site) != lane.name:
            self._remember_lane(site, lane.name)
        if not page.interrupted:   # a read cut short is not kept: the next fetch tries again
            self.cache.put(key, page, self.cfg.fetch_cache_ttl)
        return page

    def _browser_success(self, page: Page, key, site: str, tried: list[str]) -> Page:
        page.tried = tried
        page.note = page.note or ("rendered in the browser" + (", but only part of it was read" if page.interrupted else ""))
        self._remember(site, None, "browser")
        if not page.interrupted:
            self.cache.put(key, page, self.cfg.fetch_cache_ttl)
        return page

    async def _try_browser(self, url: str, tried: list[str], deadline: float, remembered: bool = False) -> Page:
        """camofox-browser's rendering of `url` within the fetch's deadline; the step is logged in `tried`."""
        mark = " (worked last time)" if remembered else ""
        left = deadline - time.monotonic()
        if remembered:
            # Leave the ladder half the time when the remembered browser fails.
            left = left / 2
        if left < 5:
            tried.append(f"camofox/browser{mark}: out of time")
            return Page(url, error="out of time", reason=TIMEOUT)
        try:
            page = await self._measure_attempt("camofox", "browser", asyncio.wait_for(self._browser(url), left))
        except asyncio.TimeoutError:
            page = Page(url, error=f"no answer in {left:.0f} s", reason=TIMEOUT)
        except TargetRefused:
            raise
        except (httpx.HTTPError, RuntimeError, ValueError) as exc:
            page = Page(url, error=_scrub(f"camofox unreachable: {type(exc).__name__}"),
                        reason=BACKEND_BUSY if _busy_status(exc) else BACKEND_UNAVAILABLE)
        tried.append(f"camofox/browser{mark}: {'ok' if page.ok else (page.error or 'empty page')}"[:160])
        return page

    async def _discourse(self, url: str, site: str, deadline: float) -> tuple[Page, Lane] | None:
        """Every post of a Discourse topic from its raw view, through the site's first crw, or None
        when that view doesn't answer as Discourse's (the page itself is fetched then)."""
        lane = next(iter(self._ordered_lanes(site, "crw")), None)
        if lane is None:
            return None
        pages: list[str] = []
        via, count, posts = "", 0, 0
        # A later page that did not answer (out of time, a timeout, a failed read) after a full
        # one: the topic goes on past what was read.
        interrupted = 0
        for n in range(1, sites.DISCOURSE_MAX_PAGES + 1):
            left = deadline - time.monotonic()
            if left <= 1:
                interrupted = n if pages else 0
                break
            try:
                page = await self._lane_attempt(lane, "crw", sites.discourse_raw(url, n), True, site,
                                                min(left, self.cfg.crw_timeout), self.cfg.crw_timeout,
                                                continuation=n > 1)
            except asyncio.TimeoutError:
                interrupted = n if pages else 0
                break
            await check_landing(page.landed, self.cfg.allow_private_targets)
            count = sites.discourse_posts(page.raw or page.markdown) if page.ok else 0
            if not count:
                # An answered page with no posts is the end of the topic; a failed one is not.
                if pages and not page.ok:
                    interrupted = n
                break
            pages.append(page.raw or page.markdown)
            via, posts = page.via, posts + count
            if count < sites.DISCOURSE_PAGE_SIZE:
                break
        if not pages:
            return None
        more = len(pages) == sites.DISCOURSE_MAX_PAGES and count == sites.DISCOURSE_PAGE_SIZE
        if interrupted:
            note = (f"posts 1-{posts} only, from Discourse's raw view: page {interrupted} did not answer, "
                    "so later posts were not read")
        else:
            note = f"every post ({posts}{'+' if more else ''}), from Discourse's raw view"
        page = Page(url, status=200, markdown=sites.discourse_markdown(url, pages, more, interrupted), via=via,
                    title=sites.discourse_title(url), note=note, partial=more or bool(interrupted),
                    interrupted=bool(interrupted))
        return page, lane

    # --- site routes: a site's own structured view, before the page itself -------------------

    async def _lane_raw(self, url: str, site: str, deadline: float, tried: list[str], label: str,
                        lanes: int = 9, *, continuation: bool = False,
                        only: Lane | None = None) -> tuple[Page, Lane] | None:
        """`url` as sent, through the first `lanes` crws that answer it (remembered lane first)."""
        for i, lane in enumerate([only] if only else self._ordered_lanes(site, "crw")[:lanes]):
            left = deadline - time.monotonic()
            if left <= 1:
                tried.append(f"{label}: out of time")
                break
            try:
                page = await self._lane_attempt(lane, "crw", url, True, site, min(left, self.cfg.crw_timeout),
                                                self.cfg.crw_timeout, continuation=continuation and i == 0)
            except asyncio.TimeoutError:
                page = Page(url, error=f"no answer in {min(left, self.cfg.crw_timeout):.0f} s")
            await check_landing(page.landed, self.cfg.allow_private_targets)
            if page.ok:
                return page, lane
            tried.append(f"{lane.name}/crw ({label}): {page.error or 'empty page'}"[:160])
        return None

    async def _stackexchange(self, url: str, site: str, deadline: float, tried: list[str]):
        api_site, qid = stackexchange.site_param(url)
        if not api_site:
            return None
        got = await self._lane_raw(stackexchange.question_api(api_site, qid), site, deadline, tried,
                                   "Stack Exchange API")
        question = stackexchange.items(got[0].raw or got[0].markdown) if got else None
        if not got or not question:
            if got:
                tried.append("Stack Exchange API: no such question, reading the page")
            return None
        page, lane = got
        interrupted = False
        answers: list[dict] = []
        note = "the question and its answers by votes, from the Stack Exchange API"
        if question[0].get("answer_count"):
            more = await self._lane_raw(stackexchange.answers_api(api_site, qid), site, deadline, tried,
                                        "Stack Exchange answers", lanes=1, continuation=True)
            found = stackexchange.items(more[0].raw or more[0].markdown) if more else None
            if found is None:
                interrupted = True
                note = "the question from the Stack Exchange API; its answers could not be read"
            answers = found or []
        tried.append(f"{lane.name}/crw: ok (Stack Exchange API)")
        out = Page(url, status=200, markdown=stackexchange.markdown(question[0], answers), via=page.via,
                   title=html.unescape(str(question[0].get("title") or "")), note=note,
                   partial=len(answers) < int(question[0].get("answer_count") or 0), interrupted=interrupted)
        return out, lane

    async def _youtube(self, url: str, site: str, deadline: float, tried: list[str]):
        vid = youtube.video_id(url)
        if not vid:
            return None
        # Watch-page health says little about timedtext. Keep a separate
        # preference across video URLs, learned only from timestamped text.
        key = "youtube:captions"
        preferred = self.step_memory.get(key)
        exits = self._ordered_lanes(site, "crw")
        exits.sort(key=lambda lane: f"{lane.name}/crw" != preferred)
        routes: list[Lane | None] = list(exits)
        if self.cfg.camofox:
            # None is the browser's own exit. Give a fresh context one more
            # chance after trying the other exits, within the same deadline.
            routes.insert(0 if preferred == "browser" else 1, None)
            if routes[-1] is not None:
                routes.append(None)

        player, via = {}, ""
        track, segs = None, []
        why = "the caption request failed"
        no_captions = browser = False
        for index, candidate in enumerate(routes):
            left = deadline - time.monotonic()
            if left <= 1:
                break
            if candidate is None:
                if no_captions or left <= 10:
                    continue
                # Keep time for the remaining HTTP exits on a browser timeout.
                reserve = min(left / 2, 8 * sum(x is not None for x in routes[index + 1:]))
                try:
                    b_track, segs, why = await self._youtube_browser_attempt(vid, deadline - reserve)
                except asyncio.TimeoutError:
                    why = "the browser ran out of time"
                except TargetRefused:
                    raise
                except (httpx.HTTPError, RuntimeError, ValueError) as exc:
                    why = f"the browser failed ({type(exc).__name__})"
                tried.append(f"camofox/youtube: {'ok' if segs else why}"[:160])
                self._caption_result("camofox", "browser", "ok" if segs else "failed")
                if not segs:
                    continue
                if not b_track["name"] and track and len(youtube.tracks(player)) == 1:
                    b_track.update(name=track["name"], lang=track["lang"], asr=track["asr"])
                browser, track = True, b_track
                if not player:
                    player = {"videoDetails": track.get("details", {})}
                via = "camofox/youtube"
                self._remember(key, None, "browser")
                break

            # A signed track must be read on the exit that got the player.
            limit = min(deadline, time.monotonic() + 12)
            got = await self._lane_raw(youtube.watch_url(vid), site, limit, tried,
                                       "YouTube watch page", only=candidate)
            current = youtube.player_response(got[0].raw) if got else {}
            details = current.get("videoDetails")
            if not got or not isinstance(details, dict) or details.get("videoId") != vid:
                self._caption_result(candidate.name, "crw", "no_player")
                continue
            selected = youtube.pick(youtube.tracks(current))
            if not player or selected:
                player, via = current, f"{candidate.name}/{got[0].via}"
            if not selected:
                empty = youtube.uncaptioned(current)
                self._caption_result(candidate.name, "crw", "no_captions" if empty else "failed")
                if empty and not track:
                    no_captions = True
                continue
            no_captions = False
            track = selected
            if turl := youtube.track_url(track["url"]):
                cap = await self._lane_raw(turl, site, limit, tried, "YouTube captions",
                                           only=candidate, continuation=True)
                if cap:
                    segs = youtube.segments(cap[0].raw or cap[0].markdown)
            self._caption_result(candidate.name, "crw", "ok" if segs else "failed")
            if segs:
                self._remember(key, candidate.name, "crw")
                break
        if no_captions:
            why = "the video has no captions"
        if not player:
            tried.append("YouTube: no player response, reading the page")
            return None
        title = str(player["videoDetails"].get("title") or "")
        note = ("description and transcript" + (" (captions read in the browser)" if browser else "")
                + ("; the captions are automatic, so names and numbers may be wrong" if track and track["asr"] else "")
                if segs else f"description only: {why}")
        return Page(url, status=200, markdown=youtube.markdown(player, track, segs, why), via=via,
                    title=title, note=note, partial=not segs, interrupted=not segs and not no_captions), None

    def _caption_result(self, lane: str, tool: str, outcome: str) -> None:
        self.metrics.inc("bilatu_youtube_captions_total", lane=lane, tool=tool, outcome=outcome)

    async def _youtube_browser_attempt(self, vid: str, deadline: float):
        result = None

        async def read() -> Page:
            nonlocal result
            # Cancel at the route deadline, but let the isolated tab and
            # session finish closing without spending the next exit's time.
            task = asyncio.create_task(self._youtube_browser(vid))
            self._caption_tasks.add(task)
            task.add_done_callback(self._caption_tasks.discard)
            try:
                result = await asyncio.wait_for(asyncio.shield(task), deadline - time.monotonic() - 2)
            finally:
                if not task.done():
                    task.cancel()
            _, segments, error = result
            return Page("", markdown="captions" if segments else "", error=error)

        await self._measure_attempt("camofox", "youtube", read())
        return result

    async def _youtube_browser(self, vid: str):
        """(track, segments, why not) from YouTube's player API asked inside the watch page."""
        cam = self.camofox()
        try:
            tab = await cam.open(youtube.watch_url(vid), "youtube")
            try:
                try:
                    res = await cam.evaluate(tab, youtube.browser_tracks_js(vid), 12000)
                    if isinstance(res, dict):
                        track = youtube.pick(youtube.browser_tracks(res.get("tracks")))
                        if track and youtube.track_url(track["url"]):
                            body = await cam.evaluate(tab, youtube.browser_track_js(track["url"]), 12000)
                            if isinstance(body, dict) and body.get("http") == 200 and isinstance(body.get("body"), str):
                                segs = youtube.segments(body["body"])
                                if segs:
                                    track["details"] = youtube.details(res, vid)
                                    return track, segs, ""
                except (httpx.HTTPError, RuntimeError, ValueError):
                    pass  # The transcript panel can still work without the player API.
                panel = await cam.evaluate(tab, youtube.panel_js(vid), 15000)
                return youtube.panel_result(panel, vid)
            finally:
                await asyncio.shield(cam._close_quietly(tab))
        finally:
            await asyncio.shield(cam.drop_session())

    async def _reddit(self, url: str, site: str, deadline: float, tried: list[str]):
        thread = reddit.thread_url(url)
        if not thread or not self.cfg.camofox:
            return None
        left = deadline - time.monotonic() - 2
        if left <= -2:
            return None
        try:
            page = await self._measure_attempt("camofox", "reddit",
                                               asyncio.wait_for(self._reddit_browser(url, thread, deadline),
                                                                min(left + 2, max(1.0, left))))
        except asyncio.TimeoutError:
            page = Page(url, error="out of time")
        except TargetRefused:
            raise
        except (httpx.HTTPError, RuntimeError, ValueError) as exc:
            page = Page(url, error=_scrub(f"camofox unreachable: {type(exc).__name__}"))
        tried.append(f"camofox/reddit: {'ok' if page.ok else page.error}"[:160])
        return (page, None) if page.ok else None

    async def _reddit_browser(self, url: str, thread: str, deadline: float) -> Page:
        cam = self.camofox()
        try:
            tab = await cam.open(thread, "reddit")
            try:
                snap, landed, complete = await cam.snapshot_all(tab, pages=8)
                if landed.startswith(("http://", "https://")):
                    await check_landing(landed, self.cfg.allow_private_targets)
                for _ in range(reddit.MAX_EXPAND):
                    buttons = reddit.more_buttons(snap)
                    if not buttons or deadline - time.monotonic() < 15:
                        break
                    try:
                        await cam.act(tab, "click", ref=buttons[0][1])
                        after, _, after_complete = await cam.snapshot_all(tab, pages=8)
                    except httpx.HTTPError:
                        break
                    if after == snap:
                        break
                    snap, complete = after, after_complete
            finally:
                await asyncio.shield(cam._close_quietly(tab))
        finally:
            await asyncio.shield(cam.drop_session())
        t = reddit.parse(snap)
        if not t.title:
            return Page(url, error="the page did not render as a Reddit thread")
        served = f"served {t.count()}" + (f" of {t.total}" if t.total else "")
        return Page(url, status=200, markdown=reddit.markdown(t, thread), via="camofox/reddit", title=t.title,
                    landed=landed, note=f"comment tree from the rendered thread ({served})",
                    partial=t.partial() or not complete, interrupted=not complete)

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
                snap, landed, complete = await cam.snapshot_all(tab)
                if landed.startswith(("http://", "https://")):
                    await check_landing(landed, self.cfg.allow_private_targets)
            finally:
                await asyncio.shield(cam._close_quietly(tab))
        finally:
            await asyncio.shield(cam.drop_session())
        if not landed.startswith(("http://", "https://")):
            # Firefox's own error page (about:neterror) is not the site's.
            return Page(url, error=f"the browser could not load it ({landed.split('?')[0] or 'no URL'})")
        page = Page(url, status=200, markdown=snapshot_markdown(snap), via="camofox/browser", landed=landed,
                    partial=not complete, interrupted=not complete)
        title = re.search(r'(?m)^[ \t]*- heading "((?:[^"\\]|\\.)*)" \[level=1\]', snap)
        page.title = title.group(1) if title else ""
        if view := pdfview.from_text(snap):
            return pdf_fragment(page, view)
        return judged(page, False, self.cfg.min_content_chars)

    async def _scanned_pdf(self, url: str, key, tried: list[str], raw: bool) -> Page:
        """A PDF every tool downloaded but that is page images: OCR it, or say why not. Never
        `blocked`: nothing refused us."""
        if raw:
            return scanned_pdf_failure(url, tried, "raw mode returns no OCR text")
        if not self.cfg.ocr:
            return scanned_pdf_failure(url, tried, "OCR is off")
        if not self.cfg.camofox:
            return scanned_pdf_failure(url, tried, "OCR needs camofox-browser to download it")
        if missing := ocr.available():
            return scanned_pdf_failure(url, tried, f"OCR tools missing ({missing})")
        return await self._measure_attempt("camofox", "ocr", self._ocr_page(url, key, tried))

    async def _ocr_page(self, url: str, key: tuple, tried: list[str]) -> Page:
        # One budget for the download and every page. The download is cut off at it; OCR keeps
        # the pages it read when time runs out (ocr_pdf owns that deadline).
        deadline = time.monotonic() + self.cfg.ocr_timeout
        try:
            try:
                data = await asyncio.wait_for(self._pdf_bytes(url), self.cfg.ocr_timeout)
            except asyncio.TimeoutError:
                return scanned_pdf_failure(url, tried, f"the download ran out of time ({self.cfg.ocr_timeout:g} s)")
            text, done, total = await ocr.ocr_pdf(data, self.cfg.ocr_max_pages, deadline - time.monotonic(),
                                                  self.cfg.ocr_max_pixels, self.cfg.ocr_lang)
        except TargetRefused:
            raise
        except ocr.OcrError as exc:
            return scanned_pdf_failure(url, tried, str(exc))
        except (httpx.HTTPError, RuntimeError, ValueError, OSError) as exc:
            why = _scrub(f"could not download it in the browser: {type(exc).__name__}: {exc}"[:200])
            return scanned_pdf_failure(url, tried, why)
        note = f"no text layer, OCR'd ({done} of {total} pages)"
        tried.append(f"ocr: {note}")
        # Stopped before the page cap (OCR ran out of time): cut short, so not cached, and the
        # next fetch reads it again. Stopping at the cap is a complete answer for that cap.
        interrupted = done < min(total, max(1, self.cfg.ocr_max_pages))
        page = Page(url, status=200, markdown=text, content_type="application/pdf", via="camofox/ocr",
                    tried=tried, note=note, partial=done < total, interrupted=interrupted)
        if not interrupted:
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

    def _ordered_lanes(self, site: str, tool: str, first: Lane | None = None) -> list[Lane]:
        lanes = [lane for lane in self.lanes_for(site) if getattr(lane, tool)]
        if first is not None:
            lanes.remove(first)
            lanes.insert(0, first)
        if self.cfg.adaptive_lanes:
            lanes = self.history.order(lanes, lambda lane: tool, time.monotonic())
        return lanes

    def steps(self, site: str) -> list[tuple[Lane, str]]:
        """The site's lane and tool order, adjusted for recent performance."""
        if self.cfg.ladder == "lane-first":
            lanes = self.lanes_for(site)
            if self.cfg.adaptive_lanes:
                lanes = self.history.order(lanes, lambda lane: "crw" if lane.crw else "trawl", time.monotonic())
            return [(lane, tool) for lane in lanes for tool in ("crw", "trawl") if getattr(lane, tool)]
        return [(lane, tool) for tool in ("crw", "trawl") for lane in self._ordered_lanes(site, tool)]

    async def _lane_attempt(self, lane: Lane, tool: str, url: str, raw: bool, site: str,
                            cap: float, tool_timeout: float, *, continuation: bool = False) -> Page:
        return await self._measure_attempt(lane.name, tool,
                                           asyncio.wait_for(self._one(lane, tool, url, raw, site), cap),
                                           lane_health=not continuation, timeout_is_signal=cap >= tool_timeout,
                                           continuation=continuation)

    async def _measure_attempt(self, lane: str, tool: str, read: Awaitable[Page], *, lane_health: bool = False,
                               timeout_is_signal: bool = True, continuation: bool = False) -> Page:
        attempts = _attempts.get()
        if attempts.count and not continuation:
            self.metrics.inc("bilatu_fetch_fallback_steps_total", lane=lane, tool=tool)
        attempts.count += 1
        started = time.monotonic()
        if self.cfg.adaptive_lanes and lane_health:
            self.history.start(lane, tool, started)
        signal = False
        outcome, reason = "failed", FAILED
        try:
            page = await read
            outcome, reason = metric_outcome(page)
            signal = page.ok or reason in RETRYABLE
            return page
        except TimeoutError:
            reason = TIMEOUT
            signal = timeout_is_signal
            raise
        except TargetRefused:
            reason = "target_refused"
            raise
        except asyncio.CancelledError:
            if attempts.deadline is not None and attempts.deadline <= time.monotonic():
                reason = TIMEOUT
            else:
                outcome = reason = "cancelled"
            raise
        finally:
            now = time.monotonic()
            self.metrics.inc("bilatu_fetch_attempts_total", lane=lane, tool=tool, outcome=outcome, reason=reason)
            self.metrics.observe("bilatu_fetch_attempt_duration_seconds", now - started, lane=lane, tool=tool)
            if self.cfg.adaptive_lanes and lane_health and signal:
                self.history.record(lane, tool, now, now - started, outcome == "ok")

    async def _one(self, lane: Lane, tool: str, url: str, raw: bool, site: str = "") -> Page:
        try:
            # Request the source on the first read for configured hosts. A second
            # fetch might return a different document and would double site traffic.
            source = raw or (urlsplit(url).hostname or "").rstrip(".") in self.cfg.source_html_hosts
            if tool == "crw":
                page = await Crw(lane.crw, self.client, lane.backend_key("crw")).scrape(url, raw=source)
            elif tool == "render":
                page = await Crw(lane.crw, self.client, lane.backend_key("crw")).scrape(url, raw=source, renderer=self.cfg.render_renderer,
                                                               wait_for=self.cfg.render_wait_ms)
            else:
                page = await Trawl(lane.trawl, self.client, lane.backend_key("trawl")).scrape(url, proxy=lane.trawl_proxy(site))
            return await self.converter.prepare(page, raw, tool == "trawl", self.cfg.min_content_chars)
        except ConversionFailed as exc:
            return Page(url, status=page.status, error=str(exc), reason=FAILED)
        except (httpx.HTTPError, OSError) as exc:
            return Page(url, error=_scrub(f"{lane.name}/{tool} unreachable: {type(exc).__name__}"),
                        reason=TIMEOUT if isinstance(exc, httpx.TimeoutException) else BACKEND_UNAVAILABLE)
        except TargetRefused:
            raise
        except (ValueError, TypeError, AttributeError) as exc:
            # An answer of an unexpected shape fails this step; the next tool or lane still runs.
            return Page(url, error=f"{lane.name}/{tool} sent an answer bilatu could not read: {type(exc).__name__}",
                        reason=BACKEND_UNAVAILABLE)


def html_to_text(html: str) -> str:
    """A plain-text fallback for trawl's HTML (crw already returns markdown)."""
    return html_text(html)


# Seconds at most that a step leaves for the steps after it (see the ladder in _fetch).
STEP_RESERVE = 15.0


def scanned_pdf_failure(url: str, tried: list[str], why: str) -> Page:
    tried.append(f"ocr: {why}"[:160])
    return Page(url, status=200, error=f"scanned PDF with no text layer; {why}", reason="pdf_scanned", tried=tried)


def fetch_timeout(url: str, limit: float, tried: list[str]) -> Page:
    return Page(url, error=f"ran out of time after {limit:g} s", tried=tried, reason=TIMEOUT)


def metric_outcome(page: Page) -> tuple[str, str]:
    if page.ok:
        return "ok", "none"
    if page.reason in ("pdf_scanned", "needs_render", *PDF_UNREAD):
        return "failed", page.reason
    return "failed", step_cause(page)


def step_cause(page: Page) -> str:
    """Why one failed step failed: Bilatu's side (busy, timeout, unavailable), the site refusing
    (a refusal, a challenge, an empty shell), or unknown."""
    if page.reason in RETRYABLE or page.reason in (FAILED, GONE):
        return page.reason
    if page.blocked:
        return SITE_BLOCKED
    return FAILED


def summarize(causes: list[str]) -> str:
    """The fetch's reason from its steps' causes. `site_blocked` only when the site refused every
    step: with a step lost to Bilatu's own side, trying again later may work, so that is the
    answer (busy first, then timeout, then an unreachable backend)."""
    if causes and all(c == SITE_BLOCKED for c in causes):
        return SITE_BLOCKED
    if causes and all(c == GONE for c in causes):
        return GONE                 # every exit was told the page is gone (404 or 410)
    for reason in (BACKEND_BUSY, TIMEOUT, BACKEND_UNAVAILABLE):
        if reason in causes:
            return reason
    return FAILED


def _busy_status(exc: Exception) -> bool:
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (429, 503)


def page_bytes(page: Page) -> int:
    """About how much memory a cached page's text takes (characters, not encoded bytes)."""
    return len(page.markdown) + len(page.raw) + len(page.title) + len(page.note)
