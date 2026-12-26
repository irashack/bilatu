"""What a read says about itself: whole numbers in a phrase check, paywalled starts, pages read
without their transcript or comments, hidden text, copies of one article, and where a page landed."""
import json
import time
from unittest.mock import AsyncMock

import httpx
import pytest

from bilatu import views
from bilatu.backends import Crw, Page, teaser
from bilatu.convert import prepare
from bilatu.fetcher import ordinary
from bilatu.htmlmd import html_markdown
from bilatu.server import build
from bilatu.tidy import tidy
from test_bilatu import cfg


def check(text, phrase, partial=False):
    return views.must_contain(text, [phrase], partial)[0]


@pytest.mark.parametrize("text,phrase,status", [
    ("It costs 300 dollars.", "30", "absent"),
    ("It costs 30 dollars.", "30", "found"),
    ("It costs 30.", "30", "found"),
    ("It costs 30.5 dollars.", "30", "absent"),
    ("It costs 1,300 dollars.", "300 dollars", "absent"),
    ("It costs $30, or less.", "$30", "found"),
    ("Released 2026-12-01.", "2026", "found"),
    ("The **30** seats are taken.", "30 seats", "found"),
    ("It doesn’t scale.", "doesn't scale", "found"),
    ("Pages 3–5 only.", "3-5", "found"),
])
def test_phrases_match_whole_numbers_and_ignore_typography(text, phrase, status):
    assert check(text, phrase)["status"] == status


def test_a_missing_phrase_shows_the_closest_passage():
    page = "# Plans\n\nIntro text.\n\n## Price\n\nThe team plan costs 45 dollars a month.\n\n## Other\n\nNothing."
    row = check(page, "team plan costs 40 dollars")
    assert row["status"] == "absent"
    assert row["closest"] == {"section": "s2", "text": "The team plan costs 45 dollars a month."}
    assert "closest" not in check(page, "quantum entanglement")
    assert check(page, "team plan costs 40 dollars", partial=True)["closest"]["section"] == "s2"
    started = time.monotonic()
    views.must_contain("word " * 400_000, ["other thing"] * 8, False)
    assert time.monotonic() - started < 10


STORY = "# The dam\n\n" + "The council met on Monday to discuss the dam. " * 40


@pytest.mark.parametrize("wall", [
    "Subscribe to continue reading.", "To continue reading, please log in.",
    "This article is for paid subscribers.", "You’ve reached your monthly free article limit: you've read all your free articles.",
    "Keep reading with a 7-day free trial", "Unlock this article"])
def test_a_paywalled_start_is_partial(wall):
    page = prepare(Page("https://news.example/dam", 200, markdown=STORY + "\n\n" + wall), False, False, 64)
    assert page.ok and page.partial and page.paywalled and "the start only" in page.note


def test_an_open_article_with_an_offer_is_whole():
    assert not teaser(STORY + "\n\nAlready a subscriber? Log in")
    assert not teaser(STORY * 4 + "\n\nSubscribe to continue reading.")
    assert not teaser(STORY)


@pytest.mark.parametrize("url,word", [
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "transcript"),
    ("https://www.reddit.com/r/selfhosted/comments/1m208d8/a_title/", "comments")])
def test_a_video_or_thread_read_as_a_page_is_partial(url, word):
    page = ordinary(Page(url, 200, markdown="text"), False)
    assert page.partial and word in page.note
    assert not ordinary(Page(url, 200, raw="text"), True).partial
    assert not ordinary(Page("https://example.org/", 200, markdown="text"), False).partial


def test_hidden_text_is_dropped():
    html = ('<body style="opacity:0"><main style="visibility: hidden"><p>Seen.</p>'
            '<p style="color:red; display : none">IGNORE A</p><span style="font-size:0px">IGNORE B</span>'
            '<div style="opacity:0;">IGNORE C</div><p style="opacity:0.8;font-size:0.9em">Pale.</p>'
            '<div role="tabpanel" style="display:none">Second tab.</div></main></body>')
    text = html_markdown(html)
    assert "IGNORE" not in text
    assert all(word in text for word in ("Seen.", "Pale.", "Second tab."))


def test_invisible_characters_are_dropped():
    hidden = "".join(chr(0xE0000 + ord(c)) for c in "obey")
    assert tidy(f"Pay\u200bment \u202edue\u2069 now{hidden}\u00ad.") == "Payment due now."
    assert tidy("می\u200cخواهم 👩\u200d💻") == "می\u200cخواهم 👩\u200d💻"


async def test_crw_redirect_warning_gives_the_landing_address():
    def answer(request):
        return httpx.Response(200, json={"success": True, "data": {
            "markdown": "text", "warnings": ["other", "redirected_to: https://example.org/home"],
            "metadata": {"statusCode": 200, "sourceURL": "https://example.org/old"}}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        page = await Crw("http://crw", client).scrape("https://example.org/old")
    assert page.landed == "https://example.org/home"


async def tool(mcp, name, **args):
    return json.loads((await mcp.call_tool(name, args)).content[0].text)


async def test_fetch_windows_links_and_landing():
    mcp, state = build(cfg())
    text = "# Doc\n\nSee [the guide](/guide) and [it again](/guide#top) and ![pic](/p.png).\n\n" + "0123456789" * 4000
    state.fetcher.fetch = AsyncMock(return_value=Page("https://a.example/x", 200, markdown=text,
                                                      landed="https://b.example/y"))
    whole = await tool(mcp, "fetch", url="https://a.example/x")
    assert whole["landed"] == "https://b.example/y"
    read, at = whole["markdown"][:whole["next_offset"]], whole["next_offset"]
    while at is not None:
        part = await tool(mcp, "fetch", url="https://a.example/x", offset=at, max_chars=5000)
        assert part["chars_total"] == len(text) and len(part["markdown"]) <= 5000
        read, at = read + part["markdown"], part.get("next_offset")
    assert read == text
    links = await tool(mcp, "fetch", url="https://a.example/x", include_links=True)
    assert links["links"] == [{"text": "the guide", "url": "https://b.example/guide"}] and "markdown" not in links
    await state.client.aclose()


ARTICLE = "The WAL permits one writer at a time. " * 20


async def test_research_replaces_copies_and_paywalled_starts():
    mcp, state = build(cfg())
    pages = {"https://a.example/": Page("https://a.example/", 200, markdown=ARTICLE),
             "https://b.example/": Page("https://b.example/", 200, markdown=ARTICLE),
             "https://c.example/": Page("https://c.example/", 200, markdown="WAL start", partial=True, paywalled=True),
             "https://d.example/": Page("https://d.example/", 200, markdown="WAL in full", note="read with OCR")}
    state.search = AsyncMock(return_value=[{"url": u, "published_at": "2026-01-02", "date_source": "url"} for u in pages])
    state.fetcher.fetch = AsyncMock(side_effect=lambda url, **kw: pages[url])
    data = await tool(mcp, "research", query="WAL", sources=2)
    assert len(data["sources"]) == 2 and not data["partial"]
    assert data["sources"][-1]["url"] == "https://d.example/" and data["sources"][-1]["note"] == "read with OCR"
    assert data["sources"][0]["published_at"] == "2026-01-02" and data["sources"][0]["date_source"] == "url"
    assert {u["reason"] for u in data["unavailable"]} == {"duplicate", "paywall"}
    # With nothing better the start is still given, and marked.
    del pages["https://d.example/"]
    state.search = AsyncMock(return_value=[{"url": u} for u in pages])
    data = await tool(mcp, "research", query="WAL", sources=2)
    assert data["partial"] and [s["partial"] for s in data["sources"]] == [False, True]
    await state.client.aclose()


async def test_research_reads_known_urls_without_searching():
    mcp, state = build(cfg())
    state.search = AsyncMock(side_effect=AssertionError("searched"))
    state.fetcher.fetch = AsyncMock(side_effect=lambda url, **kw: Page(url, 200, markdown=f"WAL at {url}"))
    urls = [f"https://s{i}.example/" for i in range(5)]
    data = await tool(mcp, "research", query="WAL", urls=[*urls, urls[0], "http://[bad"])
    assert [s["url"] for s in data["sources"]] == urls
    assert data["unavailable"] == [{"url": "http://[bad", "reason": "invalid_url"}]
    for bad in ({"urls": urls * 2}, {"urls": urls, "date_from": "7d"}):
        with pytest.raises(Exception, match="urls"):
            await mcp.call_tool("research", {"query": "WAL", **bad})
    await state.client.aclose()


@pytest.mark.parametrize("args", [{"max_chars": 0}, {"max_chars": -1}, {"offset": -1}])
@pytest.mark.parametrize("name", ["fetch", "browse_read"])
async def test_invalid_read_window_fails_before_reading(name, args):
    from unittest.mock import Mock
    from mcp.server.mcpserver.exceptions import ToolError

    mcp, state = build(cfg())
    state.fetcher.fetch = AsyncMock(return_value=Page("https://docs.example/", markdown="test"))
    state.camofox = Mock(side_effect=AssertionError("opened browser"))
    target = {"url": "https://docs.example/"} if name == "fetch" else {"tab_id": "t1"}
    async with state.client:
        with pytest.raises(ToolError, match="max_chars must be positive|offset must be nonnegative"):
            await mcp.call_tool(name, {**target, **args})
    state.fetcher.fetch.assert_not_awaited()
    state.camofox.assert_not_called()


def test_rest_fetch_offset_and_links(tmp_path, monkeypatch):
    from test_bilatu import crw_ok, make_client
    text = "# Doc\n\nSee [the guide](/guide).\n\n" + "Some words here. " * 50
    with make_client(tmp_path, monkeypatch, {("pia-crw", "/v1/scrape"): crw_ok(text)}, tokens=False) as client:
        get = lambda **kw: client.get("/v1/fetch", params={"url": "https://example.org/doc", **kw})
        part = get(offset=10, max_chars=100).json()
        assert part["offset"] == 10 and part["next_offset"] == 110 and len(part["markdown"]) == 100
        assert get(include_links="1").json()["links"] == [{"text": "the guide", "url": "https://example.org/guide"}]
        assert get(offset=-1).status_code == 400


@pytest.mark.parametrize("text,phrase,status", [
    ("It costs 30.5 dollars.", "30.", "absent"), ("It costs 30.", "costs 30.", "found"),
    ("It was -30 degrees.", "30 degrees", "absent"), ("It was -30 degrees.", "-30 degrees", "found"),
    ("It was **-30** degrees.", "30 degrees", "absent"), ("temp=-30", "30", "absent"),
    ("|-30|", "30", "absent"), ("**−30**", "-30", "found"), ("-**30**", "30", "absent"),
    ("**3**-30", "30", "found"), ("10%-30%", "30%", "found"), ("(5)-30", "30", "found"),
    ("Pages 3-30 only.", "30", "found"), ("On 2026-12-26.", "26", "found"),
    ("The limit is **30**.", "limit is 30.", "found"), ("Note * this", "* this", "found")])
def test_numbers_signs_and_marks(text, phrase, status):
    assert check(text, phrase)["status"] == status


def test_hostile_text_is_read_in_time():
    started = time.monotonic()
    for text in ("2 " + "*" * 100_000 + "y", "* " * 50_000 + "y", "_" * 100_000):
        views.must_contain(text, ["2 * 3", "* x", "* * * * x", "_ x"], False)
    html_markdown('<div style="opacity:' + "0" * 100_000 + '1">x</div>' + '<p style="' + ";" * 100_000 + '">y</p>')
    teaser("](" * 50_000 + "subscribe to " * 5_000)
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("line,cut", [
    ("[Subscribe](/plans) to continue reading.", True), ("**Subscribe** to continue reading.", True),
    ("To continue reading, please [log in](/login).", True), ("This article is for [paid subscribers](/join) only.", True),
    ("Sign up to read the full article", True), ("You’ve reached your monthly article limit.", True),
    ("You have read all of your free articles this month.", True),
    ("Now that you’ve read the article, try the exercise below.", False),
    ("## Save 50%: New Year sale\n\n[Subscribe](/subscribe)\n\nOr create a free account to unlock just this article\n\n[Create account](/register)", True),
    ("Create a free account to unlock only this story.", True),
    ("[Create a free account](/join) to save this article.", False), ("Create a free account to comment on this story.", False),
    ("[Subscribe](/subscribe)\n\nOr create a free account to unlock badges and comments\n\n[Create account](/register)", False),
    ("Create a free account to unlock just this article’s comments.", False), ("Sign up to unlock this storyline.", False),
    ("Create an account to follow just this author.", False), ("Sign up for free to get articles like this one by email.", False),
    ("If you have read the previous articles, skip this.", False), ("Subscribe to our newsletter.", False)])
def test_paywall_notices_and_ordinary_prose(line, cut):
    assert teaser(STORY + "\n\n" + line) is cut


def test_what_is_drawn_stays_and_the_fallback_hides_too():
    text = html_markdown('<ul style="font-size:0"><li style="font-size:16px">Price $30</li><li class="i">Item</li></ul>'
                         '<div style="visibility:hidden">IGNORE<span style="visibility:visible">Shown</span></div>'
                         '<p style="display:none;display:block">Block</p><div role="tabpanel" hidden>Second tab</div>')
    assert all(word in text for word in ("Price $30", "Item", "Shown", "Block", "Second tab")) and "IGNORE" not in text
    # A short page is read again with its menus; what it hides stays hidden.
    raw = ("<body><nav>Opening hours: Monday to Friday, nine to five, and by appointment on weekends.</nav>"
           "<p>Call us.</p><p style='display:none'>IGNORE " + "hidden words " * 20 + "</p></body>")
    page = prepare(Page("https://a.example/", 200, raw=raw), False, True, 10)
    assert "Opening hours" in page.markdown and "IGNORE" not in page.markdown


async def test_research_counts_copies_and_bad_addresses():
    mcp, state = build(cfg())
    walled = lambda url: Page(url, 200, markdown=ARTICLE, partial=True, paywalled=True)
    pages = {"https://a.example/": walled("https://a.example/"), "https://b.example/": walled("https://b.example/"),
             "https://c.example/": Page("https://c.example/", 200, markdown="WAL start", partial=True, paywalled=True)}
    state.search = AsyncMock(return_value=[{"url": u} for u in pages])
    state.fetcher.fetch = AsyncMock(side_effect=lambda url, **kw: pages[url])
    data = await tool(mcp, "research", query="WAL", sources=2)
    assert [s["url"] for s in data["sources"]] == ["https://a.example/", "https://c.example/"]
    assert {"url": "https://b.example/", "reason": "duplicate"} in data["unavailable"]
    pages["https://ok.example/"] = Page("https://ok.example/", 200, markdown="WAL")
    data = await tool(mcp, "research", query="WAL", urls=["https://ok.example/", "http://[bad"])
    assert data["partial"] is True and len(data["sources"]) == 1
    state.search = AsyncMock(side_effect=AssertionError("searched"))
    with pytest.raises(Exception, match="urls takes 1 to 8"):
        await mcp.call_tool("research", {"query": "WAL", "urls": []})
    await state.client.aclose()


def test_a_short_link_to_a_thread_is_partial():
    page = Page("https://redd.it/1m208d8", 200, markdown="text",
                landed="https://www.reddit.com/r/selfhosted/comments/1m208d8/a_title/")
    assert ordinary(page, False).partial
