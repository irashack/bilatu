"""Ways to read less of a page: its table of contents, one section by id, and a check of
phrases the page must contain.

- toc: each heading with a section id (s1, s2, ...; s0 is the text before the first heading),
  its level and its size in characters.
- section: one section by id (or by its heading's text), with its subsections.
- must_contain: up to MAX_PHRASES phrases. Each gets a count, the sections it is in and a few
  excerpts. A phrase not found is "absent" only when Bilatu read the whole page; when it read
  part of it (comments it did not open, OCR pages it did not reach, answers past the first
  page) the phrase is "unverified", so a claim is never reported false on a partial read.
  Phrases are matched literally, ignoring case and runs of whitespace: patterns from a caller
  are not compiled as regular expressions, so a pattern cannot tie up the server. A phrase
  longer than MAX_PHRASE_CHARS is not checked ("unverified"), never checked by its start alone.

The idea of these views comes from donsetch (github.com/dondai44423/donsetch, AGPL-3.0-only);
this is our own code, no donsetch code is used.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .excerpt import _lines

MAX_PHRASES = 8
MAX_PHRASE_CHARS = 200
EXCERPTS_PER_PHRASE = 3
EXCERPT_RADIUS = 160


@dataclass
class Section:
    id: str
    level: int
    heading: str
    start: int
    end: int          # the end of the section with its subsections
    own_end: int      # the end of the section's own text, before its first subsection


def sections(markdown: str) -> list[Section]:
    heads: list[tuple[int, int, str]] = []
    for pos, _, heading in _lines(markdown):
        if heading:
            end = markdown.find("\n", pos)
            line = markdown[pos:end if end >= 0 else len(markdown)].strip()
            level = len(line) - len(line.lstrip("#"))
            heads.append((pos, level, line.lstrip("#").strip()))
    out: list[Section] = []
    first = heads[0][0] if heads else len(markdown)
    if markdown[:first].strip():
        out.append(Section("s0", 0, "", 0, first, first))
    for n, (pos, level, text) in enumerate(heads):
        nxt = heads[n + 1][0] if n + 1 < len(heads) else len(markdown)
        end = next((p for p, lv, _ in heads[n + 1:] if lv <= level), len(markdown))
        out.append(Section(f"s{n + 1}", level, text, pos, end, nxt))
    return out


def toc(markdown: str) -> list[dict]:
    return [{"id": s.id, "level": s.level, "heading": s.heading or "(before the first heading)",
             "chars": s.end - s.start} for s in sections(markdown)]


def section(markdown: str, wanted: str) -> tuple[str, dict] | None:
    """The section `wanted` names (an id such as s3, or a heading's text), or None."""
    wanted = wanted.strip()
    found = sections(markdown)
    plain = lambda t: " ".join(re.sub(r"[`*_\\[\]]", "", t).split()).casefold()
    hit = next((s for s in found if s.id == wanted), None)
    if hit is None:
        hit = next((s for s in found if plain(s.heading) == plain(wanted)), None)
    if hit is None:
        hit = next((s for s in found if wanted and plain(wanted) in plain(s.heading)), None)
    if hit is None:
        return None
    return markdown[hit.start:hit.end].strip() + "\n", {"id": hit.id, "heading": hit.heading, "level": hit.level}


def _pattern(phrase: str) -> re.Pattern:
    words = phrase.split()
    return re.compile(r"\s+".join(map(re.escape, words)), re.I)


def must_contain(markdown: str, phrases: list[str], partial: bool) -> list[dict]:
    found = sections(markdown)

    def where(pos: int) -> str:
        own = [s for s in found if s.start <= pos < s.own_end]
        return own[-1].id if own else ""

    out = []
    for phrase in phrases[:MAX_PHRASES]:
        phrase = " ".join(str(phrase).split())
        if not phrase:
            continue
        if len(phrase) > MAX_PHRASE_CHARS:
            # Checking only the start of a phrase could say "found" for one that is not there.
            out.append({"phrase": phrase[:MAX_PHRASE_CHARS] + "…", "status": "unverified", "count": 0,
                        "why": f"the phrase is longer than {MAX_PHRASE_CHARS} characters; "
                               "ask for a shorter one"})
            continue
        hits = list(_pattern(phrase).finditer(markdown))
        ids: list[str] = []
        for m in hits:
            sid = where(m.start())
            if sid and sid not in ids:
                ids.append(sid)
        excerpts = []
        for m in hits[:EXCERPTS_PER_PHRASE]:
            a, b = max(0, m.start() - EXCERPT_RADIUS), min(len(markdown), m.end() + EXCERPT_RADIUS)
            text = " ".join(markdown[a:b].split())
            excerpts.append(("…" if a else "") + text + ("…" if b < len(markdown) else ""))
        status = "found" if hits else ("unverified" if partial else "absent")
        row = {"phrase": phrase, "status": status, "count": len(hits)}
        if hits:
            row.update(sections=ids, excerpts=excerpts)
        elif partial:
            row["why"] = "Bilatu read only part of this page; the phrase may be in the rest"
        out.append(row)
    return out
