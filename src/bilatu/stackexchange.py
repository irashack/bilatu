"""Stack Exchange questions from the site's public API: the question, then its answers by votes,
each with its author, score and whether it was accepted.

A question page fetched as HTML is mostly site chrome (118,495 characters for one Stack Overflow
question, opening with "Collectives on Stack Overflow"). api.stackexchange.com
needs no key for this (300 requests a day per address) and answers through the lanes.

The idea of a Stack Exchange adapter comes from donsetch (github.com/dondai44423/donsetch,
AGPL-3.0-only); this is our own code, no donsetch code is used.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import re
from urllib.parse import urlsplit

from .htmlmd import html_markdown

API = "https://api.stackexchange.com/2.3"
# Hosts whose API site name is the host's first label (stackoverflow.com -> stackoverflow).
OWN_DOMAINS = {"stackoverflow.com", "superuser.com", "serverfault.com", "askubuntu.com", "mathoverflow.net",
               "stackapps.com"}
QUESTION = re.compile(r"^/(?:questions|q)/(\d+)(?:/[^/]*)?(?:/\d+)?/?$")
# Answers read at most (the API's own page cap is 100).
MAX_ANSWERS = 30


def site_param(url: str) -> tuple[str, str]:
    """(API site name, question id) for a question URL, or ("", "")."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    m = QUESTION.match(parts.path)
    if not m or parts.scheme not in ("http", "https"):
        return "", ""
    if host in OWN_DOMAINS:
        return host.rsplit(".", 1)[0], m.group(1)
    if host.startswith("meta.") and host[5:] in OWN_DOMAINS:
        return "meta." + host[5:].rsplit(".", 1)[0], m.group(1)
    if host.endswith(".stackexchange.com") and host.count(".") in (2, 3):
        return host[: -len(".stackexchange.com")], m.group(1)
    return "", ""


def question_api(site: str, qid: str) -> str:
    return f"{API}/questions/{qid}?site={site}&filter=withbody"


def answers_api(site: str, qid: str) -> str:
    return (f"{API}/questions/{qid}/answers?site={site}&filter=withbody&sort=votes&order=desc"
            f"&pagesize={MAX_ANSWERS}")


def items(body: str) -> list[dict] | None:
    """The API answer's items, or None when it is an error or not the API's JSON."""
    try:
        data = json.loads(body)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("error_id") or not isinstance(data.get("items"), list):
        return None
    return [i for i in data["items"] if isinstance(i, dict)]


def _date(ts) -> str:
    try:
        return dt.datetime.fromtimestamp(int(ts), dt.timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _owner(item: dict) -> str:
    return html.unescape(str((item.get("owner") or {}).get("display_name") or "unknown"))


def _body(html_text: str) -> str:
    """A post's markdown with its headings two levels down, under the answer's own ## heading
    (fenced code is left alone)."""
    from .excerpt import _lines
    md = html_markdown(html_text).strip()
    heads = [pos for pos, _, heading in _lines(md) if heading]
    for pos in reversed(heads):
        md = md[:pos] + "##" + md[pos:]
    return re.sub(r"(?m)^#{7,}", "######", md)


def markdown(question: dict, answers: list[dict]) -> str:
    title = html.unescape(str(question.get("title") or "Question"))
    out = [f"# {title}", ""]
    meta = [f"asked by {_owner(question)}", _date(question.get("creation_date")),
            f"score {question.get('score', 0)}"]
    if question.get("view_count") is not None:
        meta.append(f"{int(question['view_count']):,} views")
    count = question.get("answer_count")
    if count is not None:
        meta.append(f"{count} answers")
    if question.get("tags"):
        meta.append("tags: " + ", ".join(map(str, question["tags"])))
    out += [" · ".join(m for m in meta if m), "", _body(str(question.get("body") or "")), ""]
    for a in answers:
        head = f"## Answer by {_owner(a)} (score {a.get('score', 0)}"
        head += ", accepted)" if a.get("is_accepted") else ")"
        out += [head, "", _date(a.get("creation_date")), "", _body(str(a.get("body") or "")), ""]
    if isinstance(count, int) and count > len(answers):
        out.append(f"[{len(answers)} of {count} answers, highest score first]")
    if question.get("link"):
        out.append(f"[Source: {question['link']} (Stack Exchange API, CC BY-SA)]")
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip() + "\n"
