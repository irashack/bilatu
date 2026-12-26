"""Every pass over a page's text takes time, and gives output, in proportion to the page's length."""
import signal
from contextlib import contextmanager

import pytest

from bilatu import backends, boilerplate, convert, engines, excerpt, firecrawl, pdfview, tavily, tidy, views, youtube
from bilatu.backends import Page
from bilatu.htmlmd import html_markdown

URL = "https://example.com/"
CHARS = 60_000
SECONDS = 2.5       # of processor time, for a pass that needs well under one
BEFORE = ("", "alpha ", "|\n| ", "# a ", "perform that action\n")
AFTER = "\nomega"

MARKDOWN = ["![", "](", "[", "[a](", "![a](", "](a ", "[a](b)\n", "`", "```\n", " ", "\t", "\n", " \n", "*", "#", "# a\n",
            "# alpha\n", "## related\n- a\n", "|", "| ", "|---|\n", "a{b:c}", "{", "a{", "(", "<", "&", "- ", "1", "1,", "1. ",
            "https://a ", "> ", "a ", "a", "a.", "a-", "alpha. ", "we use cookies\n", "accept all\ncookie settings\n",
            "](]", "[a](b[", "# alpha\r", "loading\n", "article detail\n", "copy\n", "share ", "~~~\n"]
HTML = ["<body><pre>", "<body><pre></pre>", "<a ", "<a>", "<a href='", "<p>", "<p class=result__a>", "<div class='",
        "<div class=\"algo\">", "<div class=\"algo\"><a href=b>", "<b> </b>", " <!---->", "<b>", "<br>", "<li>", "<li>a",
        "<table>", "<table><tr><td>a", "<tr>", "<td>a", "<blockquote>", "<main>", "<!--", "<text>", "<p t=\"1\">",
        "<div id=\"viewer\" ", "id=\"viewer\" class=\"pdfViewer ", "&#", "<", "[", "](", "![", " ", "<b hidden>", "</b>"]


def prepare(**page):
    return convert.prepare(Page(URL, status=200, **page), False, True, 64).markdown


PASSES = {
    "prepare markdown": (MARKDOWN, lambda s: prepare(markdown=s)),
    "tidy": (MARKDOWN, tidy.tidy),
    "strip": (MARKDOWN, boilerplate.strip),
    "verdict": (MARKDOWN, boilerplate.verdict),
    "excerpt": (MARKDOWN, lambda s: excerpt.excerpt(s, "alpha beta", 500)[0]),
    "must_contain": (MARKDOWN, lambda s: views.must_contain(s, ["alpha 3", "a"], False)),
    "toc": (MARKDOWN, views.toc),
    "plain text": (MARKDOWN, tavily._as_text),
    "images": (MARKDOWN, lambda s: "".join(tavily._images(s, URL))),
    "links": (MARKDOWN, lambda s: "".join(firecrawl.links_of(s, "", URL))),
    "title": (MARKDOWN, lambda s: firecrawl.title_of(s, "")),
    "prepare html": (HTML, lambda s: prepare(raw=s)),
    "judge html": (HTML, lambda s: backends.not_html("", s, s)),
    "duckduckgo": (HTML, engines.parse_duckduckgo),
    "yahoo": (HTML, engines.parse_yahoo),
    "transcript": (HTML, youtube.segments),
    "viewer": (HTML, pdfview.from_html),
}


class TooSlow(Exception):
    pass


@contextmanager
def limit(seconds):
    def stop(*_):
        raise TooSlow
    before = signal.signal(signal.SIGVTALRM, stop)
    signal.setitimer(signal.ITIMER_VIRTUAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_VIRTUAL, 0)
        signal.signal(signal.SIGVTALRM, before)


def check(work, text):
    """What went wrong with this text, or ""."""
    try:
        with limit(SECONDS):
            out = work(text)
    except TooSlow:
        return "too slow"
    except RecursionError:
        return ""           # the converter's answer to a page nested too deeply
    return "too long" if isinstance(out, str) and len(out) > 12 * len(text) + 1000 else ""


@pytest.mark.parametrize("name", PASSES)
def test_repeated_marks(name):
    marks, work = PASSES[name]
    bad = []
    for n, mark in enumerate(marks):
        text = BEFORE[n % len(BEFORE)] + (mark * CHARS)[:CHARS] + AFTER
        if why := check(work, text) or check(work, (mark * CHARS)[:CHARS]):
            bad.append((mark, why))
            if len(bad) == 3:
                break
    assert not bad


DOCUMENTS = {
    "tables in tables": "<table><tr><td>a" * 40,
    "one long row": "<table><tr>" + "<td>a" * 4000 + "<tr><td>a" * 4000,
    "end tags alone": "<b hidden>" * 3000 + "</i>" * 5000,
    "wrapped text": "<b><div>" * 200 + "alpha " * 30_000,
    "lists": "<ul><li><ul>" + "<b hidden>" * 3000 + "<li></li>" * 3000,
    "mains": "<main>" * 200 + "<b>a</b>" * 5000,
    "quotes": "<blockquote>" * 200 + "a<br>" * 5000,
    "list levels": "<ul><li>" * 100 + "<li>a" * 8000,
    "line numbers": "<pre>" + "<span class=lineno>" * 200 + "1" * 40_000 + "a",
}


@pytest.mark.parametrize("name", DOCUMENTS)
def test_documents(name):
    assert check(html_markdown, DOCUMENTS[name]) == ""


def test_many_small_sections_and_one_long_word():
    sections = "".join(f"# alpha {i}\n\nb\n\n" for i in range(6000))
    word = "# b\n\n" + "x" * 100 + " alpha " + "y" * 60_000 + " " + "z" * 60_000
    for text in (sections, word):
        assert check(lambda s: excerpt.excerpt(s, "alpha", 60_000)[0], text) == ""


LONG = "alpha " * 10_000
PAGES = {
    "long table header": "| " + LONG + "|\n|---|\n" + "| a |\n" * 10_000,
    "table header of a chunk": "| " + "a" * 1150 + "|\n|---|\n" + "|\n" * 40_000,
    "long heading": "# b\n\nb\n\n# c\n\nc\n\n# " + LONG * 2 + "\n\n" + ("beta " * 200 + "\n\n") * 80,
    "copy lines and blanks": "copy\n" * 15_000 + "\n" * 60_000 + "```\na\n```\n",
}


@pytest.mark.parametrize("name", PAGES)
def test_pages(name):
    assert check(lambda s: excerpt.excerpt(s, "alpha", 500)[0], PAGES[name]) == ""
    assert check(tidy.tidy, PAGES[name]) == ""


def test_an_address_with_brackets_is_not_text():
    text = "[Guide](/search?filter[lang]=en) and ![x](/i[1].png) end"
    assert tavily._as_text(text) == "Guide and  end"
    assert backends.readable_chars(text) == len("Guideandend")


def test_an_excerpt_is_as_long_as_it_may_be():
    page = "".join(f"# Part {i}\n\nalpha {'word ' * (i % 7)}\n\n" for i in range(300))
    for size in range(300, 4000, 211):
        text = excerpt.excerpt(page, "alpha", size)[0]
        assert size - 120 < len(text) <= size


def test_a_table_in_a_table():
    cell = "<table><tr><th>x<th>1</tr><tr><td>y<td>2</tr></table>"
    assert html_markdown(f"<table><tr><th>Name<th>Kind</tr><tr><td>A<td>b</tr><tr><td>Menu<td>{cell}</tr></table>") == (
        "| Name | Kind |\n| --- | --- |\n| A | b |\n\nMenu\n\n| x | 1 |\n| --- | --- |\n| y | 2 |")


def test_an_uneven_table_keeps_its_cells():
    short = html_markdown("<table><tr><th>a<th>b<tr><td>c</table>")
    assert short == "| a | b |\n| --- | --- |\n| c | |"
    text = html_markdown("<table><tr>" + "<td>a" * 3000 + "<tr><td>b" * 50 + "</table>")
    assert text.count("a") == 3000 and text.endswith("| b |\n| b |")


async def test_a_page_of_many_tags_goes_to_the_child(monkeypatch):
    sent = []

    async def child(job):
        sent.append(job)
        return {"markdown": "from the child"}
    monkeypatch.setattr(convert, "_in_child", child)
    done = await convert.Converter().prepare(Page(URL, status=200, raw="<b>a</b>" * 6000), False, True, 64)
    assert sent and done.markdown == "from the child"
