"""Ways to read less of a page: its table of contents, one section by id, and a check of
phrases the page must contain.

- toc: each heading with a section id (s1, s2, ...; s0 is the text before the first heading),
  its level and its size in characters.
- section: one section by id (or by its heading's text), with its subsections.
- must_contain: up to MAX_PHRASES phrases. Each gets a count, the sections it is in and a few
  excerpts. A phrase not found is "absent" only when Bilatu read the whole page; when it read
  part of it (comments it did not open, OCR pages it did not reach, answers past the first
  page) the phrase is "unverified", so a claim is never reported false on a partial read.
  A phrase not found comes with the closest passage, when one holds at least half its words.
  A number matches as a whole: "30" is not found in "300" or "30.5".
  Phrases are matched literally, ignoring case, runs of whitespace, emphasis marks and the style
  of quotes and dashes: patterns from a caller
  are not compiled as regular expressions, so a pattern cannot tie up the server. A phrase
  longer than MAX_PHRASE_CHARS is not checked ("unverified"), never checked by its start alone.

The idea of these views comes from donsetch (github.com/dondai44423/donsetch, AGPL-3.0-only);
this is our own code, no donsetch code is used.
"""
from __future__ import annotations

import re
from bisect import bisect_right
from dataclasses import dataclass

from .excerpt import LINE, STOPWORDS, _lines, _tokens

MAX_PHRASES = 8
MAX_PHRASE_CHARS = 200
EXCERPTS_PER_PHRASE = 3
EXCERPT_RADIUS = 160
# One character for one, so positions in the page stay true.
_PLAIN = str.maketrans("‘’‚“”„‐‑‒–—−", "'''\"\"\"------")
_PIECE = re.compile(r"\S[^\n]{0,320}(?!\S)|\S{1,320}")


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
            line = LINE.match(markdown, pos)[0].strip()
            level = len(line) - len(line.lstrip("#"))
            heads.append((pos, level, line.lstrip("#").strip()))
    out: list[Section] = []
    first = heads[0][0] if heads else len(markdown)
    if markdown[:first].strip():
        out.append(Section("s0", 0, "", 0, first, first))
    ends, open_heads = [len(markdown)] * len(heads), []     # a section ends at the next heading of its level or above
    for n, (pos, level, _) in enumerate(heads):
        while open_heads and heads[open_heads[-1]][1] >= level:
            ends[open_heads.pop()] = pos
        open_heads.append(n)
    for n, (pos, level, text) in enumerate(heads):
        nxt = heads[n + 1][0] if n + 1 < len(heads) else len(markdown)
        out.append(Section(f"s{n + 1}", level, text, pos, ends[n], nxt))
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
    marks = "[*_`]{0,3}"
    words = []
    for word in phrase.split():
        # "is 30." is also in "is **30**."
        core = word.rstrip(".,;:!?)") or word
        words.append(re.escape(core) + (marks + re.escape(word[len(core):]) if core != word else ""))
    body = rf"{marks}\s+{marks}".join(words)
    # A number is a whole one, with its sign ("-30" is not 30, "3-30" is a range).
    before = r"(?<!\d)(?<!\d[.,])" if phrase[0].isdigit() else ""
    after = (r"(?!\d|[.,]\d)" if phrase[-1].isdigit()
             else r"(?!\d)" if phrase[-1] in ".," and phrase[-2:-1].isdigit() else "")
    return re.compile(before + body + after, re.I)


def _negative(text: str, start: int) -> bool:
    """Ignore Markdown around a minus, keeping ranges such as **3**-30."""
    i = start - 1
    while i >= 0 and text[i] in "*_`":
        i -= 1
    if i < 0 or text[i] != "-":
        return False
    i -= 1
    while i >= 0 and text[i] in "*_`":
        i -= 1
    return i < 0 or not (text[i].isalnum() or text[i] in "%)]}")


def _closest(pieces: list[tuple[int, str, set[str]]], phrase: str) -> tuple[int, str] | None:
    """(position, text) of the passage with the most of the phrase's words, when it has half of them."""
    words = set(_tokens(phrase))
    words = words - STOPWORDS or words
    best = max(pieces, key=lambda p: len(words & p[2]), default=None)
    if best is None or not words or 2 * len(words & best[2]) < len(words):
        return None
    return best[0], best[1]


def must_contain(markdown: str, phrases: list[str], partial: bool) -> list[dict]:
    found = sections(markdown)
    starts = [s.start for s in found]
    plain = markdown.translate(_PLAIN)
    pieces = None      # the page in passages, with their words: made when a phrase is missing

    def where(pos: int) -> str:
        at = bisect_right(starts, pos) - 1         # their own texts follow one another
        return found[at].id if at >= 0 and pos < found[at].own_end else ""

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
        matches = _pattern(phrase.translate(_PLAIN)).finditer(plain)
        hits = [m for m in matches if not _negative(plain, m.start())] if phrase[0].isdigit() else list(matches)
        ids = [sid for sid in dict.fromkeys(where(m.start()) for m in hits) if sid]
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
        if not hits:
            if pieces is None:
                pieces = [(m.start(), m[0], set(_tokens(m[0]))) for m in _PIECE.finditer(markdown)]
            if near := _closest(pieces, phrase):
                row["closest"] = {"section": where(near[0]), "text": " ".join(near[1].split())}
        out.append(row)
    return out
