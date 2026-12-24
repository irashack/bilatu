"""A large page is converted in a child process: the server goes on answering meanwhile."""
import asyncio
import time

import httpx
import pytest

from bilatu import convert
from bilatu.backends import Page
from bilatu.convert import ConversionFailed, Converter
from bilatu.fetcher import Fetcher
from test_bilatu import cfg, crw_blocked, transport

SECTION = ("<h2>Section {0}</h2><p>Paragraph {0} has a <a href='/r/{0}'>link</a>, <b>bold</b> words &amp; plain "
           "ones, \u4f60\u597d.</p><ul><li>one</li><li>two</li></ul><table><tr><th>k</th></tr><tr><td>{0}</td></tr></table>")


def big(chars):
    body = "".join(SECTION.format(i) for i in range(chars // len(SECTION)))
    return f"<html><head><title>Big</title></head><body><main>{body}</main></body></html>"


async def longest_stall(task):
    """The longest time the event loop went without a turn until `task` was done."""
    worst, last = 0.0, time.monotonic()
    while not task.done():
        await asyncio.sleep(0.01)
        now = time.monotonic()
        worst, last = max(worst, now - last), now
    return worst


async def test_the_event_loop_runs_while_a_large_page_converts():
    html = big(3_000_000)
    routes = {(h, "/v1/scrape"): crw_blocked for h in ("pia-crw", "nord-crw")}
    routes["pia-trawl", "/scrape"] = lambda r: httpx.Response(200, json={"html": html, "statusCode": 200, "tier": 1})
    async with httpx.AsyncClient(transport=transport(routes, [])) as c:
        task = asyncio.create_task(Fetcher(cfg(), c).fetch("https://example.com/big"))
        stall = await longest_stall(task)
    page = task.result()
    assert page.ok and page.title == "Big" and page.raw == html
    assert page.markdown.startswith("## Section 0\n\nParagraph 0 has a [link](/r/0), **bold** words & plain ones, \u4f60\u597d.")
    assert stall < 1, f"the event loop stood still for {stall:.1f} s"


@pytest.mark.parametrize("page", [
    Page("https://e.com/", status=200, raw=big(5000)),
    Page("https://e.com/", status=200, markdown="# Title\n\n" + "words \ud83d of a page\n" * 50),
    Page("https://e.com/", status=404, raw="<html><body>Not found</body></html>"),
    Page("https://e.com/", status=200, raw="<html><body>Enable JavaScript</body></html>"),
])
@pytest.mark.parametrize("raw", [False, True])
async def test_a_child_gives_the_same_page(monkeypatch, page, raw):
    import copy
    here = await Converter().prepare(copy.deepcopy(page), raw, True, 64)
    monkeypatch.setattr(convert, "INLINE_MAX", 0)
    monkeypatch.setattr(convert, "INLINE_MAX_RAW", 0)
    assert await Converter().prepare(copy.deepcopy(page), raw, True, 64) == here


@pytest.mark.parametrize("size", [20_000, 300_000])
async def test_a_page_that_cannot_be_converted_fails_its_step(size):
    page = Page("https://e.com/", status=200, raw="<html><body>" + "<b>x" * size)
    converter = Converter()
    with pytest.raises(ConversionFailed):
        await converter.prepare(page, False, True, 64)
    assert not converter._sizes


async def test_a_cancelled_conversion_kills_its_child(monkeypatch):
    children = []
    start = asyncio.create_subprocess_exec

    async def spawn(*args, **kw):
        children.append(await start(*args, **kw))
        return children[-1]
    monkeypatch.setattr(convert.asyncio, "create_subprocess_exec", spawn)
    converter = Converter()
    page = Page("https://e.com/", status=200, raw=big(3_000_000))
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(converter.prepare(page, False, True, 64), 0.7)
    assert children[0].returncode == -9 and not converter._sizes


async def test_large_pages_take_turns_and_smaller_ones_pass(monkeypatch):
    running, most = [], []
    gate = asyncio.Event()

    async def child(job):
        running.append(len(job))
        most.append(len(running))
        await gate.wait()
        running.pop()
        return {}
    monkeypatch.setattr(convert, "_in_child", child)
    converter = Converter()
    jobs = [asyncio.create_task(converter.prepare(Page("u", raw="x" * n), False, True, 64))
            for n in (12_000_000, 12_000_000, 300_000)]
    await asyncio.sleep(0.1)
    assert len(running) == 2 and sorted(converter._sizes) == [300_000, 12_000_000]
    gate.set()
    await asyncio.gather(*jobs)
    assert max(most) == 2 and not converter._sizes
