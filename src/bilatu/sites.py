"""Better routes for a few sites: the site's own plain view of the same content, tried before the
page itself, with the ordinary fetch as the fallback whenever the plain view doesn't answer.

The idea of per-site adapters that rewrite to a site's own public endpoint comes from donsetch
(github.com/dondai44423/donsetch, AGPL-3.0-only); this is our own code, no donsetch code is used.

- old.reddit.com asks every visitor to log in; www.reddit.com serves the same thread.
- A Discourse topic page loads its replies by script, so a plain fetch reads the first post only.
  Discourse's /raw/<topic id> view is every post's markdown with its author and post number, 100
  posts a page (MARKDOWN_TOPIC_PAGE_SIZE in Discourse's posts_controller.rb).
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

# /t/<slug>/<topic id>[/<post number>]: a slug and a number, Discourse's topic URL. The slug is
# required: /t/<number> alone is too common a path elsewhere to spend a request on.
DISCOURSE_TOPIC = re.compile(r"^/t/([^/]+)/(\d+)(?:/\d+)?/?$")
# One post's header line in the raw view: "<username> | <timestamp> | #<post number>".
DISCOURSE_POST = re.compile(r"(?m)^(\S+) \| (\d{4}-\d\d-\d\d[ T][\d:.]+(?: UTC|Z)?) \| #(\d+)[ \t]*$")
DISCOURSE_RULE = re.compile(r"(?m)^-{25}[ \t]*$")
DISCOURSE_PAGE_SIZE = 100
# Pages of the raw view read at most (500 posts); a longer topic says where it stopped.
DISCOURSE_MAX_PAGES = 5


def rewrite(url: str) -> str:
    """The URL to fetch instead of `url`, or `url` itself."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url                  # malformed: check_target refuses it
    if (parts.hostname or "").lower() == "old.reddit.com":
        return urlunsplit(parts._replace(netloc="www.reddit.com"))
    return url


def discourse_raw(url: str, page: int = 1) -> str:
    """The raw view of the Discourse topic `url` names, or "" when it doesn't look like one."""
    parts = urlsplit(url)
    m = DISCOURSE_TOPIC.match(parts.path)
    if not m or parts.scheme not in ("http", "https"):
        return ""
    query = f"page={page}" if page > 1 else ""
    return urlunsplit((parts.scheme, parts.netloc, f"/raw/{m.group(2)}", query, ""))


def discourse_posts(text: str) -> int:
    """How many posts a raw-view page holds; 0 when it isn't one (it must open with a post)."""
    head = text.lstrip()[:400]
    if not DISCOURSE_POST.match(head):
        return 0
    return len(DISCOURSE_POST.findall(text))


def discourse_title(url: str) -> str:
    m = DISCOURSE_TOPIC.match(urlsplit(url).path)
    slug = m.group(1) if m else ""
    words = slug.replace("-", " ").strip()
    return words[:1].upper() + words[1:] if words else ""


def discourse_markdown(url: str, pages: list[str], more: bool, interrupted: int = 0) -> str:
    """Raw-view pages as one markdown document: a heading per post, its author, time and number."""
    title = discourse_title(url)
    out = [f"# {title}", ""] if title else []
    for text in pages:
        text = DISCOURSE_RULE.sub("", text)
        text = DISCOURSE_POST.sub(lambda m: f"## #{m.group(3)} {m.group(1)} ({m.group(2)})", text)
        out.append(text.strip())
        out.append("")
    if interrupted:
        out.append(f"[Page {interrupted} of the topic did not answer: later posts were not read. "
                   f"They start at {discourse_raw(url, interrupted)}]")
    elif more:
        out.append(f"[Stopped after {DISCOURSE_MAX_PAGES * DISCOURSE_PAGE_SIZE} posts; "
                   f"the rest: {discourse_raw(url, DISCOURSE_MAX_PAGES + 1)}]")
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip() + "\n"
