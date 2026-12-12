"""Reddit threads as a comment tree: each comment's author, age and points where shown, nested
under its parent, with a "served N of M" line.

Reddit refuses its `.json` endpoints and its shreddit partials from our VPN exits (a 403, and a
"blocked by network security" page in the browser), and a plain fetch reads
the post and a few comments only, because the rest load by script. The thread does render in
camofox-browser, whose accessibility snapshot marks every comment as an article ("Comment from
<author> <age>", "Comment thread level <n>: Reply from <author> <age>"), so the tree is read from
that snapshot. A few "N more replies" buttons are opened first, the largest first, while time is
left.

The idea of reading a Reddit thread as a tree with a served-of-total count comes from donsetch
(github.com/dondai44423/donsetch, AGPL-3.0-only); this is our own code, no donsetch code is used.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .backends import _SNAP_LINE

HOSTS = {"reddit.com", "www.reddit.com", "old.reddit.com", "new.reddit.com", "np.reddit.com", "m.reddit.com"}
THREAD = re.compile(r"^/r/([A-Za-z0-9_]+)/comments/([a-z0-9]+)(?:/[^/]*)?/?$", re.I)
TOP = re.compile(r"^Comment from (.+) ((?:\d+|an?) \w+ ago|just now)$")
REPLY = re.compile(r"^Comment thread level (\d+): Reply from (.+) ((?:\d+|an?) \w+ ago|just now)$")
MORE = re.compile(r"^(\d[\d,]*) more repl(?:y|ies)$")
TOTAL = re.compile(r"^([\d.,]+[KkMm]?) Go to comments$")
COUNT = re.compile(r"^[\d.,]+[KkMm]?$")
# Snapshot lines YAML had to quote whole: - 'article "Comment thread level 1: ..."':
QUOTED = re.compile(r"^(\s*)- '((?:[^']|'')*)'(:.*)?$")
# "N more replies" buttons opened at most, largest first.
MAX_EXPAND = 4


def thread_url(url: str) -> str:
    """The thread's canonical www URL, or "" when `url` isn't a Reddit thread."""
    parts = urlsplit(url)
    if (parts.hostname or "").lower() not in HOSTS or parts.scheme not in ("http", "https"):
        return ""
    m = THREAD.match(parts.path)
    return f"https://www.reddit.com/r/{m.group(1)}/comments/{m.group(2)}/" if m else ""


def more_buttons(snapshot: str) -> list[tuple[int, str]]:
    """(replies, ref) of each "N more replies" button, largest first."""
    out = []
    for m in re.finditer(r'button "(\d[\d,]*) more repl(?:y|ies)" \[(e\d+)\]', snapshot):
        out.append((int(m.group(1).replace(",", "")), m.group(2)))
    return sorted(out, key=lambda t: -t[0])


@dataclass
class Comment:
    author: str
    age: str
    depth: int
    indent: int
    text: list[str] = field(default_factory=list)
    points: str = ""
    more: int = 0
    replies: list["Comment"] = field(default_factory=list)


@dataclass
class Thread:
    title: str = ""
    subreddit: str = ""
    author: str = ""
    age: str = ""
    points: str = ""
    total: str = ""
    body: list[str] = field(default_factory=list)
    comments: list[Comment] = field(default_factory=list)

    def count(self) -> int:
        def walk(cs):
            return sum(1 + walk(c.replies) for c in cs)
        return walk(self.comments)

    def total_count(self) -> int:
        """The thread's comment total as a number (1.4K is 1400), or 0 when not shown."""
        m = re.fullmatch(r"([\d.,]+)([KkMm]?)", self.total)
        if not m:
            return 0
        try:
            n = float(m.group(1).replace(",", ""))
        except ValueError:
            return 0
        return int(n * {"": 1, "k": 1000, "m": 1000000}[m.group(2).lower()])

    def partial(self) -> bool:
        return self.unopened() > 0 or self.count() < self.total_count()

    def unopened(self) -> int:
        def walk(cs):
            return sum(c.more + walk(c.replies) for c in cs)
        return walk(self.comments)


def _lines(snapshot: str):
    """(indent, role, name, attrs, value) for each snapshot line."""
    for line in snapshot.splitlines():
        q = QUOTED.match(line)
        if q:
            line = f"{q.group(1)}- {q.group(2).replace(chr(39) * 2, chr(39))}{q.group(3) or ''}"
        m = _SNAP_LINE.match(line)
        if not m:
            continue
        value = (m.group(5) or "").strip()
        if len(value) > 1 and value[0] == value[-1] == '"':
            value = value[1:-1].replace('\\"', '"')
        yield len(m.group(1)), m.group(2), (m.group(3) or "").replace('\\"', '"'), m.group(4) or "", value


def parse(snapshot: str) -> Thread:
    t = Thread()
    stack: list[Comment] = []
    para: tuple[int, list[str]] | None = None       # (indent, words) of the paragraph being read
    post_indent = -1
    in_post = False
    want_points: tuple[int, Comment | None] | None = None
    for indent, role, name, attrs, value in _lines(snapshot):
        if para is not None and indent <= para[0]:
            para = None
        if para is not None:
            if role in ("text", "strong", "emphasis", "code", "time") and value:
                para[1].append(value)
            elif role == "link" and name:
                para[1].append(name)
            continue
        while stack and indent <= stack[-1].indent:
            stack.pop()
        node = stack[-1] if stack else None
        if role == "article" and (m := TOP.match(name) or REPLY.match(name)):
            reply = m.re is REPLY
            c = Comment(author=m.group(2 if reply else 1), age=m.group(3 if reply else 2),
                        depth=int(m.group(1)) if reply else 0, indent=indent)
            (node.replies if node else t.comments).append(c)
            stack.append(c)
            in_post = False
            continue
        if role == "heading" and name.startswith("Post Title: "):
            t.title, post_indent, in_post = name[len("Post Title: "):], indent, True
            continue
        if not t.title:
            if role == "link" and name.startswith("Author: "):
                t.author = name[len("Author: "):]
            elif role == "link" and re.fullmatch(r"r/[A-Za-z0-9_]+", name) and not t.subreddit:
                t.subreddit = name
            elif role == "time" and value and not t.age:
                t.age = value
            continue
        if role == "button" and (m := TOTAL.match(name)):
            t.total = m.group(1)
        mine = node.indent + 2 if node else post_indent
        if indent != mine or (node is None and not in_post):
            continue
        if role == "paragraph":
            words: list[str] = [value] if value else []
            (node.text if node else t.body).append(words)  # type: ignore[arg-type]
            para = (indent, words)
        elif role == "button" and name == "Upvote":
            want_points = (indent, node)
            continue
        elif role == "button" and (m := MORE.match(name)) and node:
            node.more = int(m.group(1).replace(",", ""))
        elif role == "text" and want_points and want_points[0] == indent and COUNT.match(value):
            if want_points[1] is None:
                t.points = value
            else:
                want_points[1].points = value
        elif role == "region" and node is None:
            in_post = False
        want_points = None
    for c in _walk(t.comments):
        c.text = [" ".join(w).strip() for w in c.text if " ".join(w).strip()]  # type: ignore[union-attr]
    t.body = [" ".join(w).strip() for w in t.body if " ".join(w).strip()]  # type: ignore[union-attr]
    return t


def _walk(cs: list[Comment]):
    for c in cs:
        yield c
        yield from _walk(c.replies)


def markdown(t: Thread, url: str) -> str:
    out = [f"# {t.title}", ""]
    meta = [x for x in (t.subreddit, f"u/{t.author}" if t.author else "", t.age,
                        f"{t.points} points" if t.points else "", f"{t.total} comments" if t.total else "") if x]
    if meta:
        out += [" · ".join(meta), ""]
    out += [p for b in t.body for p in (b, "")]
    served = t.count()
    line = f"## Comments (served {served}" + (f" of {t.total})" if t.total else ")")
    out += [line, ""]

    def emit(c: Comment, level: int):
        pad = "  " * level
        head = " · ".join(x for x in (f"**{c.author}**", f"{c.points} points" if c.points else "", c.age) if x)
        out.append(f"{pad}- {head}")
        for p in c.text:
            out.append(f"{pad}  {p}")
        for r in c.replies:
            emit(r, level + 1)
        if c.more:
            out.append(f"{pad}  - [{c.more} more repl{'y' if c.more == 1 else 'ies'} not loaded]")

    for n, c in enumerate(t.comments):
        if n:
            # A blank line between top-level threads: a cut (max_chars without a query) can then
            # keep the first threads instead of dropping the whole tree.
            out.append("")
        emit(c, 0)
    rest = t.unopened()
    out += ["", f"[Served {served} comments{f' of {t.total}' if t.total else ''}; "
                f"{rest} replies behind \"more replies\" were not opened. The thread: {url}]" if rest else
            f"[Served {served} comments{f' of {t.total}' if t.total else ''}. The thread: {url}]"]
    return "\n".join(out).strip() + "\n"
