"""Site routes (sites.py): old Reddit, Discourse's raw view, and login walls."""
import httpx

from bilatu import sites
from bilatu.backends import judge
from bilatu.fetcher import Fetcher
from test_bilatu import cfg, crw_ok, transport

OLD_REDDIT_WALL = ("# Welcome to Reddit\n\nLog in to use old Reddit\n\nTo keep Reddit safe, accounts are required "
                   "to access old Reddit. Log in, or continue without an account on reddit.com.\n\n"
                   "By continuing, you agree to our User Agreement and acknowledge that you understand the "
                   "Privacy Policy.\n\n[Log In](https://www.reddit.com/login) [Continue](https://www.reddit.com/)")


def raw_topic(first: int, count: int) -> str:
    return "".join(f"user{n} | 2024-06-10 11:41:44 UTC | #{n}\n\nPost number {n} says something useful.\n\n"
                   "-------------------------\n\n" for n in range(first, first + count))


def test_login_walls():
    assert judge(200, OLD_REDDIT_WALL).startswith("login wall")
    assert judge(200, "Sign in to continue to the forum.\n\n" + "Email Password Forgot? " * 5).startswith("login wall")
    form = "<html><body><h1>Example</h1><form><input name=u><input type='password' name=p></form></body></html>"
    assert judge(200, "# Example\n\nUser name, password, remember me. " * 3, html=form).startswith("login wall")
    # An article about signing in, or a long page with a sign-in link beside it, is content
    article = "# How OAuth works\n\n" + "You must log in to see the token flow described below. " + "Tokens rotate. " * 120
    assert judge(200, article) == ""
    assert judge(200, "# Satya Nadella\n\n[Join to view profile](/signup)\n\n" + "Chairman and CEO. " * 120) == ""


def test_rewrite():
    assert sites.rewrite("https://old.reddit.com/r/x/comments/1/y/") == "https://www.reddit.com/r/x/comments/1/y/"
    assert sites.rewrite("https://www.reddit.com/r/x/") == "https://www.reddit.com/r/x/"
    assert sites.rewrite("https://example.org/old.reddit.com") == "https://example.org/old.reddit.com"


def test_discourse_urls():
    assert sites.discourse_raw("https://discourse.nixos.org/t/how-to-use-flakes/46800") == "https://discourse.nixos.org/raw/46800"
    assert sites.discourse_raw("https://d.example/t/slug/7/12?u=x") == "https://d.example/raw/7"
    assert sites.discourse_raw("https://d.example/t/slug/7", 3) == "https://d.example/raw/7?page=3"
    assert sites.discourse_raw("https://d.example/t/7") == ""          # no slug: too common a path
    assert sites.discourse_raw("https://d.example/blog/t/slug/7") == ""
    assert sites.discourse_title("https://d.example/t/how-to-use-flakes/7") == "How to use flakes"
    assert sites.discourse_posts(raw_topic(1, 3)) == 3
    assert sites.discourse_posts("<html>Not found</html>") == 0
    md = sites.discourse_markdown("https://d.example/t/a-topic/7", [raw_topic(1, 2)], False)
    assert md.startswith("# A topic\n") and "## #2 user2 (2024-06-10 11:41:44 UTC)" in md and "-----" not in md


async def test_old_reddit_is_read_from_www():
    calls = []
    async with httpx.AsyncClient(transport=transport({("pia-crw", "/v1/scrape"): crw_ok()}, calls)) as c:
        page = await Fetcher(cfg(), c).fetch("https://old.reddit.com/r/x/comments/1/y/")
    assert page.ok and page.url == "https://www.reddit.com/r/x/comments/1/y/" and "login" in page.note


def crw_raw(bodies):
    """A crw whose raw answers come from bodies[url] (a 404 page otherwise); markdown asks get a page."""
    import json
    def fn(req):
        body = json.loads(req.content)
        if "rawHtml" in body["formats"]:
            text = bodies.get(body["url"])
            if text is None:
                return httpx.Response(200, json={"success": True, "data": {
                    "rawHtml": "<html><body><h1>Not found</h1><p>" + "nothing here " * 20 + "</p></body></html>",
                    "metadata": {"statusCode": 404}}})
            return httpx.Response(200, json={"success": True, "data": {
                "rawHtml": text, "contentType": "text/plain; charset=utf-8", "metadata": {"statusCode": 200}}})
        return httpx.Response(200, json={"success": True, "data": {
            "markdown": "# The first post only\n" + "text " * 100, "metadata": {"statusCode": 200, "renderedWith": "http"}}})
    return fn


async def test_discourse_topic_reads_every_post():
    bodies = {"https://d.example/raw/7": raw_topic(1, 100), "https://d.example/raw/7?page=2": raw_topic(101, 30)}
    calls = []
    async with httpx.AsyncClient(transport=transport({("pia-crw", "/v1/scrape"): crw_raw(bodies)}, calls)) as c:
        page = await Fetcher(cfg(), c).fetch("https://d.example/t/a-topic/7")
    assert page.ok and page.title == "A topic" and page.via.startswith("pia/crw")
    assert "## #1 user1" in page.markdown and "## #130 user130" in page.markdown
    assert "every post (130)" in page.note
    assert len(calls) == 2                                              # two raw pages, no page fetch


async def test_not_discourse_falls_back_to_the_page():
    calls = []
    async with httpx.AsyncClient(transport=transport({("pia-crw", "/v1/scrape"): crw_raw({})}, calls)) as c:
        page = await Fetcher(cfg(), c).fetch("https://shop.example/t/shirts/12")
    assert page.ok and page.markdown.startswith("# The first post only")
    assert len(calls) == 2                                              # one raw try, then the page
    assert any("raw view" in t for t in page.tried)


async def test_discourse_page_that_times_out_is_partial_not_complete():
    """Page 2 of a 130-post topic does not answer: the read says partial, a phrase from page 2 is
    unverified (not absent), and the cut-short read is not cached."""
    import json as json_lib
    from bilatu import server, views
    bodies = {"https://d.example/raw/7": raw_topic(1, 100)}
    page_two = []

    def fn(req):
        if json_lib.loads(req.content)["url"].endswith("?page=2"):
            page_two.append(1)
            raise httpx.ReadTimeout("slow")
        return crw_raw(bodies)(req)
    async with httpx.AsyncClient(transport=transport({("pia-crw", "/v1/scrape"): fn}, [])) as c:
        fetcher = Fetcher(cfg(), c)
        page = await fetcher.fetch("https://d.example/t/a-topic/7")
        assert page.ok and page.partial and "every post" not in page.note and "page 2 did not answer" in page.note
        assert "## #100 user100" in page.markdown and "later posts were not read" in page.markdown
        checked = views.must_contain(page.markdown, ["Post number 120"], page.partial)
        assert checked[0]["status"] == "unverified"
        await fetcher.fetch("https://d.example/t/a-topic/7")
        assert len(page_two) == 2                                           # not served from the cache


async def test_discourse_topic_that_ends_on_a_full_page_is_complete():
    bodies = {"https://d.example/raw/7": raw_topic(1, 100), "https://d.example/raw/7?page=2": "no posts here " * 10}
    async with httpx.AsyncClient(transport=transport({("pia-crw", "/v1/scrape"): crw_raw(bodies)}, [])) as c:
        page = await Fetcher(cfg(), c).fetch("https://d.example/t/a-topic/7")
    assert page.ok and not page.partial and "every post (100)" in page.note
