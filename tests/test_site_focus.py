"""Keeping a search, a map and a crawl to what was asked for, and saying when a crawl is incomplete."""
import json

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from bilatu import server
from bilatu.paths import matching_links
from bilatu.search import SearchOptions, host_matches
from test_bilatu import cfg, transport

LONG = "Plain sentences about the weather in the hills. " * 40


def rows(*urls):
    return httpx.Response(200, json={"results": [{"url": u, "title": "T", "snippet": "s"} for u in urls]})


async def tool(routes, name, args, **kw):
    mcp, state = server.build(cfg(**kw))
    await state.client.aclose()
    async with httpx.AsyncClient(transport=transport(routes, [])) as client:
        state.client = client
        result = await mcp.call_tool(name, args)
    if result.structured_content:                   # a list
        return result.structured_content["result"]
    return json.loads(result.content[0].text)


def test_host_matches_takes_subdomains_but_not_lookalikes():
    assert host_matches("https://docs.python.org/3/", ["python.org"])
    assert host_matches("https://python.org./", ["*.python.org"])
    assert not host_matches("https://notpython.org/", ["python.org"])
    assert not host_matches("https://python.org.evil.example/", ["python.org"])
    assert not host_matches("http://[bad/", ["python.org"])


async def test_include_domains_reaches_the_engines_and_filters_what_they_send():
    asked = []

    def degoog(r):
        asked.append(r.url.params["q"])
        return rows("https://docs.python.org/3/a", "https://spam.example/", "https://notpython.org/")
    found = await tool({("degoog", "/api/search"): degoog}, "search",
                       {"query": "asyncio", "include_domains": ["python.org"]})
    assert asked == ["asyncio site:python.org"]
    assert [r["url"] for r in found] == ["https://docs.python.org/3/a"]


async def test_exclude_domains_tops_up_from_the_next_backend():
    found = await tool({("degoog", "/api/search"): lambda r: rows("https://a.spam.example/", "https://one.example/"),
                        ("searx", "/search"): lambda r: rows("https://two.example/", "https://spam.example/")},
                       "search", {"query": "x", "exclude_domains": ["spam.example"], "limit": 2},
                       searxng="http://searx")
    assert {r["url"] for r in found} == {"https://one.example/", "https://two.example/"}


async def test_nothing_on_the_site_is_an_empty_list_not_an_outage():
    def degoog(r):
        return rows() if "site:" in r.url.params["q"] else rows("https://elsewhere.example/")
    assert await tool({("degoog", "/api/search"): degoog}, "search",
                      {"query": "x", "include_domains": ["docs.example"]}) == []
    with pytest.raises(ToolError, match="search degraded"):
        await tool({("degoog", "/api/search"): lambda r: rows()}, "search",
                   {"query": "x", "include_domains": ["docs.example"]})


async def test_domain_filters_are_checked_and_news_is_passed_on():
    with pytest.raises(ToolError, match="include_domains must contain hostnames"):
        await tool({}, "search", {"query": "x", "include_domains": ["https://docs.example/a"]})
    kinds = []

    def degoog(r):
        kinds.append(r.url.params["type"])
        return rows("https://paper.example/")
    await tool({("degoog", "/api/search"): degoog}, "search", {"query": "x", "news": True})
    assert kinds == ["news"]


def test_a_long_list_of_sites_only_filters():
    many = SearchOptions.parse(None, None, False, None, False, [f"s{i}.example" for i in range(5)])
    assert many.engine_query("q") == "q"
    two = SearchOptions.parse(None, None, False, None, False, ["a.example", "b.example"])
    assert two.engine_query("q") == "q (site:a.example OR site:b.example)"


def test_matching_links_ignores_a_word_every_link_has():
    links = ["https://docs.example/", "https://docs.example/billing", "https://docs.example/api/auth"]
    assert matching_links(links, "docs auth") == ["https://docs.example/api/auth"]
    assert matching_links(links, "docs") == links


async def test_map_search_finds_a_page_past_the_limit():
    links = [f"https://docs.example/p{i}" for i in range(300)] + ["https://docs.example/api/authentication"]
    routes = {("pia-crw", "/v1/map"): lambda r: httpx.Response(
        200, json={"links": links[:json.loads(r.content)["limit"]]})}
    args = {"url": "https://docs.example/", "limit": 5}
    assert await tool(routes, "map_site", args) == links[:5]
    assert await tool(routes, "map_site", {**args, "search": "api authentication"}) == [links[-1]]
    with pytest.raises(ToolError, match="none of the 301 links"):
        await tool(routes, "map_site", {**args, "search": "pricing"})


async def site_map(monkeypatch, took, links, page="[Guide](/guide) [Home](/)", want=1000, timeout=45):
    """State.site_map against a crw that answers with `links` after `took` seconds (None: never)."""
    clock = [100.0]
    monkeypatch.setattr("time.monotonic", lambda: clock[0])
    asked = []

    def crw(r):
        asked.append(json.loads(r.content))
        if took is None:
            raise httpx.ReadTimeout("", request=r)
        clock[0] += took
        return httpx.Response(200, json={"success": True, "data": {"links": links}})

    routes = {("pia-crw", "/v1/map"): crw, ("pia-crw", "/v1/scrape"): lambda r: httpx.Response(200, json={
        "success": True, "data": {"markdown": LONG + page, "metadata": {"statusCode": 200}}})}
    _, state = server.build(cfg())
    await state.client.aclose()
    async with httpx.AsyncClient(transport=transport(routes, [])) as client:
        state.client = state.fetcher.client = client
        return *await state.site_map("https://docs.example/", want, timeout=timeout), asked


async def test_a_large_site_is_mapped_as_far_as_the_time_goes(monkeypatch):
    many = [f"https://docs.example/p{i}" for i in range(300)]
    links, missing, asked = await site_map(monkeypatch, 33.1, many)
    assert links == many and "found by then" in missing
    assert asked == [{"url": "https://docs.example/", "limit": 1000, "timeout": 35}], "crw must know when to stop"
    # Done in time, or as many as were asked for: nothing is known to be missing.
    assert (await site_map(monkeypatch, 9, many))[1] == ""
    assert (await site_map(monkeypatch, 33.1, many, want=300))[:2] == (many, "")
    # A short limit: crw stops after 1 s, and an answer before that is a whole one.
    assert (await site_map(monkeypatch, 0.6, many, timeout=4.5))[1] == ""
    assert "found by then" in (await site_map(monkeypatch, 1.1, many, timeout=4.5))[1]


@pytest.mark.parametrize("took,links", [(None, []), (33.1, ["https://docs.example/"])])
async def test_a_site_that_cannot_be_mapped_gives_the_page_s_own_links(monkeypatch, took, links):
    found, missing, _ = await site_map(monkeypatch, took, links)
    assert "https://docs.example/guide" in found and len(found) == len(set(found))
    assert "only the links on the page itself" in missing


async def test_map_site_says_when_links_are_missing(monkeypatch):
    async def cut_short(self, url, want, timeout):
        return ["https://docs.example/", "https://docs.example/api/auth"], "too large"
    monkeypatch.setattr(server.State, "site_map", cut_short)
    mcp, state = server.build(cfg())
    try:
        args = {"url": "https://docs.example/"}
        for search, result in (("", ["https://docs.example/", "https://docs.example/api/auth"]), ("auth", ["https://docs.example/api/auth"])):
            answer = await mcp.call_tool("map_site", {**args, "search": search})
            wanted = {"result": result, "partial": True, "note": "too large"}
            assert answer.structured_content == wanted and json.loads(answer.content[0].text) == wanted
        with pytest.raises(ToolError, match=r"none of the 2 links.*not every link was seen \(too large\), so the page may still exist"):
            await mcp.call_tool("map_site", {**args, "search": "pricing"})

        async def whole(self, url, want, timeout):
            return ["https://docs.example/"] * (want if want == 1000 else 1), ""
        monkeypatch.setattr(server.State, "site_map", whole)
        assert (await mcp.call_tool("map_site", args)).structured_content == {"result": ["https://docs.example/"]}
        answer = await mcp.call_tool("map_site", {**args, "search": "docs", "limit": 1})
        assert answer.structured_content["note"] == "only the first 1000 links of the site were searched"
    finally:
        await state.client.aclose()


def crawl_routes(pages, status="completed", asked=None):
    def start(r):
        if asked is not None:
            asked.append(json.loads(r.content)["limit"])
        return httpx.Response(200, json={"id": "j1"})
    data = [{"markdown": md, "metadata": {"sourceURL": u, "url": u}} for u, md in pages]
    return {("pia-crw", "/v1/crawl"): start,
            ("pia-crw", "/v1/crawl/j1"): lambda r: httpx.Response(200, json={"status": status, "data": data})}


PAGES = [("https://docs.example/docs/install", "# Install\n\n" + LONG),
         ("https://docs.example/docs/auth", "# Start\n\n" + LONG + "\n\n## Tokens\n\nA token expires after 90 days.\n\n## More\n\n" + LONG),
         ("https://docs.example/blog/token", "# Blog\n\nOur token story. " + LONG),
         ("https://docs.example/docs/blocked", "Just a moment...")]


async def test_crawl_keeps_the_asked_paths_and_the_sections_that_answer():
    asked = []
    out = await tool(crawl_routes(PAGES, asked=asked), "crawl",
                     {"url": "https://docs.example/", "query": "when does a token expire", "max_chars": 1200,
                      "include_paths": ["^/docs/"]})
    assert asked == [50] and out["status"] == "completed" and out["partial"] is False
    assert out["skipped"] == 2                      # the blog, and the challenge page
    install, auth = out["pages"]
    assert install == {"url": PAGES[0][0], "no_match": True}
    assert "expires after 90 days" in auth["markdown"] and len(auth["markdown"]) <= 1200
    assert auth["chars_total"] == len(PAGES[1][1])


async def test_crawl_says_when_it_did_not_finish():
    out = await tool(crawl_routes(PAGES[:1], status="failed"), "crawl", {"url": "https://docs.example/"})
    assert out["partial"] is True and out["status"] == "failed" and len(out["pages"]) == 1
    with pytest.raises(ToolError, match="not a regular expression"):
        await tool({}, "crawl", {"url": "https://docs.example/", "include_paths": ["("]})


async def test_crawl_shares_its_budget():
    out = await tool(crawl_routes(PAGES[:2]), "crawl", {"url": "https://docs.example/", "max_chars": 3000})
    assert sum(len(p["markdown"]) for p in out["pages"]) <= 3000
    assert all(p["chars_total"] > len(p["markdown"]) for p in out["pages"])


def test_dates_can_be_counted_back_from_today(monkeypatch):
    from datetime import date

    from bilatu import search
    monkeypatch.setattr(search, "_today", lambda: date(2026, 12, 26))
    bounds = lambda value: SearchOptions.parse(value, None, False, None, False).date_from
    assert [bounds(v) for v in ("7d", "2w", "3mo", "1y")] == ["2026-12-19", "2026-12-12", "2026-09-27", "2025-12-26"]
    for bad in ("7", "yesterday", "-7d", "9999d"):
        with pytest.raises(ValueError, match="or a time ago"):
            bounds(bad)


async def test_a_path_filter_that_ran_out_of_time_is_not_a_finished_crawl(monkeypatch):
    from bilatu import paths
    monkeypatch.setattr(paths, "MATCH_BUDGET", 0.0)
    out = await tool(crawl_routes(PAGES[:2]), "crawl", {"url": "https://docs.example/", "include_paths": ["^/"]})
    assert out["partial"] is True and out["status"] == "path_filter_timeout" and out["pages"] == []


async def test_research_leaves_out_a_page_that_redirected_off_the_asked_sites():
    from unittest.mock import AsyncMock

    from bilatu.backends import Page
    mcp, state = server.build(cfg())
    state.search = AsyncMock(return_value=[{"url": "https://docs.example/a"}, {"url": "https://docs.example/b"}])
    state.fetcher.fetch = AsyncMock(side_effect=lambda url, **kw: Page(
        url, 200, markdown=f"WAL notes at {url}",
        landed="https://publisher.example/a" if url.endswith("a") else "https://www.docs.example/b"))
    out = json.loads((await mcp.call_tool("research", {"query": "WAL", "sources": 1,
                                                       "include_domains": ["docs.example"]})).content[0].text)
    assert [s["url"] for s in out["sources"]] == ["https://docs.example/b"]
    assert out["unavailable"] == [{"url": "https://docs.example/a", "reason": "other_site"}]
    await state.client.aclose()


def test_a_bad_entry_does_not_switch_a_domain_filter_off():
    assert host_matches("https://evil.example/", ["http://[bad/", "evil.example"])
    assert host_matches("https://evil.example/", ["https://evil.example./"])
    assert host_matches("https://a.evil.example/", ["https://*.evil.example"])
    # A browser reads the backslash as a slash and opens evil.example.
    assert not host_matches("https://evil.example\\@python.example/", ["python.example"])
    assert host_matches("https://evil.example\\@python.example/", ["evil.example"])
    assert not host_matches("https://notevil.example/", ["evil.example"]) and not host_matches("nonsense", [""])


def test_a_word_in_every_link_counts_when_no_other_is_found():
    links = ["https://docs.example/api/v1", "https://docs.example/api/v2"]
    assert matching_links(links, "api pricing") == links


async def test_crawl_leaves_out_bad_addresses_and_does_not_name_its_backend():
    pages = [("https://docs.example/ok", PAGES[0][1]), ("http://[bad", PAGES[0][1]), ("", PAGES[0][1])]
    out = await tool(crawl_routes(pages), "crawl", {"url": "https://docs.example/"})
    assert [p["url"] for p in out["pages"]] == ["https://docs.example/ok"] and out["skipped"] == 2
    with pytest.raises(ToolError, match="the crawl failed") as err:
        await tool({("pia-crw", "/v1/crawl"): lambda r: httpx.Response(500)}, "crawl", {"url": "https://docs.example/"})
    assert "pia-crw" not in str(err.value)


def test_addresses_without_a_name_are_scrubbed():
    from bilatu.backends import _scrub
    assert _scrub("bad key at 10.0.0.5:9377 or [::1]:9377") == "bad key at <host> or <host>"
