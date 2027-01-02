"""Site routes: YouTube transcripts, Reddit comment trees, Stack
Exchange questions, and the views toc / section / must_contain."""
import json
from pathlib import Path

import httpx
import pytest

from bilatu import boilerplate, reddit, stackexchange, views, youtube
from bilatu.fetcher import Fetcher

from test_bilatu import cfg, transport

FIXTURES = Path(__file__).parent / "fixtures" / "sites"

PLAYER = {
    "playabilityStatus": {"status": "OK"},
    "videoDetails": {"videoId": "dQw4w9WgXcQ", "title": "Never Gonna Give You Up", "author": "Rick Astley",
                     "lengthSeconds": "213", "viewCount": "1700000000",
                     "shortDescription": "The official video.\nNever: The Autobiography OUT NOW!"},
    "microformat": {"playerMicroformatRenderer": {"publishDate": "2009-10-24T23:57:33-07:00"}},
    "captions": {"playerCaptionsTracklistRenderer": {"captionTracks": [
        {"baseUrl": "https://www.youtube.com/api/timedtext?v=dQw4w9WgXcQ&lang=de&fmt=srv3",
         "name": {"simpleText": "German"}, "languageCode": "de"},
        {"baseUrl": "https://www.youtube.com/api/timedtext?v=dQw4w9WgXcQ&lang=en&kind=asr",
         "name": {"runs": [{"text": "English (auto-generated)"}]}, "languageCode": "en", "kind": "asr"},
        {"baseUrl": "https://www.youtube.com/api/timedtext?v=dQw4w9WgXcQ&lang=en",
         "name": {"simpleText": "English"}, "languageCode": "en"}]}},
}
WATCH = ("<html><head><title>x</title></head><body><script>var ytInitialPlayerResponse = "
         + json.dumps(PLAYER) + ";var meta = {};</script>" + "<p>filler</p>" * 50 + "</body></html>")
JSON3 = json.dumps({"events": [
    {"tStartMs": 0, "segs": [{"utf8": "We're no strangers"}, {"utf8": " to love"}]},
    {"tStartMs": 4000},
    {"tStartMs": 18000, "segs": [{"utf8": "You know the rules"}]},
    {"tStartMs": 40000, "segs": [{"utf8": "and so do I"}]}]})


# --- YouTube ----------------------------------------------------------------------------------

def test_youtube_ids():
    for url in ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=10", "https://youtu.be/dQw4w9WgXcQ",
                "https://m.youtube.com/shorts/dQw4w9WgXcQ/", "https://youtube.com/live/dQw4w9WgXcQ",
                "https://www.youtube.com/embed/dQw4w9WgXcQ"):
        assert youtube.video_id(url) == "dQw4w9WgXcQ", url
    for url in ("https://www.youtube.com/watch?v=short", "https://evil.example/watch?v=dQw4w9WgXcQ",
                "https://www.youtube.com/@channel", "ftp://youtu.be/dQw4w9WgXcQ"):
        assert youtube.video_id(url) == "", url


def test_youtube_player_tracks_and_pick():
    player = youtube.player_response(WATCH)
    assert player["videoDetails"]["author"] == "Rick Astley"
    found = youtube.tracks(player)
    assert [t["lang"] for t in found] == ["de", "en", "en"]
    assert youtube.pick(found)["name"] == "English"                       # written English first
    assert youtube.pick(found[:2])["asr"]                                  # then English auto-captions
    assert youtube.pick(found[:1])["lang"] == "de"
    assert youtube.pick([]) is None
    assert youtube.player_response("<html>no player</html>") == {}
    assert youtube.player_response("ytInitialPlayerResponse = {broken") == {}


def test_youtube_track_url_only_timedtext():
    assert youtube.track_url("https://www.youtube.com/api/timedtext?v=x&fmt=srv3&lang=en") == \
        "https://www.youtube.com/api/timedtext?v=x&lang=en&fmt=json3"
    assert youtube.track_url("/api/timedtext?v=x") == "https://www.youtube.com/api/timedtext?v=x&fmt=json3"
    assert youtube.track_url("https://evil.example/api/timedtext?v=x") == ""
    assert youtube.track_url("https://www.youtube.com/redirect?q=x") == ""


def test_youtube_segments_all_formats():
    assert youtube.segments(JSON3)[:2] == [(0.0, "We're no strangers to love"), (18.0, "You know the rules")]
    srv1 = '<transcript><text start="1.5" dur="2">It&#39;s &amp;  fine</text><text start="3">ok</text></transcript>'
    assert youtube.segments(srv1) == [(1.5, "It's & fine"), (3.0, "ok")]
    srv3 = '<timedtext><body><p t="61000" d="2000"><s>one</s><s> two</s></p></body></timedtext>'
    assert youtube.segments(srv3) == [(61.0, "one two")]
    assert youtube.segments("") == [] and youtube.segments("{bad") == []


def test_youtube_markdown():
    md = youtube.markdown(PLAYER, youtube.pick(youtube.tracks(PLAYER)), youtube.segments(JSON3), "")
    assert md.startswith("# Never Gonna Give You Up\n\nRick Astley · 3:33 · published 2009-10-24 · 1,700,000,000 views")
    assert "## Description\n\nThe official video.\nNever: The Autobiography OUT NOW!" in md
    assert "## Transcript (English, captions)\n\n[0:00] We're no strangers to love You know the rules\n\n[0:40] and so do I" in md
    none = youtube.markdown(PLAYER, None, [], "the video has no captions")
    assert "[No transcript: the video has no captions]" in none


def test_youtube_browser_js_is_filled_safely():
    js = youtube.browser_tracks_js("dQw4w9WgXcQ")
    assert '"dQw4w9WgXcQ"' in js and '"clientName": "ANDROID"' in js
    for bad in ("x'); alert(1", "dQw4w9WgXcQ1"):
        try:
            youtube.browser_tracks_js(bad)
            raise AssertionError("accepted " + bad)
        except ValueError:
            pass
    assert "fmt=json3" in youtube.browser_track_js("https://www.youtube.com/api/timedtext?v=x")


def crw_by_url(pages):
    """A crw that answers each URL with pages[url] as rawHtml ("" is an empty answer)."""
    def fn(req):
        body = json.loads(req.content)
        text = pages.get(body["url"])
        if text is None:
            return httpx.Response(404, json={"success": False, "error": "Target returned 404 Not Found"})
        data = {"metadata": {"statusCode": 200, "renderedWith": "http"}}
        data["rawHtml" if "rawHtml" in body["formats"] else "markdown"] = text
        return httpx.Response(200, json={"success": True, "data": data})
    return fn


async def test_youtube_route_through_the_lanes():
    calls = []
    track = "https://www.youtube.com/api/timedtext?v=dQw4w9WgXcQ&lang=en&fmt=json3"
    pages = {youtube.watch_url("dQw4w9WgXcQ"): WATCH, track: JSON3}
    async with httpx.AsyncClient(transport=transport({("pia-crw", "/v1/scrape"): crw_by_url(pages)}, calls)) as c:
        page = await Fetcher(cfg(), c).fetch("https://youtu.be/dQw4w9WgXcQ")
    assert page.ok and page.via == "pia/crw/http" and page.title == "Never Gonna Give You Up"
    assert "[0:00] We're no strangers to love" in page.markdown and not page.partial
    assert page.note == "description and transcript"
    assert all(host == "pia-crw" for host, _ in calls)


@pytest.mark.parametrize("empty", [False, True])
async def test_youtube_retries_failed_and_empty_captions(empty):
    url = "https://youtu.be/dQw4w9WgXcQ"
    track = youtube.track_url(youtube.pick(youtube.tracks(PLAYER))["url"])
    pages = {youtube.watch_url("dQw4w9WgXcQ"): WATCH, track: ""}
    calls = []

    def serve(req):
        if not empty and len(calls) == 2:
            raise httpx.ReadTimeout("caption timeout")
        return crw_by_url(pages)(req)

    async with httpx.AsyncClient(transport=transport({("pia-crw", "/v1/scrape"): serve}, calls)) as c:
        fetcher = Fetcher(cfg(camofox=None), c)
        first = await fetcher.fetch(url)
        pages[track] = JSON3
        second = await fetcher.fetch(url)
    assert first.partial and first.interrupted
    assert not second.partial and not second.interrupted
    assert [host for host, _ in calls] == ["pia-crw", "pia-crw", "nord-crw", "pia-crw", "pia-crw"]


@pytest.mark.parametrize("reply", ["", None])
async def test_youtube_route_asks_the_browser_when_the_track_is_empty_or_failed(reply):
    calls, scripts = [], []
    track = "https://www.youtube.com/api/timedtext?v=dQw4w9WgXcQ&lang=en&fmt=json3"
    pages = {youtube.watch_url("dQw4w9WgXcQ"): WATCH, track: reply}

    def evaluate(req):
        expr = json.loads(req.content)["expression"]
        scripts.append(expr)
        if "youtubei/v1/player" in expr:
            return httpx.Response(200, json={"ok": True, "result": {"http": 200, "status": "OK", "tracks": [
                {"baseUrl": "https://www.youtube.com/api/timedtext?v=dQw4w9WgXcQ&lang=en&c=ANDROID",
                 "languageCode": "en", "kind": "", "name": "English"}]}})
        return httpx.Response(200, json={"ok": True, "result": {"http": 200, "body": JSON3}})

    routes = {("pia-crw", "/v1/scrape"): crw_by_url(pages),
              ("camofox", "/tabs"): lambda r: httpx.Response(200, json={"tabId": "t1"}),
              ("camofox", "/tabs/t1/wait"): lambda r: httpx.Response(200, json={}),
              ("camofox", "/tabs/t1/evaluate"): evaluate,
              ("camofox", "/tabs/t1"): lambda r: httpx.Response(200, json={})}
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        page = await Fetcher(cfg(), c).fetch("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert page.ok and "and so do I" in page.markdown
    assert page.note == "description and transcript (captions read in the browser)"
    assert "c=ANDROID" in scripts[1] and ("camofox", "/tabs/t1") in calls
    assert not page.interrupted
    if reply == "":
        assert any(t.startswith("pia/crw (YouTube captions): empty page") for t in page.tried)


async def test_youtube_route_without_captions_says_so():
    player = dict(PLAYER, captions={})
    watch = WATCH.replace(json.dumps(PLAYER), json.dumps(player))
    calls = []
    routes = {("pia-crw", "/v1/scrape"): crw_by_url({youtube.watch_url("dQw4w9WgXcQ"): watch})}
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        page = await Fetcher(cfg(), c).fetch("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert page.ok and page.partial and page.note == "description only: the video has no captions"
    assert "The official video." in page.markdown


# --- Reddit -----------------------------------------------------------------------------------

def test_reddit_thread_urls():
    assert reddit.thread_url("https://old.reddit.com/r/selfhosted/comments/1m208d8/self_hosted/") == \
        "https://www.reddit.com/r/selfhosted/comments/1m208d8/"
    assert reddit.thread_url("https://www.reddit.com/r/x/comments/abc12") == "https://www.reddit.com/r/x/comments/abc12/"
    assert reddit.thread_url("https://www.reddit.com/r/selfhosted/") == ""
    assert reddit.thread_url("https://evil.example/r/x/comments/abc12/") == ""


def test_reddit_tree_from_snapshot():
    snap = (FIXTURES / "reddit-thread.snapshot").read_text()
    t = reddit.parse(snap)
    assert (t.title, t.subreddit, t.author, t.points, t.total) == (
        "Self Hosted Search Engine", "r/selfhosted", "Alternative-Pea-2204", "67", "25")
    assert t.body[0].startswith("After several years") and len(t.body) == 3
    assert [c.author for c in t.comments] == ["CTRLShiftBoost", "[deleted]", "bpadair31", "colonelmattyman"]
    first = t.comments[0]
    assert first.points == "824" and len(first.text) == 2
    assert first.replies[0].author == "Alternative-Pea-2204" and first.replies[0].depth == 1
    assert first.replies[0].replies[0].more == 1
    assert "https://rampart.dev/" in t.comments[1].replies[0].text[0]
    assert t.count() == 7 and t.unopened() == 4 and t.total_count() == 25 and t.partial()
    md = reddit.markdown(t, "https://www.reddit.com/r/selfhosted/comments/1m208d8/")
    assert "## Comments (served 7 of 25)" in md
    assert "- **CTRLShiftBoost** · 824 points · 1 year ago\n  How is this different" in md
    assert "    - **CTRLShiftBoost** · 1 year ago" in md and "[3 more replies not loaded]" in md
    assert "Self-hosted search engine?" not in md            # the sidebar is not the thread
    assert reddit.more_buttons(snap) == [(3, "e56"), (1, "e34")]


def test_reddit_totals():
    assert reddit.Thread(total="1.4K").total_count() == 1400
    assert reddit.Thread(total="").total_count() == 0


async def test_reddit_route_opens_more_replies_and_returns_the_tree():
    snap = (FIXTURES / "reddit-thread.snapshot").read_text()
    expanded = snap.replace('''      - button "3 more replies" [e56]:
        - img
        - text: 3 more replies
''', '''      - 'article "Comment thread level 1: Reply from K3CAN 1 year ago"':
        - paragraph: That's not a search engine.
''')
    state = {"snap": snap}
    calls, clicks = [], []

    def click(req):
        clicks.append(json.loads(req.content)["ref"])
        state["snap"] = expanded
        return httpx.Response(200, json={})

    routes = {("camofox", "/tabs"): lambda r: httpx.Response(200, json={"tabId": "t1"}),
              ("camofox", "/tabs/t1/wait"): lambda r: httpx.Response(200, json={}),
              ("camofox", "/tabs/t1/snapshot"): lambda r: httpx.Response(
                  200, json={"snapshot": state["snap"], "url": "https://www.reddit.com/r/selfhosted/comments/1m208d8/"}),
              ("camofox", "/tabs/t1/click"): click,
              ("camofox", "/tabs/t1"): lambda r: httpx.Response(200, json={})}
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        page = await Fetcher(cfg(), c).fetch("https://old.reddit.com/r/selfhosted/comments/1m208d8/x/")
    assert page.ok and page.via == "camofox/reddit" and clicks[0] == "e56"
    assert "**K3CAN**" in page.markdown and page.note == "comment tree from the rendered thread (served 8 of 25)"
    assert page.partial and ("camofox", "/tabs/t1") in calls
    assert not any(host.endswith("crw") for host, _ in calls)


async def test_reddit_route_falls_back_to_the_page():
    calls = []
    routes = {("camofox", "/tabs"): lambda r: httpx.Response(500, json={}),
              ("pia-crw", "/v1/scrape"): crw_by_url({}),
              ("nord-crw", "/v1/scrape"): lambda r: httpx.Response(200, json={"success": True, "data": {
                  "markdown": "# Thread\n" + "words " * 100, "metadata": {"statusCode": 200, "renderedWith": "http"}}})}
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        page = await Fetcher(cfg(), c).fetch("https://www.reddit.com/r/x/comments/abc12/")
    assert page.ok and page.via == "nord/crw/http"
    assert page.tried[0].startswith("camofox/reddit: camofox unreachable")


# --- Stack Exchange ---------------------------------------------------------------------------

QUESTION = {"items": [{"title": "What does the &quot;yield&quot; keyword do?", "question_id": 231767,
                       "body": "<p>What is the use of <code>yield</code>?</p>", "score": 13000,
                       "view_count": 3900000, "answer_count": 50, "tags": ["python", "generator"],
                       "creation_date": 1224800471, "owner": {"display_name": "Alex. S."},
                       "link": "https://stackoverflow.com/questions/231767/x"}]}
ANSWERS = {"items": [{"body": "<p>To understand <strong>yield</strong>, you must understand generators.</p>",
                      "score": 18321, "is_accepted": True, "creation_date": 1224802124,
                      "owner": {"display_name": "Bite code"}},
                     {"body": "<p>Shortcut to grokking.</p>", "score": 2300, "owner": {"display_name": "user"}}],
           "has_more": True}


def test_stackexchange_sites():
    assert stackexchange.site_param("https://stackoverflow.com/questions/231767/what-does") == ("stackoverflow", "231767")
    assert stackexchange.site_param("https://unix.stackexchange.com/q/12345") == ("unix", "12345")
    assert stackexchange.site_param("https://meta.stackoverflow.com/questions/1") == ("meta.stackoverflow", "1")
    assert stackexchange.site_param("https://www.superuser.com/questions/9/x/10") == ("superuser", "9")
    assert stackexchange.site_param("https://stackoverflow.com/users/1") == ("", "")
    assert stackexchange.site_param("https://evil.example/questions/1") == ("", "")
    assert stackexchange.items('{"error_id": 502, "error_name": "throttle_violation"}') is None
    assert stackexchange.items("<html>") is None


def test_stackexchange_markdown():
    md = stackexchange.markdown(QUESTION["items"][0], ANSWERS["items"])
    assert md.startswith('# What does the "yield" keyword do?\n\nasked by Alex. S. · 2008-10-23 · score 13000')
    assert "## Answer by Bite code (score 18321, accepted)" in md and "**yield**" in md
    assert "[2 of 50 answers, highest score first]" in md


async def test_stackexchange_route():
    calls = []
    pages = {stackexchange.question_api("stackoverflow", "231767"): json.dumps(QUESTION),
             stackexchange.answers_api("stackoverflow", "231767"): json.dumps(ANSWERS)}
    async with httpx.AsyncClient(transport=transport({("pia-crw", "/v1/scrape"): crw_by_url(pages)}, calls)) as c:
        page = await Fetcher(cfg(), c).fetch("https://stackoverflow.com/questions/231767/what-does-yield-do")
    assert page.ok and page.title == 'What does the "yield" keyword do?' and page.partial
    assert page.note == "the question and its answers by votes, from the Stack Exchange API"
    assert "Collectives" not in page.markdown and len(calls) == 2


async def test_stackexchange_retries_failed_answers_but_caches_a_capped_page():
    url = "https://stackoverflow.com/questions/231767/x"
    pages = {stackexchange.question_api("stackoverflow", "231767"): json.dumps(QUESTION)}
    calls = []
    async with httpx.AsyncClient(transport=transport({("pia-crw", "/v1/scrape"): crw_by_url(pages)}, calls)) as c:
        fetcher = Fetcher(cfg(), c)
        first = await fetcher.fetch(url)
        pages[stackexchange.answers_api("stackoverflow", "231767")] = json.dumps(ANSWERS)
        second = await fetcher.fetch(url)
        cached = await fetcher.fetch(url)
    assert first.partial and first.interrupted
    assert second.partial and not second.interrupted and "Bite code" in second.markdown
    assert cached.markdown == second.markdown and len(calls) == 4


# --- views ------------------------------------------------------------------------------------

DOC = "Intro text.\n\n# Guide\nLead.\n\n## Install\nRun pip install bilatu.\n\n### Docker\nUse compose.\n\n## Usage\nCall fetch.\n"


def test_toc_and_section():
    assert views.toc(DOC) == [
        {"id": "s0", "level": 0, "heading": "(before the first heading)", "chars": 13},
        {"id": "s1", "level": 1, "heading": "Guide", "chars": len(DOC) - 13},
        {"id": "s2", "level": 2, "heading": "Install", "chars": len("## Install\nRun pip install bilatu.\n\n### Docker\nUse compose.\n\n")},
        {"id": "s3", "level": 3, "heading": "Docker", "chars": len("### Docker\nUse compose.\n\n")},
        {"id": "s4", "level": 2, "heading": "Usage", "chars": len("## Usage\nCall fetch.\n")}]
    body, info = views.section(DOC, "s2")
    assert body == "## Install\nRun pip install bilatu.\n\n### Docker\nUse compose.\n" and info["heading"] == "Install"
    assert views.section(DOC, "usage")[1]["id"] == "s4"           # by heading, any case
    assert views.section(DOC, "s9") is None
    fenced = "# A\n```\n# not a heading\n```\n## B\nx\n"
    assert [s["heading"] for s in views.toc(fenced)] == ["A", "B"]


def test_must_contain():
    rows = views.must_contain(DOC, ["pip  INSTALL", "kubernetes", ""], partial=False)
    assert rows[0]["status"] == "found" and rows[0]["count"] == 1 and rows[0]["sections"] == ["s2"]
    assert "Run pip install bilatu." in rows[0]["excerpts"][0]
    assert rows[1] == {"phrase": "kubernetes", "status": "absent", "count": 0}
    assert len(rows) == 2
    partial = views.must_contain(DOC, ["kubernetes"], partial=True)[0]
    assert partial["status"] == "unverified" and "part of this page" in partial["why"]
    assert len(views.must_contain(DOC, [str(i) for i in range(20)], False)) == views.MAX_PHRASES
    # Phrases are literal: regex syntax matches itself and cannot run as a pattern.
    assert views.must_contain("a (b+)+ c", ["(b+)+"], False)[0]["count"] == 1


def test_github_banners_stripped():
    md = ("# Discussion\n\n\nYou signed in with another tab or window. [Reload]() to refresh your session. "
          "You signed out in another tab or window. [Reload]() to refresh your session. You switched accounts "
          "on another tab or window. [Reload]() to refresh your session. Dismiss alert\n\n" + "Body text. " * 40 +
          "\n\n 97 You must be logged in to vote \n\n All reactions \n\nYou can’t perform that action at this time.")
    out = boilerplate.strip(md)
    assert "refresh your session" not in out and "Dismiss alert" not in out and "All reactions" not in out
    assert " 97 votes" in out and "perform that action" not in out and out.startswith("# Discussion\n\nBody text.")


# --- the fetch tool and /v1/fetch ----------------------------------------------------------------

async def test_mcp_fetch_views(monkeypatch):
    from bilatu import server
    from bilatu.backends import Page
    mcp, state = server.build(cfg())
    page = Page("https://example.org/doc", markdown=DOC, title="Guide", status=200, via="pia/crw/http")

    async def read(url, fresh=False):
        return page

    monkeypatch.setattr(state.fetcher, "fetch", read)

    async def call(**kw):
        return json.loads((await mcp.call_tool("fetch", {"url": page.url, **kw})).content[0].text)

    toc = await call(toc=True)
    assert [s["id"] for s in toc["toc"]] == ["s0", "s1", "s2", "s3", "s4"] and "markdown" not in toc
    sec = await call(section="s4")
    assert sec["markdown"] == "## Usage\nCall fetch.\n" and sec["section"]["heading"] == "Usage"
    assert "no such section" in (await call(section="nope"))["section"]["error"]
    check = await call(must_contain=["compose", "helm"])
    assert "markdown" not in check
    assert [r["status"] for r in check["must_contain"]] == ["found", "absent"]
    both = await call(must_contain=["compose"], query="docker", max_chars=500)
    assert both["must_contain"][0]["sections"] == ["s3"] and "Use compose." in both["markdown"]
    page.partial = True
    assert (await call(must_contain=["helm"]))["must_contain"][0]["status"] == "unverified"


def test_rest_fetch_views(tmp_path, monkeypatch):
    from test_bilatu import crw_ok, make_client
    with make_client(tmp_path, monkeypatch, {("pia-crw", "/v1/scrape"): crw_ok(DOC)}, tokens=False) as client:
        url = "https://example.org/doc"
        toc = client.get("/v1/fetch", params={"url": url, "toc": "1"}).json()
        assert toc["toc"][2]["heading"] == "Install"
        sec = client.get("/v1/fetch", params={"url": url, "section": "Docker"}).json()
        assert sec["markdown"] == "### Docker\nUse compose.\n"
        check = client.get("/v1/fetch", params=[("url", url), ("must_contain", "pip install"),
                                                 ("must_contain", "helm")]).json()
        assert [r["count"] for r in check["must_contain"]] == [1, 0] and "markdown" not in check
        many = client.get("/v1/fetch", params=[("url", url)] + [("must_contain", str(i)) for i in range(9)])
        assert many.status_code == 400
        assert client.get("/v1/fetch", params={"url": url}).json()["markdown"].strip() == DOC.strip()


# --- 0.15.1: from the live check -----------------------------------------------------------------

def test_reddit_tree_survives_a_cut():
    """max_chars without a query keeps the first threads, not the post alone."""
    from bilatu.excerpt import head_tail
    t = reddit.parse((FIXTURES / "reddit-thread.snapshot").read_text())
    md = reddit.markdown(t, "https://www.reddit.com/r/selfhosted/comments/1m208d8/")
    cut = head_tail(md, 1500)
    assert "## Comments" in cut and "**CTRLShiftBoost**" in cut


def test_youtube_auto_label_once():
    asr = {"url": "", "lang": "en", "name": "English (auto-generated)", "asr": True}
    md = youtube.markdown(PLAYER, asr, [(0.0, "hi")], "")
    assert "## Transcript (English (auto-generated))" in md
    named = youtube.markdown(PLAYER, dict(asr, name="English"), [(0.0, "hi")], "")
    assert "## Transcript (English, auto-generated)" in named


def test_stackexchange_headings_sit_under_the_answer():
    answer = {"body": "<h2>Iterables</h2><p>x</p><pre><code># not a heading\n</code></pre><h1>Top</h1>",
              "score": 1, "owner": {"display_name": "a"}}
    md = stackexchange.markdown(QUESTION["items"][0], [answer])
    assert "#### Iterables" in md and "### Top" in md and "## Answer by a (score 1)" in md
    assert "# not a heading" in md and "### not a heading" not in md


async def test_mcp_section_with_query(monkeypatch):
    from bilatu import server
    from bilatu.backends import Page
    mcp, state = server.build(cfg())
    long = "# Doc\n\n## Big\n\n" + "\n\n".join(f"Para {i} " + "filler " * 30 for i in range(30)) + \
        "\n\nThe quartz answer.\n\n## Other\nx\n"
    page = Page("https://example.org/doc", markdown=long, status=200)

    async def read(url, fresh=False):
        return page

    monkeypatch.setattr(state.fetcher, "fetch", read)
    out = json.loads((await mcp.call_tool("fetch", {"url": page.url, "section": "Big", "query": "quartz",
                                                    "max_chars": 800})).content[0].text)
    assert out["excerpt"]["mode"] == "query"
    assert "The quartz answer." in out["markdown"] and "Para 29" in out["markdown"]
    assert "Para 3 " not in out["markdown"]
    assert out["section"]["heading"] == "Big"


# Trimmed from fresh fetch results. Keep just the shell text and the browser
# exception, without any signed track addresses or session data.
YOUTUBE_FAILURES = json.loads((FIXTURES / "youtube-failures.json").read_text())


@pytest.mark.parametrize("first", [YOUTUBE_FAILURES["shell"], WATCH])
async def test_youtube_switches_exits_and_keeps_the_track_on_its_exit(first):
    watch = youtube.watch_url("dQw4w9WgXcQ")
    track = youtube.track_url(youtube.pick(youtube.tracks(PLAYER))["url"])
    calls = []
    routes = {("pia-crw", "/v1/scrape"): crw_by_url({watch: first, track: "<html><p>Try later</p></html>"}),
              ("nord-crw", "/v1/scrape"): crw_by_url({watch: WATCH, track: JSON3})}
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        page = await Fetcher(cfg(), c).fetch(watch)
    assert page.ok and not page.partial and page.via == "nord/crw/http"
    assert [host for host, _ in calls][-2:] == ["nord-crw", "nord-crw"]


@pytest.mark.parametrize("shell", [False, True])
async def test_youtube_panel_after_player_failure(shell):
    watch = youtube.watch_url("dQw4w9WgXcQ")
    calls = []
    def evaluate(req):
        expr = json.loads(req.content)["expression"]
        if "youtubei/v1/player" in expr:
            result = {"error": YOUTUBE_FAILURES["player_error"]}
        else:
            assert "Show transcript" in expr
            result = {"cues": [["0:01", "First"], ["1:02:03", "Last"]], "name": "English (auto-generated)",
                      "details": PLAYER["videoDetails"]}
        return httpx.Response(200, json={"ok": True, "result": result})

    routes = {("pia-crw", "/v1/scrape"): crw_by_url({watch: YOUTUBE_FAILURES["shell"] if shell else WATCH}),
              ("camofox", "/tabs"): lambda r: httpx.Response(200, json={"tabId": "t1"}),
              ("camofox", "/tabs/t1/wait"): lambda r: httpx.Response(200, json={}),
              ("camofox", "/tabs/t1/evaluate"): evaluate,
              ("camofox", "/tabs/t1"): lambda r: httpx.Response(200, json={})}
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        page = await Fetcher(cfg(), c).fetch(watch)
    assert not page.partial and "automatic" in page.note
    assert "[1:02:03] Last" in page.markdown and page.title == PLAYER["videoDetails"]["title"]
    assert ("camofox", "/tabs/t1") in calls


def test_youtube_invalid_responses():
    for stamp in ("NaN", {}, "oops", None):
        assert not youtube.segments(json.dumps({"events": [{"tStartMs": stamp, "segs": [{"utf8": "x"}]}]}))
    assert not youtube.segments("<html><p>Consent required</p></html>")
    assert not youtube.panel_result({"cues": [["0:01", "x"]], "details": {"videoId": "other"}}, "dQw4w9WgXcQ")[1]
    assert youtube.uncaptioned(dict(PLAYER, captions={"playerCaptionsTracklistRenderer": {"captionTracks": []}}))
    assert not youtube.uncaptioned(dict(PLAYER, captions={}, playabilityStatus={"status": "LOGIN_REQUIRED"}))


async def test_caption_preference_survives_restart_and_switches_after_browser_failure(tmp_path, monkeypatch):
    watch = youtube.watch_url("dQw4w9WgXcQ")
    track = youtube.track_url(youtube.pick(youtube.tracks(PLAYER))["url"])
    calls = []
    pages = {watch: WATCH, track: ""}
    config = cfg(state_file=str(tmp_path / "state"))
    routes = {("pia-crw", "/v1/scrape"): crw_by_url(pages),
              ("nord-crw", "/v1/scrape"): crw_by_url({watch: WATCH, track: JSON3})}

    async def browser(vid):
        calls.append(("browser", ""))
        if len(calls) == 1:
            return None, [], "panel failed"
        return youtube.pick(youtube.tracks(PLAYER)), [(1, "hello")], ""

    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        f = Fetcher(config, c)
        monkeypatch.setattr(f, "_youtube_browser", browser)
        assert (await f.fetch(watch)).via == "camofox/youtube"
        assert "youtube.com" not in f.memory
        calls.clear()
        f = Fetcher(config, c)
        monkeypatch.setattr(f, "_youtube_browser", browser)
        assert (await f.fetch(watch)).via == "nord/crw/http"
        assert calls[0][0] == "browser"
        assert f.metrics.get("bilatu_youtube_captions_total", lane="nord", tool="crw", outcome="ok") == 1
        calls.clear()
        assert (await f.fetch(watch, fresh=True)).via == "nord/crw/http"
        assert [h for h, _ in calls] == ["nord-crw", "nord-crw"]


async def test_caption_retry_after_empty_player_and_failed_browser(monkeypatch):
    watch = youtube.watch_url("dQw4w9WgXcQ")
    track = youtube.track_url(youtube.pick(youtube.tracks(PLAYER))["url"])
    empty = WATCH.replace(json.dumps(PLAYER), json.dumps(dict(PLAYER, captions={})))
    calls = []
    routes = {("pia-crw", "/v1/scrape"): crw_by_url({watch: empty}),
              ("nord-crw", "/v1/scrape"): crw_by_url({watch: WATCH, track: JSON3})}

    async def browser(vid):
        raise RuntimeError("unavailable")

    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        f = Fetcher(cfg(), c)
        f.step_memory["youtube:captions"] = "browser"
        monkeypatch.setattr(f, "_youtube_browser", browser)
        page = await f.fetch(watch)
        assert not page.partial and page.via == "nord/crw/http"
        assert f.metrics.get("bilatu_youtube_captions_total", lane="pia", tool="crw", outcome="no_captions") == 1


def test_invalid_events_are_not_caption_successes():
    assert not youtube.segments('{"events":[{"segs":[{"utf8":"no timestamp"}]}]}')
    assert not youtube.segments('{"events":[{"tStartMs":0,"segs":[{"utf8":null}]}]}')
    panel = {"automatic": True, "cues": [["0:01", "Hello"]]}
    assert youtube.panel_result(panel, "dQw4w9WgXcQ")[0]["asr"]


async def test_retry_browser_once_after_direct_misses(monkeypatch):
    watch = youtube.watch_url("dQw4w9WgXcQ")
    track = youtube.track_url(youtube.pick(youtube.tracks(PLAYER))["url"])
    calls = []
    routes = {(host, "/v1/scrape"): crw_by_url({watch: WATCH, track: ""})
              for host in ("pia-crw", "nord-crw")}

    async def browser(vid):
        if ("browser", "") in calls:
            calls.append(("browser", ""))
            return youtube.pick(youtube.tracks(PLAYER)), [(1, "hello")], ""
        calls.append(("browser", ""))
        return None, [], "empty"

    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        f = Fetcher(cfg(), c)
        monkeypatch.setattr(f, "_youtube_browser", browser)
        page = await f.fetch(watch)
        assert [h for h, _ in calls] == ["pia-crw", "pia-crw", "browser", "nord-crw", "nord-crw", "browser"]
        assert page.via == "camofox/youtube" and not page.partial
        assert f.metrics.get("bilatu_youtube_captions_total", lane="camofox", tool="browser", outcome="ok") == 1
