"""How much runs at once, how much of an answer is read, and which finished crawls are kept."""
import asyncio
import time

import httpx
import pytest

from bilatu import backends, firecrawl, limits, server
from bilatu.backends import AnswerTooLarge, Crw, Page
from bilatu.fetcher import Fetcher
from bilatu.limits import Busy, Slots
from test_bilatu import cfg

MINE, THEIRS = "tok-mine-123", "tok-theirs-456"


async def test_slots_hold_each_owner_and_all_to_their_limit():
    slots = Slots(3, 2)
    assert slots.take("a") and slots.take("a") and not slots.take("a") and slots.full_for("a")
    assert slots.take("b") and not slots.take("b") and not slots.full_for("b")
    slots.give("a")
    assert slots.take("b")


async def test_waiting_is_in_order_and_skips_an_owner_at_its_limit():
    slots, order = Slots(3, 2), []

    async def work(owner, name):
        async with slots.hold(owner, 5):
            order.append(name)
    for owner in ("a", "a", "b"):
        assert slots.take(owner)
    waiting = [asyncio.create_task(work(o, n)) for o, n in (("a", "a3"), ("b", "b2"), ("a", "a4"))]
    await asyncio.sleep(0)
    slots.give("b")                     # "a" is at its limit: its first waiter must not hold up "b"
    await asyncio.sleep(0.01)
    assert order == ["b2"]
    slots.give("a")
    await asyncio.gather(*waiting)
    assert order == ["b2", "a3", "a4"] and dict(slots.held) == {"a": 1}


async def test_no_place_is_lost_to_a_caller_that_gave_up():
    slots = Slots(1)
    assert slots.take()
    with pytest.raises(Busy):
        async with slots.hold(wait=0.01):
            raise AssertionError("no place was free")

    async def work():
        async with slots.hold(wait=5):
            await asyncio.sleep(5)
    for given_first in (False, True):
        task = asyncio.create_task(work())
        await asyncio.sleep(0)
        if given_first:
            slots.give()                # the place arrives and the caller is cancelled at once
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not slots.held and not slots._waiting and slots.take()


async def test_page_reads_at_once(monkeypatch):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as c:
        fetcher = Fetcher(cfg(), c)
        fetcher.slots = Slots(2)
        running = most = 0

        async def read(lane, tool, url, *rest):
            nonlocal running, most
            running, most = running + 1, max(most, running + 1)
            await asyncio.sleep(0.02)
            running -= 1
            return Page(url, status=200, markdown="text " * 200)
        monkeypatch.setattr(fetcher, "_one", read)
        pages = await asyncio.gather(*(fetcher.fetch(f"https://site{n}.example/") for n in range(7)))
        assert all(p.ok for p in pages) and most == 2 and not fetcher.slots.held

        assert fetcher.slots.take() and fetcher.slots.take()
        started = time.monotonic()
        page = await fetcher.fetch("https://late.example/", deadline=0.1)
        assert page.reason == "timeout" and time.monotonic() - started < 2
        page = await fetcher._run_fetch("https://late.example/", ("md", "u"), False, time.monotonic() + 0.05, 0.05, False)
        assert page.reason == "timeout" and "other reads" in page.tried[0]


async def test_reads_waiting_for_one_site_leave_places_to_others(monkeypatch):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as c:
        fetcher = Fetcher(cfg(), c)
        fetcher.slots, go = Slots(2), asyncio.Event()

        async def read(lane, tool, url, *rest):
            if "busy" in url:
                await go.wait()
            return Page(url, status=200, markdown="text " * 200)
        monkeypatch.setattr(fetcher, "_one", read)
        busy = [asyncio.create_task(fetcher.fetch(f"https://busy.example/{n}")) for n in range(4)]
        await asyncio.sleep(0.05)
        assert (await fetcher.fetch("https://other.example/", deadline=2)).ok
        go.set()
        for task in busy:
            task.cancel()
        await asyncio.gather(*busy, return_exceptions=True)
        assert not fetcher.slots.held


async def endless(sent):
    while True:
        sent.append(1)
        yield b" " * 1000


async def test_an_answer_of_crw_is_read_up_to_its_limit(monkeypatch):
    monkeypatch.setattr(backends, "CRW_ANSWER_MAX", 10_000)
    monkeypatch.setattr(backends, "CRW_CRAWL_MAX", 10_000)
    sent, seen = [], []

    def handle(req):
        seen.append((req.method, req.url.path))
        if req.url.path == "/v1/crawl":
            return httpx.Response(200, json={"id": "j1"})
        if req.method == "DELETE":
            return httpx.Response(200, json={})
        return httpx.Response(200, content=endless(sent))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as c:
        crw = Crw("http://crw", c)
        page = await asyncio.wait_for(crw.scrape("https://example.org/"), 5)
        assert not page.ok and "too large" in page.error
        with pytest.raises(AnswerTooLarge):
            await asyncio.wait_for(crw.crawl_job("https://example.org/", 5, 1), 5)
        with pytest.raises(AnswerTooLarge):
            await asyncio.wait_for(crw.map("https://example.org/"), 5)
    assert len(sent) <= 3 * 12 and ("DELETE", "/v1/crawl/j1") in seen


@pytest.mark.parametrize("answer", [httpx.Response(200, json={"id": "j1"}), httpx.Response(500)])
async def test_a_crawl_canceled_while_it_starts_is_canceled_in_crw(answer):
    asked, go, seen = asyncio.Event(), asyncio.Event(), []

    async def handle(req):
        seen.append(req.method)
        if req.method == "POST":
            asked.set()
            await go.wait()
            return answer
        return httpx.Response(200, content=endless([]))         # an answer without an end is not read
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as c:
        task = asyncio.create_task(Crw("http://crw", c).crawl_job("https://example.org/", 5, 1))
        await asked.wait()
        task.cancel()
        await asyncio.sleep(0.01)
        go.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
    assert seen == (["POST", "DELETE"] if answer.status_code == 200 else ["POST"])


@pytest.fixture
def busy_app(tmp_path, monkeypatch):
    """An app whose crawls run until `go` is set, with the callers' headers."""
    go = []

    async def job(self, url, limit, depth, poll_seconds=120):
        while not go:
            await asyncio.sleep(0.01)
        return "completed", []
    monkeypatch.setattr(Crw, "crawl_job", job)
    for module in (server, __import__("bilatu.tavily", fromlist=["x"])):
        monkeypatch.setattr(module, "CRAWL_WAIT_SECONDS", 0.05)
    tokens = tmp_path / "tokens"
    tokens.write_text(f"mine:{MINE}\ntheirs:{THEIRS}\n")
    return server.asgi_app(cfg(tokens_file=str(tokens))), go


def test_crawls_of_the_compatible_apis_count_together(busy_app):
    from starlette.testclient import TestClient
    app, go = busy_app
    mine, theirs = ({"Authorization": f"Bearer {t}"} for t in (MINE, THEIRS))
    body = {"url": "https://docs.example/"}
    with TestClient(app) as c:
        jobs = [c.post("/v2/crawl", json=body, headers=mine) for _ in range(limits.CRAWLS_PER_TOKEN)]
        assert [r.status_code for r in jobs] == [200, 200]
        assert c.post("/v2/crawl", json=body, headers=mine).status_code == 429
        r = c.post("/crawl", json=body, headers=mine)
        assert r.status_code == 429 and "try again" in r.json()["detail"]["error"]
        # The key in the body is the same token.
        assert c.post("/crawl", json={**body, "api_key": MINE}).status_code == 429
        assert c.post("/v2/crawl", json=body, headers=theirs).status_code == 200
        go.append(1)
        assert c.post("/crawl", json=body, headers=theirs).status_code == 200


async def test_the_crawl_tool_takes_a_place(monkeypatch):
    from mcp.server.mcpserver.exceptions import ToolError
    running = []

    async def job(self, *args):
        running.append(dict(state.crawl_slots.held))
        return "completed", []
    monkeypatch.setattr(Crw, "crawl_job", job)
    monkeypatch.setattr(server, "CRAWL_WAIT_SECONDS", 0.05)
    mcp, state = server.build(cfg())
    await mcp.call_tool("crawl", {"url": "https://docs.example/"})
    assert running == [{server.ANYONE: 1}] and not state.crawl_slots.held
    assert state.crawl_slots.take(server.ANYONE) and state.crawl_slots.take(server.ANYONE)
    with pytest.raises(ToolError, match="try again"):
        await mcp.call_tool("crawl", {"url": "https://docs.example/"})


def finished(api, name, owner, when, chars=10):
    job = firecrawl.Crawl(id=name, client=owner, url="u", status="completed", finished=when,
                          data=[{"markdown": "x" * chars}])
    api.crawls[name] = job
    return job


def test_a_token_only_pushes_out_its_own_crawls(monkeypatch):
    _, state = server.build(cfg())
    api = firecrawl.Firecrawl(state)
    now = time.time()
    monkeypatch.setattr(firecrawl, "CRAWLS_KEPT", 4)
    finished(api, "t1", "theirs", now - 100)
    for n in range(3):
        finished(api, f"m{n}", "mine", now - 50 + n)
    api._make_room()
    assert set(api.crawls) == {"t1", "m1", "m2"}        # not the oldest of all, "t1"

    monkeypatch.setattr(firecrawl, "CRAWL_CHARS_PER_TOKEN", 100)
    finished(api, "m3", "mine", now, chars=85)
    api._trim("mine")
    assert set(api.crawls) == {"t1", "m2", "m3"}
    finished(api, "m4", "mine", now + 1, chars=500)
    api._trim("mine")
    assert set(api.crawls) == {"t1", "m4"}              # the newest stays, whatever its size
