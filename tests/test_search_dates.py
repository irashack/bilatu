"""A date bound returns recent pages: the range reaches the engines, and results are dated by what
the engines show when no publication field comes back."""
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from bilatu.backends import SearXNG
from bilatu.engines import LaneSearch, SearchDegraded
from bilatu.search import SearchOptions, combine_results, inferred_date
from test_lane_search import DDG, crw_engines, slow_state
from test_search_options import reply, result

TODAY = datetime.now(timezone.utc).date()


def days_ago(n):
    return (TODAY - timedelta(days=n)).isoformat()


@pytest.mark.parametrize("snippet, day", [
    ("Dec 4, 2025 ... tvOS arrives later this month", "2025-12-04"),
    ("December 14, 2025 \u2026 Everything new", "2025-12-14"),
    ("Sept. 3, 2025 \u00b7 A post", "2025-09-03"),
    ("2025-10-20 ... Released", "2025-10-20"),
    ("6 days ago \u00b7 This site", days_ago(6)),
    ("On Dec 4, 2025 ... the page's own words", None),
    ("Dec 4, 2025 was the day it shipped", None),
    ("Dec 4, 2025 - a changelog line", None),
    ("Feb 30, 2025 ... no such day", None),
    ("Marching 4, 2025 ... no such month", None),
    ("Jan 1, 2999 ... an event", None),
    ("", None)])
def test_only_the_engines_own_date_prefix_dates_a_result(snippet, day):
    got = inferred_date({"url": "https://example.org/", "snippet": snippet})
    assert got == ({"published_at": day, "date_source": "snippet"} if day else {})


@pytest.mark.parametrize("path, day", [
    ("/2025/12/14/tvos", "2025-12-14"), ("/2025/10/story", None), ("/2025/13/40/x", None),
    ("/a?next=/2025/12/14/", None), ("/2999/01/01/", None)])
def test_a_full_date_in_the_path_dates_a_result(path, day):
    got = inferred_date({"url": "https://example.org" + path, "snippet": ""})
    assert got == ({"published_at": day, "date_source": "url"} if day else {})


def test_publication_fields_win_and_a_duplicates_snippet_still_dates_the_row():
    def row(url, snippet, **fields):
        return {"url": url, "title": "T", "snippet": snippet, "engines": ["e"], **fields}
    field, conflict, dup = combine_results([
        [row("https://a.example/", "Dec 4, 2025 ... x", published_at="2024-01-01"),
         row("https://b.example/", "Dec 4, 2025 ... x", published_at="2024-01-01"),
         row("https://c.example/", "plain")],
        [row("https://b.example/", "x", published_at="2024-02-02"),
         row("https://c.example/", "Dec 5, 2025 ... x")]])
    assert field["published_at"] == "2024-01-01" and "date_source" not in field
    assert conflict["published_at"] is None and "date_source" not in conflict
    assert (dup["published_at"], dup["date_source"]) == ("2025-12-05", "snippet")


def test_combining_again_keeps_an_inferred_date_apart_from_a_publication_field():
    row = {"url": "https://a.example/", "title": "T", "snippet": "Dec 4, 2025 ... x", "engines": ["e"]}
    once = combine_results([[row]])
    assert combine_results([once]) == once
    assert once[0]["date_source"] == "snippet"
    both = combine_results([once, [row | {"published_at": "2025-12-01"}]])
    assert both[0]["published_at"] == "2025-12-01" and "date_source" not in both[0]


async def test_a_start_date_returns_recent_pages():
    asked = []

    def degoog(req):
        asked.append(dict(req.url.params))
        recent = datetime.now(timezone.utc) - timedelta(days=9)
        return reply(result("https://recent.example/", title="Recent") | {
                         "snippet": f"{recent:%b} {recent.day}, {recent.year} ... New features"},
                     result(f"https://news.example/{TODAY - timedelta(days=3):%Y/%m/%d}/story"),
                     result("https://old.example/") | {"snippet": "Feb 5, 2023 ... Old thread"},
                     result("https://undated.example/"))

    state = slow_state({("degoog", "/api/search"): degoog})
    async with state.client:
        rows = await state.search("release notes", 8, date_from=days_ago(30))
        assert [(r["url"].split("/")[2], r["published_at"], r["date_source"]) for r in rows] == [
            ("recent.example", days_ago(9), "snippet"), ("news.example", days_ago(3), "url")]
        assert (asked[0]["time"], asked[0]["dateFrom"], asked[0]["dateTo"]) == (
            "custom", days_ago(30), TODAY.isoformat())
        await state.search("release notes", 8)
        assert "time" not in asked[1]


async def test_the_lanes_add_ddg_results_limited_to_the_range(monkeypatch):
    urls = []
    crw = crw_engines({"html.duckduckgo.com": DDG})

    def spy(req):
        urls.append(httpx.Response(200, content=req.content).json()["url"])
        return crw(req)

    state = slow_state({("degoog", "/api/search"): lambda r: reply(
                            result("https://dated.example/", publishedAt="2026-01-05")),
                        ("pia-crw", "/v1/scrape"): spy, ("nord-crw", "/v1/scrape"): spy},
                       lane_search=("duckduckgo",))
    async with state.client:
        rows = await state.search("linux", 8, date_from="2026-01-01", date_to="2026-01-31")
    assert urls[0].endswith("&df=2026-01-01..2026-01-31")
    assert rows[0]["url"] == "https://dated.example/" and "date_source" not in rows[0]
    assert [r["date_source"] for r in rows[1:]] == ["engine_range"] * 2
    assert all("published_at" not in r for r in rows[1:])
    assert state.metrics.get("bilatu_searches_total", outcome="ok") == 1


async def test_a_failed_top_up_keeps_the_results_and_enough_results_need_none(monkeypatch):
    calls = []

    async def lanes(self, *a, **kw):
        calls.append(kw)
        return []

    monkeypatch.setattr(LaneSearch, "search", lanes)
    state = slow_state({("degoog", "/api/search"): lambda r: reply(
        result("https://example.org/", publishedAt="2026-01-05"))}, lane_search=("duckduckgo",))
    async with state.client:
        assert len(await state.search("data", 1, date_from="2026-01-01")) == 1
        assert calls == []
        assert len(await state.search("data", 8, date_from="2026-01-01")) == 1
        assert calls[0]["budget"] <= 10


async def test_an_empty_range_is_no_results_but_a_dead_search_is_degraded():
    answers = {"rows": [result("https://example.org/")]}
    state = slow_state({("degoog", "/api/search"): lambda r: reply(
        *([] if "time" in r.url.params else answers["rows"]))})
    async with state.client:
        assert await state.search("data", 8, date_from=days_ago(2)) == []
        answers["rows"] = []
        with pytest.raises(SearchDegraded):
            await state.search("other", 8, date_from=days_ago(2))


@pytest.mark.parametrize("ago, window", [(0, "day"), (5, "month"), (90, "year"), (900, None)])
def test_searxng_window_holds_the_range(ago, window):
    assert SearXNG.time_range((days_ago(ago), TODAY.isoformat())) == window


def test_date_range_fills_in_the_open_end():
    def parse(start, end):
        return SearchOptions.parse(start, end, False, None, False).date_range
    assert parse(None, None) is None
    assert parse("2026-01-01", None) == ("2026-01-01", TODAY.isoformat())
    assert parse(None, "2026-01-01") == ("1990-01-01", "2026-01-01")
