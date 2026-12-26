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


SNAP = {"snapshot": "- heading \"Docs\" [level=1]\n" + "- text: a line\n" * 40, "url": "https://docs.example/start",
        "title": "Docs", "hasMore": False, "nextOffset": None}


def test_open_returns_url_title_and_next_offset():
    mcp = build({("camofox", "/tabs"): lambda r: httpx.Response(200, json={"tabId": "t1"}),
                 ("camofox", "/tabs/t1/wait"): lambda r: httpx.Response(200, json={}),
                 ("camofox", "/tabs/t1/snapshot"): lambda r: httpx.Response(200, json=SNAP)})
    out = call(mcp, "browse_open", {"url": "https://docs.example/", "max_chars": 500})
    assert out["tab_id"] == "t1" and out["url"] == "https://docs.example/start" and out["title"] == "Docs"
    assert out["has_more"] is True and out["next_offset"] == len(out["snapshot"]) <= 500


def test_snapshot_says_where_the_next_window_starts():
    mcp = build({("camofox", "/tabs/t1/snapshot"): lambda r: httpx.Response(200, json=SNAP)})
    first = call(mcp, "browse_snapshot", {"tab_id": "t1", "max_chars": 500})
    offset = int(first.rsplit("[more: browse_snapshot offset=", 1)[1].rstrip("]"))
    assert 400 < offset <= 500
    assert "[more:" not in call(mcp, "browse_snapshot", {"tab_id": "t1", "offset": offset})


class FakeCamofox:
    """camofox-browser 2.5.0 as it really answers: a snapshot with no title (only document.title
    through /evaluate has one), DELETE /tabs/<id> 200 {"ok": true} whether or not the tab exists,
    and 404 from /tabs/<id>/stats for a tab the user id does not have."""

    def __init__(self, tabs=("t1",), title="Docs"):
        self.tabs, self.title, self.deleted = set(tabs), title, []

    def routes(self, tab="t1", delete_status=200):
        def snapshot(r):
            return httpx.Response(200, json={"url": "https://docs.example/start", "snapshot": "- heading \"Docs\"",
                                             "refsCount": 0, "offset": 0, "truncated": False, "totalChars": 20,
                                             "hasMore": False, "nextOffset": None})

        def evaluate(r):
            assert json.loads(r.content)["expression"] == "document.title"
            return httpx.Response(200, json={"ok": True, "result": self.title, "resultType": "string",
                                             "truncated": False})

        def stats(r):
            if tab not in self.tabs or r.url.params.get("userId") != "bilatu":
                return httpx.Response(404, json={"error": "Tab not found"})
            return httpx.Response(200, json={"tabId": tab, "url": "https://docs.example/start"})

        def delete(r):
            self.deleted.append(tab)
            self.tabs.discard(tab)
            return httpx.Response(delete_status, json={"ok": True} if delete_status == 200 else {"error": "x"})
        return {("camofox", "/tabs"): lambda r: httpx.Response(200, json={"tabId": tab, "url": "https://docs.example/"}),
                ("camofox", f"/tabs/{tab}/wait"): lambda r: httpx.Response(200, json={"ok": True}),
                ("camofox", f"/tabs/{tab}/snapshot"): snapshot,
                ("camofox", f"/tabs/{tab}/evaluate"): evaluate,
                ("camofox", f"/tabs/{tab}/stats"): stats,
                ("camofox", f"/tabs/{tab}"): delete}


def test_open_gets_the_title_camofox_leaves_out_of_its_snapshot():
    mcp = build(FakeCamofox().routes())
    out = call(mcp, "browse_open", {"url": "https://docs.example/"})
    assert out["url"] == "https://docs.example/start" and out["title"] == "Docs"
    assert out["has_more"] is False and "next_offset" not in out


def test_open_without_a_title_leaves_it_out():
    routes = FakeCamofox(title="").routes()
    routes[("camofox", "/tabs/t1/evaluate")] = lambda r: httpx.Response(500, json={"error": "x"})
    out = call(build(routes), "browse_open", {"url": "https://docs.example/"})
    assert out["tab_id"] == "t1" and "title" not in out


def test_close_of_a_tab_camofox_does_not_have_is_an_error():
    """camofox answers 200 to that DELETE: Bilatu must not say "closed"."""
    fake = FakeCamofox(tabs=())
    mcp = build(fake.routes(tab="bogus-tab-123"))
    with pytest.raises(Exception) as err:
        call(mcp, "browse_close", {"tab_id": "bogus-tab-123"})
    assert "no tab bogus-tab-123" in str(err.value)
    assert fake.deleted == []


def test_closing_twice_says_already_closed():
    fake = FakeCamofox()
    mcp = build(fake.routes())
    assert call(mcp, "browse_close", {"tab_id": "t1"}) == "closed"
    with pytest.raises(Exception) as err:
        call(mcp, "browse_close", {"tab_id": "t1"})
    assert "already closed" in str(err.value) and fake.deleted == ["t1"]


def test_close_reports_a_failed_close():
    mcp = build(FakeCamofox().routes(delete_status=500))
    with pytest.raises(Exception) as err:
        call(mcp, "browse_close", {"tab_id": "t1"})
    assert "answered 500" in str(err.value)
