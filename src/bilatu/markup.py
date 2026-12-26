"""Patterns and scans for text that a page wrote, shared by the readers.

The page chooses its text, so a scan has to stay linear in its length: what follows an opening mark is
never read past the next opening mark of the same kind, and once a closing tag is missing it is not
looked for again."""
from __future__ import annotations

import re
from collections.abc import Callable, Iterator

# A Markdown image, and a link's target with the bracket before it. An address may hold brackets
# ("?filter[lang]=en"), but not the start of another target.
DESTINATION = r"\]\((?:[^)\]]|\](?!\())*+\)"
IMAGE = re.compile(r"!\[[^\[\]]*" + DESTINATION)
TARGET = re.compile(DESTINATION)
LINK = re.compile(r"\[([^\[\]]*)" + DESTINATION)
TAG = re.compile(r"<[^<>]+>")
URL = re.compile(r"https?://\S+")


def words_only(markdown: str) -> str:
    """Markdown without its images, link targets and addresses."""
    return URL.sub(" ", TARGET.sub("]", IMAGE.sub(" ", markdown)))


def elements(html: str, *tags: str, wanted: Callable[[str], bool] | None = None) -> Iterator[tuple[str, str, str]]:
    """(tag, attributes, inner HTML) of each element of these kinds, in page order. One ends at the first
    closing tag of its kind, and the next is looked for after it. `wanted` picks by the attributes."""
    opening = re.compile(rf"<({'|'.join(tags)})\b([^<>]*)>", re.I)
    closing = {tag: re.compile(rf"</{tag}\s*>", re.I) for tag in tags}
    pos = 0
    while closing and (m := opening.search(html, pos)):
        pos, tag = m.end(), m[1].lower()
        if tag not in closing or (wanted and not wanted(m[2])):
            continue
        end = closing[tag].search(html, pos)
        if end is None:
            del closing[tag]
            continue
        yield tag, m[2], html[pos:end.start()]
        pos = end.end()
