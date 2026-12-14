"""The browse_* tools report what the browser said: a failed close, the page's URL and title, and
whether the snapshot goes on."""
import asyncio
import json

import httpx
import pytest

from bilatu import server

from test_bilatu import cfg, transport


def build(routes):
    mcp, state = server.build(cfg())
    state.client = httpx.AsyncClient(transport=transport(routes, []))
    return mcp


def call(mcp, name, args):
    result = asyncio.run(mcp.call_tool(name, args))
    text = result.content[0].text
    try:
        return json.loads(text)
    except ValueError:
        return text


SNAP = {"snapshot": "- heading \"Docs\" [level=1]", "url": "https://docs.example/start", "title": "Docs",
        "hasMore": True, "nextOffset": 4000}


def test_open_returns_url_title_and_next_offset():
    mcp = build({("camofox", "/tabs"): lambda r: httpx.Response(200, json={"tabId": "t1"}),
                 ("camofox", "/tabs/t1/wait"): lambda r: httpx.Response(200, json={}),
                 ("camofox", "/tabs/t1/snapshot"): lambda r: httpx.Response(200, json=SNAP)})
    out = call(mcp, "browse_open", {"url": "https://docs.example/"})
    assert out["tab_id"] == "t1" and out["url"] == "https://docs.example/start" and out["title"] == "Docs"
    assert out["has_more"] is True and out["next_offset"] == 4000


def test_snapshot_says_where_the_next_window_starts():
    mcp = build({("camofox", "/tabs/t1/snapshot"): lambda r: httpx.Response(200, json=SNAP)})
    assert call(mcp, "browse_snapshot", {"tab_id": "t1"}).endswith("[more: browse_snapshot offset=4000]")
    last = dict(SNAP, hasMore=False, nextOffset=None)
    mcp = build({("camofox", "/tabs/t1/snapshot"): lambda r: httpx.Response(200, json=last)})
    assert "[more:" not in call(mcp, "browse_snapshot", {"tab_id": "t1", "offset": 4000})


@pytest.mark.parametrize("status, words", [(500, "answered 500"), (404, "already closed")])
def test_close_reports_a_failed_close(status, words):
    mcp = build({("camofox", "/tabs/t1"): lambda r: httpx.Response(status, json={"error": "x"})})
    with pytest.raises(Exception) as err:
        call(mcp, "browse_close", {"tab_id": "t1"})
    assert words in str(err.value)


def test_close_says_closed_when_it_closed():
    mcp = build({("camofox", "/tabs/t1"): lambda r: httpx.Response(200, json={"ok": True})})
    assert call(mcp, "browse_close", {"tab_id": "t1"}) == "closed"
