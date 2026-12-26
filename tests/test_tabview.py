"""Browser tabs: refs that stay valid, what an action changed, waiting, finding and reading."""
import json
import re

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from bilatu import server, tabview
from test_bilatu import cfg, transport

MENU = "\n".join(f'  - link "Section {i}" [REF]:\n    - /url: /s{i}' for i in range(40))


def numbered(text):
    """A snapshot as camofox-browser gives it: refs counted from e1 in every one."""
    n = iter(range(1, 10_000))
    return re.sub(r"\[REF\]", lambda m: f"[e{next(n)}]", text)


def page(items, more=True, notice=False):
    return numbered("\n".join(
        ['- button "Close notice" [REF]'] * notice + ["- navigation:", MENU, "- main:", '  - heading "Results" [level=1]', "  - list:"]
        + [f'    - listitem:\n      - link "{i}" [REF]:\n        - /url: /item/{i}' for i in items]
        + ['  - button "Load more" [REF]'] * more))


class Browser:
    """camofox-browser's tab routes over a list of pages; each click shows the next one."""

    TAIL = 500

    def __init__(self, *pages, url="https://shop.example/list", limit=80_000):
        self.pages, self.urls, self.at, self.acts, self.limit = list(pages), {}, 0, [], limit
        self.url, self.fail, self.advance = url, None, "click"

    def handle(self, r):
        path = r.url.path
        if path == "/tabs":
            return httpx.Response(200, json={"tabId": "t1"})
        if path.endswith("/snapshot"):
            if self.advance == "look" and self.at < len(self.pages) - 1:
                self.at += 1
            text, offset = self.pages[self.at], int(r.url.params.get("offset", 0))
            url = self.urls.get(self.at, self.url)
            if len(text) <= self.limit:
                return httpx.Response(200, json={"snapshot": text, "url": url, "hasMore": False, "nextOffset": None,
                                                 "truncated": False, "offset": 0})
            # As camofox-browser's windowSnapshot: a chunk, a marker or a line break, the last characters.
            tail, end = text[-self.TAIL:], offset + self.limit - self.TAIL
            more = end < len(text) - self.TAIL
            marker = (f"\n[... truncated at char {end} of {len(text)}. Call snapshot with offset={end} to see more. "
                      "Pagination links below. ...]\n" if more else "\n")
            return httpx.Response(200, json={
                "snapshot": text[offset:end] + marker + tail, "url": url, "hasMore": more, "truncated": True,
                "nextOffset": end if more else None, "offset": offset, "totalChars": len(text),
                "refsCount": len(re.findall(r"\[e\d+\]", text))})
        if path.endswith("/evaluate"):
            return httpx.Response(200, json={"ok": True, "result": "Shop"})
        if path.endswith("/wait"):
            return httpx.Response(200, json={"ok": True})
        self.acts.append((path.rsplit("/", 1)[1], json.loads(r.content)))
        if self.fail:
            return self.fail
        if self.advance == "click":
            self.at = min(self.at + 1, len(self.pages) - 1)
        return httpx.Response(200, json={"ok": True})

    def tools(self, **kw):
        mcp, state = server.build(cfg(**kw))
        self.state = state
        state.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

        async def call(name, **args):
            text = (await mcp.call_tool(name, args)).content[0].text
            return json.loads(text) if text.startswith("{") else text
        return call


def ref_of(text, name):
    return re.search(rf'"{re.escape(name)}" \[(e\d+)\]', text)[1]


async def test_a_click_returns_what_changed_and_old_refs_go_on_working():
    # A notice at the top gives every element after it another number in the browser.
    b = Browser(page("AB"), page("ABCD", notice=True), page("ABCD", notice=True, more=False))
    call = b.tools()
    first = await call("browse_open", url=b.url)
    held = ref_of(first["snapshot"], "B")
    more = ref_of(first["snapshot"], "Load more")
    out = await call("browse_act", tab_id="t1", action="click", ref=more)
    assert out["changed"] is True and "snapshot" not in out
    assert '+ - button "Close notice"' in out["changes"] and '"C" [e' in out["changes"] and '"D" [e' in out["changes"]
    assert '"Section 3"' not in out["changes"] and '"A"' not in out["changes"]
    assert len(out["changes"]) < len(first["snapshot"]) / 5
    # The browser now calls B by another number: Bilatu sends that one.
    theirs = ref_of(b.pages[1], "B")
    assert theirs != held
    await call("browse_act", tab_id="t1", action="click", ref=held)
    assert b.acts[-1][1]["ref"] == theirs
    # A new element's ref is one no earlier element had.
    assert ref_of(out["changes"], "C") not in re.findall(r"\[(e\d+)\]", first["snapshot"])


async def test_a_click_that_does_nothing_says_so():
    b = Browser(page("AB"))
    call = b.tools()
    first = await call("browse_open", url=b.url)
    out = await call("browse_act", tab_id="t1", action="click", ref=ref_of(first["snapshot"], "A"))
    assert out["changed"] is False and out["changes"] == ""


async def test_another_page_comes_whole():
    b = Browser(page("AB"), page("AC"))
    b.urls[1] = "https://shop.example/item/A"
    call = b.tools()
    first = await call("browse_open", url=b.url)
    out = await call("browse_act", tab_id="t1", action="click", ref=ref_of(first["snapshot"], "A"))
    plain = lambda text: re.sub(r" \[e\d+\]", "", text)
    assert plain(out["snapshot"]) == plain(b.pages[1]) and "changes" not in out
    # No ref of the first page names anything on this one.
    held, now = (set(re.findall(r"\[(e\d+)\]", s["snapshot"])) for s in (first, out))
    assert held and now and not held & now
    with pytest.raises(ToolError, match="no element e1 "):
        await call("browse_act", tab_id="t1", action="click", ref="e1")
    await call("browse_act", tab_id="t1", action="click", ref=ref_of(out["snapshot"], "C"))
    assert b.acts[-1][1]["ref"] == ref_of(b.pages[1], "C")
    # Same path, another query string: the same page, filtered.
    b = Browser(page("AB"), page("ABC"))
    b.urls[1] = b.url + "?page=2"
    call = b.tools()
    first = await call("browse_open", url=b.url)
    assert "changes" in await call("browse_act", tab_id="t1", action="click", ref=ref_of(first["snapshot"], "A"))


async def test_a_gone_element_is_named_and_nothing_is_clicked():
    b = Browser(page("AB"), page("B"))
    call = b.tools()
    first = await call("browse_open", url=b.url)
    a = ref_of(first["snapshot"], "A")
    out = await call("browse_act", tab_id="t1", action="click", ref=a)
    assert '- ' in out["changes"] and '"A"' in out["changes"]
    with pytest.raises(ToolError, match=f"no element {a} on the page now"):
        await call("browse_act", tab_id="t1", action="click", ref=a)
    assert len(b.acts) == 1
    with pytest.raises(ToolError, match="call browse_snapshot first"):
        await call("browse_act", tab_id="t9", action="click", ref="e1")


async def test_changes_the_agent_did_not_see_are_told_later():
    b = Browser(page("AB"), page("ABC"), page("ABC"))
    b.advance = "look"
    b.at = -1
    call = b.tools()
    await call("browse_open", url=b.url)
    found = await call("browse_snapshot", tab_id="t1", find="load more")     # C came in meanwhile, unseen
    assert '"C"' not in found and "[1 matching lines]" in found
    out = await call("browse_act", tab_id="t1", action="scroll", direction="down")
    assert '"C"' in out["changes"]


async def test_wait_for_looks_until_the_text_is_there(monkeypatch):
    monkeypatch.setattr(server, "WAIT_FOR_INTERVAL", 0.01)
    monkeypatch.setattr(server, "WAIT_FOR_SECONDS", 0.2)
    b = Browser(page("A"), page("A"), page("A"), page(["A", "Quarterly results"]))
    b.advance = "look"
    call = b.tools()
    out = await call("browse_open", url=b.url, wait_for="quarterly  results")
    assert out["wait_for"] == "found" and "Quarterly results" in out["snapshot"]
    out = await call("browse_act", tab_id="t1", action="wait", wait_for="never there")
    assert out["wait_for"].startswith("not found") and out["changed"] is False and b.acts == []
    with pytest.raises(ToolError, match="wait needs wait_for"):
        await call("browse_act", tab_id="t1", action="wait")


async def test_browser_errors_say_what_to_do_and_not_where_the_browser_is():
    b = Browser(page("A"))
    call = b.tools()
    await call("browse_open", url=b.url)
    for status, said in ((404, "browse_open the page again"), (503, "busy"),
                         (400, r"could not press \(400: bad key at <host>\)")):
        b.fail = httpx.Response(status, json={"error": "bad key at camofox:9377"})
        with pytest.raises(ToolError, match=said) as err:
            await call("browse_act", tab_id="t1", action="press", key="Nope")
        assert "camofox" not in str(err.value)
    with pytest.raises(ToolError, match="unknown action"):
        await call("browse_act", tab_id="t1", action="hover")


async def test_every_part_of_a_long_snapshot_can_be_read():
    """Between Bilatu's limit and the browser's, the end of a snapshot was cut off with no way to it."""
    for limit in (80_000, 7_000):               # whole from the browser, and in its windows
        text = page([f"Item {i}" for i in range(200)])
        b = Browser(text, limit=limit)
        call = b.tools(max_chars=5000)
        out = await call("browse_open", url=b.url)
        got, offset = out["snapshot"], out["next_offset"]
        assert out["has_more"] and got.endswith("\n")
        while offset is not None:
            more = await call("browse_snapshot", tab_id="t1", offset=offset)
            got += more.split("written by the site]\n", 1)[1].split("\n[end of page content ")[0]
            m = re.search(r"\[more: browse_snapshot offset=(\d+)\]$", more)
            offset = int(m[1]) if m else None
        assert got == text


async def test_find_shows_the_element_with_what_holds_it():
    b = Browser(page("ABC"))
    call = b.tools()
    await call("browse_open", url=b.url)
    out = await call("browse_snapshot", tab_id="t1", find="load MORE")
    assert '- main:' in out and '- button "Load more" [e44]' in out and "Section" not in out
    out = await call("browse_snapshot", tab_id="t1", find="Section")
    assert "[40 matching lines; the first 20 are shown]" in out
    assert "[0 matching lines]" in await call("browse_snapshot", tab_id="t1", find="nowhere")


async def test_read_tab_markdown_windows():
    text = "- heading \"Guide\" [level=1]\n- paragraph: " + "words about the guide " * 30
    b = Browser(text)
    call = b.tools(max_chars=500)
    await call("browse_open", url=b.url)
    first = await call("browse_read", tab_id="t1")
    assert first["next_offset"] == 500
    second = await call("browse_read", tab_id="t1", offset=first["next_offset"])
    assert second["offset"] == 500 and "next_offset" not in second
    full = first["markdown"][:500] + second["markdown"]
    assert full.count("words about the guide") == 30 and len(full) == second["chars_total"]
    part = await call("browse_read", tab_id="t1", section="s1", offset=10, max_chars=20)
    assert part["markdown"] == full[10:30] and part["next_offset"] == 30


async def test_read_a_tab_as_markdown():
    text = numbered(MENU + "\n- main:\n" + "\n".join(
        f'  - heading "Part {i}" [level=2]\n  - paragraph: {"Filler about something else. " * 12}' for i in range(20))
        + '\n  - heading "Limits" [level=2]\n  - paragraph: The rate limit is 60 requests a minute.')
    b = Browser(text)
    call = b.tools()
    await call("browse_open", url=b.url)
    out = await call("browse_read", tab_id="t1", query="rate limit", max_chars=600)
    assert "60 requests a minute" in out["markdown"] and len(out["markdown"]) <= 600 and out["url"] == b.url
    assert out["excerpt"]["mode"] == "query"
    out = await call("browse_read", tab_id="t1", must_contain=["60 requests"])
    assert out["must_contain"][0]["status"] == "found" and "markdown" not in out


def test_page_text_that_looks_like_a_ref_is_left_alone():
    text = '- text: press [e7] now\n- button "Go" [e1]'
    tab = tabview.observe(None, text, "https://a.example/")
    assert tab.text == text and tab.refs == {"e1": "e1"}


def test_a_large_repetitive_page_is_compared_quickly():
    import time
    table = lambda names: numbered("\n".join(
        f'- listitem:\n  - text: {n}\n  - button "Delete" [REF]\n  - link "Edit" [REF]' for n in names))
    names = [f"row {i}" for i in range(1500)]
    old = tabview.observe(None, table(names), "https://a.example/")
    old.shown = old.lines
    began = time.monotonic()
    fewer = names[:700] + names[701:]
    new = tabview.observe(old, "- alert: Saved\n" + table(fewer), "https://a.example/")
    told = tabview.changes(new)
    assert time.monotonic() - began < 5
    # Every row that is left keeps its two refs, and the answer is the one row that went.
    assert set(new.refs) == set(old.refs) - {"e1401", "e1402"}
    assert "row 700" in told and "Saved" in told and len(told) < 1000
    # Sorted the other way round, each row's buttons are still its own.
    turned = tabview.observe(old, table(names[::-1]), "https://a.example/")
    assert turned.refs["e1"] == "e2999" and turned.refs["e3000"] == "e2"


def test_a_long_page_changed_all_over_comes_whole_and_quickly():
    import time
    text = lambda mark, step: "\n".join(f"- text: {mark if i % step == 0 else 'a'} {i}" for i in range(12_000))
    for step, whole in ((2, True), (40, False)):
        old = tabview.observe(None, text("a", step), "https://a.example/")
        old.shown = old.lines
        new = tabview.observe(old, text("b", step), "https://a.example/")
        began = time.monotonic()
        assert (tabview.changes(new) is None) is whole
        assert time.monotonic() - began < 4


def rows(names, record="listitem", flat=False):
    if flat:
        return numbered("\n".join(f'- text: {n}\n- button "Delete" [REF]' for n in names))
    return numbered("- list:\n" + "\n".join(
        f'  - {record}:\n    - button "Delete" [REF]\n    - text: {n}' for n in names))


def deletes(tab):
    return re.findall(r'button "Delete" \[(e\d+)\]', tab.text)


@pytest.mark.parametrize("kw", [{}, {"record": "row"}, {"flat": True}])
def test_a_deleted_rows_button_never_becomes_the_next_rows(kw):
    old = tabview.observe(None, rows(["Alice", "Bob", "Carol"], **kw), "https://a.example/")
    alice, bob, carol = deletes(old)
    new = tabview.observe(old, rows(["Bob", "Carol"], **kw), "https://a.example/")
    # A ref that is kept names the same row; in a list or table with rows of their own, both are.
    assert alice not in new.refs and new.refs.get(bob, "e1") == "e1" and new.refs.get(carol, "e2") == "e2"
    assert kw.get("flat") or {bob, carol} <= set(new.refs)
    # Another record in the same place, and two records nobody can tell apart.
    assert alice not in tabview.observe(old, rows(["Dave", "Bob", "Carol"], **kw), "https://a.example/").refs
    twins = tabview.observe(None, rows(["Eve", "Eve"]), "https://a.example/")
    assert not set(deletes(twins)) & set(tabview.observe(twins, rows(["Eve"]), "https://a.example/").refs)


def test_a_dialogs_buttons_belong_to_what_it_says():
    ask = lambda who, typed="": numbered(
        f'- dialog "Delete":\n  - paragraph: Delete {who}?\n  - textbox "Reason" [REF]{typed}\n  - button "OK" [REF]\n' + "- text: line\n" * 30)
    old = tabview.observe(None, ask("Alice"), "https://a.example/")
    assert not set(old.refs) & set(tabview.observe(old, ask("Bob"), "https://a.example/").refs)
    # Typing into its field changes a value, not what the buttons do, nor which field it is.
    old.shown = old.lines
    typed = tabview.observe(old, ask("Alice", ": spam"), "https://a.example/")
    assert typed.refs == old.refs and "+ " in tabview.changes(typed) and "OK" not in tabview.changes(typed)


def test_an_element_that_went_and_came_back_is_a_change():
    save = '- button "Save" [e1]\n' + "- text: line\n" * 20
    old = tabview.observe(None, save, "https://a.example/")
    old.shown = old.lines
    gone = tabview.observe(old, "- text: loading", "https://a.example/")
    back = tabview.observe(gone, save, "https://a.example/")
    assert "e1" not in back.refs and '+ - button "Save" [e2]' in tabview.changes(back)


def test_names_with_quotes_have_refs():
    # camofox-browser writes the ref after the first quote inside an escaped name.
    text = '- button "Say \\" [e1]Hi\\""\n- button "Ask \\" [e2]why\\""\n- button "Next" [e3]'
    old = tabview.observe(None, text, "https://a.example/")
    assert old.lines[0] == '- button "Say \\"Hi\\"" [e1]' and set(old.refs) == {"e1", "e2", "e3"}
    moved = text.replace("e3", "e4").replace("e2", "e3").replace("e1", "e2")
    new = tabview.observe(old, '- button "Up" [e1]\n' + moved, "https://a.example/")
    assert {k: new.refs[k] for k in ("e1", "e2", "e3")} == {"e1": "e2", "e2": "e3", "e3": "e4"}


def test_the_kept_size_counts_what_was_shown():
    big = tabview.observe(None, "- text: line of text\n" * 5000, "https://a.example/")
    big.shown = big.lines
    small = tabview.observe(big, "- text: x", "https://a.example/")
    assert small.size() > 100_000


async def test_calls_in_one_tab_wait_for_each_other():
    import asyncio
    b = Browser(page("AB"), page("AB", notice=True))
    call = b.tools()
    first = await call("browse_open", url=b.url)
    held, answer, slow = ref_of(first["snapshot"], "B"), b.handle, asyncio.Event()

    async def handle(r):
        if r.url.path.endswith("/snapshot") and not slow.is_set():
            slow.set()
            b.at = 1                        # the browser renumbers its refs now, and answers later
            out = answer(r)
            await asyncio.sleep(0.05)
            return out
        return answer(r)
    b.state.client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    look = asyncio.create_task(call("browse_snapshot", tab_id="t1"))
    await slow.wait()
    await call("browse_act", tab_id="t1", action="click", ref=held)
    await look
    assert b.acts[-1][1]["ref"] == ref_of(b.pages[1], "B") != ref_of(b.pages[0], "B")


async def test_a_long_page_is_one_page(monkeypatch):
    """camofox-browser sends it in windows, each from a new snapshot and each ending in the same tail."""
    monkeypatch.setattr(server, "WAIT_FOR_SECONDS", 0.0)
    text = page([f"Item {i} costs {i} dollars" for i in range(200)])
    b = Browser(text, text, limit=6_000)
    call = b.tools(max_chars=5000)
    first = await call("browse_open", url=b.url, wait_for="Item 150 costs")
    assert first["wait_for"] == "found" and "partial" not in first
    held = ref_of(first["snapshot"], "Section 1")
    await call("browse_snapshot", tab_id="t1", offset=first["next_offset"])
    late = await call("browse_snapshot", tab_id="t1", find="Item 150 costs")
    for ref, name in ((held, "Section 1"), (ref_of(late, "Item 150 costs 150 dollars"), "Item 150 costs 150 dollars")):
        await call("browse_act", tab_id="t1", action="click", ref=ref)
        assert b.acts[-1][1]["ref"] == ref_of(text, name)
    read = await call("browse_read", tab_id="t1", must_contain=[f"Item {i} costs {i} dollars" for i in (13, 77, 199)])
    assert [r["count"] for r in read["must_contain"]] == [1, 1, 1] and "partial" not in read


async def test_a_page_that_goes_on_or_moves_on_is_partial():
    text = page([f"Item {i}" for i in range(900)])
    b = Browser(text, limit=3_000)
    call = b.tools()
    out = await call("browse_open", url=b.url)
    assert out["partial"] is True and "truncated at char" not in out["snapshot"]
    assert "the page is longer" in await call("browse_snapshot", tab_id="t1", find="Item 3")
    # Another page came between two windows, and again: nothing of one is given as the other's.
    b = Browser(*[page([f"{name} {i}" for i in range(100)]) for name in ("Old", "Mid", "New", "Yet", "End")], limit=3_000)
    b.urls = {i: f"https://shop.example/{i}" for i in range(5)}
    b.advance, b.at = "look", -1
    call = b.tools()
    out = await call("browse_open", url=b.url)
    names = {name for name in ("Old", "Mid", "New", "Yet", "End") if f'"{name} ' in out["snapshot"]}
    assert names == {"End"} and out["partial"] is True and "truncated at char" not in out["snapshot"]


async def test_find_keeps_to_max_chars():
    b = Browser(page([f"Section {'x' * 90} {i}" for i in range(20)]))
    call = b.tools()
    await call("browse_open", url=b.url)
    out = await call("browse_snapshot", tab_id="t1", find="xxx", max_chars=500)
    assert len(out) < 800 and "more characters]" in out and "[40 matching lines; the first 20 are shown]" in out


async def test_a_tab_nobody_was_told_of_is_closed():
    import asyncio
    b = Browser(page("A"))
    call, closed, answer = b.tools(), [], b.handle

    def handle(r):
        if r.method == "DELETE" or r.url.path.endswith("/close"):
            closed.append(r.url.path)
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(503, json={"error": "busy"}) if r.url.path.endswith("/snapshot") and b.fail else answer(r)
    b.state.client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    b.fail = True
    with pytest.raises(ToolError, match="busy"):
        await call("browse_open", url=b.url)
    assert len(closed) == 1
    b.state.client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(500, json={"error": "no slot at camofox:9377"})))
    with pytest.raises(ToolError, match=r"could not open the page \(500: no slot at <host>\)$"):
        await call("browse_open", url=b.url)
    b.state.client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    b.fail = None
    task = asyncio.create_task(call("browse_open", url=b.url, wait_for="never there"))
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(closed) == 2 and len(b.state.tabs) == 0


U = "https://a.example/"


def survivors(before, after, url=U):
    """{ref: the browser's ref now} for the refs of `before` that still name something in `after`."""
    old = tabview.observe(None, numbered(before), U)
    new = tabview.observe(old, numbered(after), url)
    return {ref: new.refs[ref] for ref in old.refs if ref in new.refs}


def test_when_in_doubt_an_element_gets_a_new_ref():
    person = lambda name, *lines: "\n".join([f'- heading "{name}" [level=2]', *lines, '- button "Edit" [REF]',
                                             '- button "Delete" [REF]'])
    # The only item is another one now, also when its last lines are alike, and on another query string.
    assert survivors(person("Alice"), person("Bob")) == {}
    assert survivors(person("Alice", "- text: member"), person("Bob", "- text: member"), U + "?id=2") == {}
    # The last of a flat list goes: the one before it is last now.
    people = [person("Alice"), person("Bob"), person("Carol")]
    assert not {"e5", "e6"} & set(survivors("\n".join(people), "\n".join(people[:2])))
    # Links tell the items apart.
    linked = lambda *names: "\n".join(f'- link "{n}" [REF]\n- button "Delete" [REF]' for n in names)
    assert survivors(linked("Alice"), linked("Bob")) == {}
    # The same nested buttons, in rows that changed places: each goes with its row.
    nested = lambda *names: "- list:\n" + "\n".join(
        f'  - listitem:\n    - text: {n}\n    - list:\n      - listitem:\n        - button "Delete" [REF]' for n in names)
    assert survivors(nested("Alice", "Bob"), nested("Bob", "Alice")) == {"e1": "e2", "e2": "e1"}
    # Rows that differ in what their fields hold only.
    fields = lambda *mails: "- list:\n" + "\n".join(
        f'  - listitem:\n    - textbox "Email" [REF]: {m}\n    - button "Remove" [REF]' for m in mails)
    assert survivors(fields("a@x", "b@x"), fields("b@x", "a@x")) == {"e1": "e3", "e2": "e4", "e3": "e1", "e4": "e2"}
    assert not {"e1", "e2"} & set(survivors(fields("a@x", "b@x"), fields("c@x", "b@x")))


def test_quoted_names_are_told_apart_and_cannot_hold_a_ref():
    name = lambda who: f'- button "Delete \\" [e1]{who}\\""'
    old = tabview.observe(None, name("Alice"), U)
    assert not set(old.refs) & set(tabview.observe(old, name("Bob"), U).refs)
    # Text of the page's own that looks like the browser's ref, in a heading and in a button without one.
    for line in ('- heading "Notice \\" [e1] here" [level=1]', '- button "Pick a date \\" [e1] now"'):
        tab = tabview.observe(None, line + '\n- button "Delete account" [e1]', U)
        assert tab.refs == {"e1": "e1"} and tab.lines == [line, '- button "Delete account" [e1]']


def test_a_part_of_a_page_is_not_compared_with_the_whole():
    old = tabview.observe(None, "- text: line\n" * 500, U)
    old.shown = old.lines
    assert tabview.changes(tabview.observe(old, "- text: line\n" * 100, U, whole=False)) is None


async def test_no_ref_is_used_after_a_snapshot_that_failed():
    b = Browser(page("AB"), page("AB", notice=True))
    call, answer = b.tools(), b.handle
    first = await call("browse_open", url=b.url)
    held = ref_of(first["snapshot"], "B")
    with pytest.raises(ToolError, match="no element e999"):
        await call("browse_act", tab_id="t1", action="click", ref="e999")
    with pytest.raises(ToolError, match="unknown action"):
        await call("browse_act", tab_id="t1", action="hover", ref=held)
    b.at = 1            # the browser took a snapshot, so its refs moved on, and then did not answer
    b.state.client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(503) if r.url.path.endswith("/snapshot") else answer(r)))
    with pytest.raises(ToolError, match="busy"):
        await call("browse_snapshot", tab_id="t1")
    b.state.client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    with pytest.raises(ToolError, match="no element"):
        await call("browse_act", tab_id="t1", action="click", ref=held)
    assert b.acts == []
    await call("browse_snapshot", tab_id="t1")
    await call("browse_act", tab_id="t1", action="click", ref=held)     # good again, by its new number
    assert b.acts[-1][1]["ref"] == ref_of(b.pages[1], "B")


async def test_a_forgotten_tab_gives_out_no_ref_twice():
    b = Browser(page("AB"), page("AB", notice=True))
    call = b.tools()
    first = await call("browse_open", url=b.url)
    b.state.tabs.pop(("bilatu", "t1"))
    assert len(b.state.tabs) == 0
    again = await call("browse_snapshot", tab_id="t1")
    refs = lambda text: set(re.findall(r"\[(e\d+)\]", text))
    assert refs(again) and not refs(again) & refs(first["snapshot"])


async def test_a_long_page_that_changed_in_between_is_not_clicked():
    """Two buttons change places between two windows: the length, the count and the end stay the same."""
    names = ["Alice", "Bobby", *(f"Item {i}" for i in range(200))]
    before, after = page(names), page(["Bobby", "Alice", *names[2:]])
    assert len(before) == len(after)
    b = Browser(before, limit=6_000)
    call, answer = b.tools(max_chars=20_000), b.handle

    def handle(r):
        if r.url.path.endswith("/snapshot") and int(r.url.params["offset"]) > 0:
            b.pages = [after]
        return answer(r)
    b.state.client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    first = await call("browse_open", url=b.url)
    with pytest.raises(ToolError, match="no element"):
        await call("browse_act", tab_id="t1", action="click", ref=ref_of(first["snapshot"], "Alice"))
    assert b.acts == []


async def test_a_clock_at_the_end_of_a_long_page_does_not_double_it():
    text = page([f"Item {i}" for i in range(200)]) + "\n- text: 12:0"
    b = Browser(*[text + str(i) for i in range(9)], limit=6_000)
    b.advance, b.at = "look", -1
    call = b.tools()
    out = await call("browse_open", url=b.url)
    assert out["partial"] is True and out["snapshot"].count('"Item 3"') == 1 and len(out["snapshot"]) < 6_000


def test_a_button_beside_a_card_belongs_to_the_card():
    card = lambda who: f'- main:\n  - article:\n    - heading "{who}" [level=2]\n  - button "Delete" [REF]'
    assert survivors(card("Alice"), card("Bob"), U + "?id=2") == {}


def test_refs_and_changes_stay_right_and_quick_on_odd_pages():
    import time
    began = time.monotonic()
    long_line = "- text: " + "a" * 200_000 + "\n" + "\n".join(f'- button "x" [e{i}]' for i in range(1, 8_000))
    old = tabview.observe(None, long_line, U)
    tabview.observe(old, "- text: new\n" + long_line, U)
    lines = [f"  - text: {i}" for i in range(30_000)]
    swapped = [lines[i ^ 1] for i in range(30_000)]
    few = ["  - text: " + "ab"[(i * i) % 7 % 2] for i in range(30_000)]
    for a, b in ((lines, swapped), (few, few[::-1]), (lines, lines[::-1])):
        old = tabview.observe(None, "\n".join(["- list:", *a]), U)
        old.shown = old.lines
        tabview.changes(tabview.observe(old, "\n".join(["- list:", *b]), U))
    assert time.monotonic() - began < 8


def test_random_edits_never_move_a_ref_to_another_element():
    import random
    rnd = random.Random(8355)

    def render(items, kind):
        out, ids = [], []

        def ref(owner):
            ids.append(owner)
            return "[REF]"
        out.append(f'- link "Home" {ref("home")}:\n  - /url: /')
        for uid in items:
            buttons = [f'- button "{b}" {ref((uid, b))}' for b in ("Edit", "Delete")]
            if kind == "list":
                out += ["- listitem:", f"  - text: Name {uid}", *("  " + b for b in buttons)]
            elif kind == "beside":
                out += ["- article:", f"  - text: Name {uid}", *buttons]
            else:
                out += [f'- heading "Name {uid}" [level=2]', *buttons]
        return numbered("\n".join(out)), ids
    kept = 0
    for _ in range(400):
        kind, new_id = rnd.choice(["list", "beside", "flat"]), iter(range(100, 10_000))
        items = [next(new_id) for _ in range(rnd.randint(1, 8))]
        text, ids = render(items, kind)
        tab, owner = tabview.observe(None, text, U), {}
        for _ in range(6):
            for name, raw in tab.refs.items():
                assert owner.setdefault(name, ids[int(raw[1:]) - 1]) == ids[int(raw[1:]) - 1]
            at = rnd.randrange(len(items) or 1)
            edit = rnd.choice(["remove", "add", "shuffle", "replace"])
            if edit in ("remove", "replace"):
                items[at:at + 1] = [next(new_id)] if edit == "replace" else []
            elif edit == "add":
                items.insert(at, next(new_id))
            else:
                rnd.shuffle(items)
            text, ids = render(items, kind)
            before, tab = set(tab.refs), tabview.observe(tab, text, U)
            kept += len(before & set(tab.refs))
    assert kept > 5_000


async def test_a_row_across_two_windows_is_checked_whole():
    """The name stands at the end of one window and its button at the start of the next."""
    rows_of = lambda who: numbered("- list:\n" + "\n".join(
        f'  - listitem:\n    - text: {n}\n    - button "Delete" [REF]' for n in [*(f"Name {i:03}" for i in range(60)), who,
                                                                              *(f"Name {i:03}" for i in range(61, 200))]))
    before, after = rows_of("Alice"), rows_of("Bobby")
    cut_at = before.index("Alice") + len("Alice\n")
    b = Browser(before, limit=cut_at + Browser.TAIL)
    call, answer = b.tools(max_chars=20_000), b.handle

    def handle(r):
        if r.url.path.endswith("/snapshot") and int(r.url.params["offset"]) > 0:
            b.pages = [after]
        return answer(r)
    b.state.client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    first = await call("browse_open", url=b.url)
    delete = re.search(r'Alice\n\s*- button "Delete" \[(e\d+)\]', first["snapshot"])[1]
    with pytest.raises(ToolError, match="no element"):
        await call("browse_act", tab_id="t1", action="click", ref=delete)
    assert b.acts == []


async def test_automatic_snapshots_join_split_lines_and_count_reddit_comments_once():
    from bilatu import reddit
    from bilatu.backends import Camofox

    text = ('- heading "Post Title: Example" [level=1]\n- button "4 Go to comments"\n'
            + "".join(f'- article "Comment from {name} 1 year ago":\n  - paragraph: {name} says hello.\n'
                      for name in ("Alice", "Bob", "Carol")))
    browser = Browser(text, limit=170)
    browser.TAIL = len(text) - text.index('- article "Comment from Carol')
    async with httpx.AsyncClient(transport=httpx.MockTransport(browser.handle)) as client:
        cam = Camofox("http://camofox", client)
        snap, url, complete = await cam.snapshot_all("t1")
        prefix, _, short = await cam.snapshot_all("t1", pages=1)
    thread = reddit.parse(snap)
    assert thread.count() == 3 and thread.partial()
    assert complete and url == browser.url and snap == text
    assert not short and prefix == text[:browser.limit - browser.TAIL]


@pytest.mark.parametrize("change, expected_offsets", [
    ("refs", [0, 1000, 2000, 3000]),
    ("size", [0, 1000, 0, 1000, 2000, 3000]),
    ("tail", [0, 1000, 0, 1000, 2000, 3000]),
    ("longer_first", [0, 1000, 2000, 0, 1000]),
    ("longer_second", [0, 1000, 0, 1000, 2000]),
])
async def test_automatic_snapshot_changes(change, expected_offsets):
    from bilatu.backends import Camofox

    text = "".join(f"- paragraph: Line {i}\n" for i in range(190))
    browser = Browser(text, limit=1500)
    offsets = []

    def handle(request):
        offsets.append(int(request.url.params["offset"]))
        data = browser.handle(request).json()
        if change == "refs":
            data["refsCount"] = len(offsets)
        elif change == "tail" and len(offsets) == 2:
            data["snapshot"] = data["snapshot"][:-1] + "!"
        elif len(offsets) in {"size": (2,), "longer_first": (3, 5), "longer_second": (2, 5)}.get(change, ()):
            data["totalChars"] += 1
        return httpx.Response(200, json=data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        snap, url, complete = await Camofox("http://camofox", client).snapshot_all("t1")
    assert offsets == expected_offsets and url == browser.url
    if change.startswith("longer"):
        assert not complete and snap == text[:2000]
    else:
        assert complete and snap == text
