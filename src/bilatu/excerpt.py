"""Page-local BM25 excerpts with deterministic, character-budgeted output."""
import math
import re
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass

from .markup import DESTINATION

# Paragraph grouping target and BM25 saturation / length normalization.
CHUNK_SIZE = 1200
K1, B = 1.2, 0.75
STOPWORDS = frozenset("a an and are as at be by for from how in is it of on or that the this to was what when where which with".split())
# The part of a section's heading that the later parts of the section carry, and the least room a
# table's rows get beside its header.
INHERITED_CHARS, MIN_ROWS = 500, 300
# One line, as str.splitlines ends it.
LINE = re.compile("[^\n\r\v\f\x1c-\x1e\x85\u2028\u2029]*")
HEADING = re.compile(r"^#{1,6}\s")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
TABLE_RULE = re.compile(r"[\s:|-]+")


def _lines(text):
    """Yield offsets and structural lines, treating fenced content as opaque."""
    offset = 0
    fence = ""
    for line in text.splitlines(True):
        marker = FENCE.match(line)
        blank = not fence and not line.strip()
        heading = not fence and bool(HEADING.match(line))
        if marker:
            run = marker[1]
            if not fence:
                fence = run
            elif run.startswith(fence) and not line[marker.end():].strip():
                fence = ""
        yield offset, blank, heading
        offset += len(line)


def _blocks(text):
    start = 0
    for end, blank, _ in _lines(text):
        if blank:
            if block := text[start:end].strip():
                yield from _table_rows(block)
            start = end
    if block := text[start:].strip():
        yield from _table_rows(block)


def _table_rows(block):
    """A long markdown table becomes groups of rows, each with the header repeated, so the rows
    that answer a question can be picked without the whole table."""
    lines = block.split("\n")
    # A caption line can sit right above the table ("GDP ... by country" on Wikipedia): it
    # stays with the header, so every group carries it.
    start = next((i for i in range(len(lines) - 1) if lines[i].lstrip().startswith("|")
                  and TABLE_RULE.fullmatch(lines[i + 1])), None)
    if (len(block) <= 2 * CHUNK_SIZE or start is None or len(lines) - start < 4
            or not all(l.lstrip().startswith("|") for l in lines[start:])):
        yield block
        return
    header = "\n".join(lines[:start + 2])
    if len(header) > CHUNK_SIZE:
        yield block
        return
    room = max(CHUNK_SIZE - len(header), MIN_ROWS)
    group, length = [], 0
    for row in lines[start + 2:]:
        if group and length + len(row) + 1 > room:
            yield header + "\n" + "\n".join(group)
            group, length = [], 0
        group.append(row)
        length += len(row) + 1
    if group:
        yield header + "\n" + "\n".join(group)


def _cut(text, size, tail=False):
    if size <= 0:
        return ""
    if len(text) <= size:
        return text
    edge = len(text) - size if tail else size
    for boundaries in (
        (pos for pos, blank, _ in _lines(text) if blank),
        (m.end() for m in re.finditer(r"\n", text)),
        (m.start() for m in re.finditer(r"\s+", text)),
    ):
        if tail:
            point = next((p for p in boundaries if edge <= p < len(text)), None)
        else:
            point = max((p for p in boundaries if 0 < p <= edge), default=None)
        if point is not None:
            return (text[point:] if tail else text[:point]).strip()
    return (text[-size:] if tail else text[:size]).strip()


def head_tail(markdown: str, max_chars: int) -> str:
    if len(markdown) <= max_chars:
        return markdown
    marker = "[… {} characters omitted …]"
    available = max(0, max_chars - len(marker.format(len(markdown))) - 4)
    tail = _cut(markdown, available // 3, tail=True)
    head = _cut(markdown, available - available // 3)
    gap = marker.format(len(markdown) - len(head) - len(tail))
    return "\n\n".join(filter(None, (head, gap, tail)))[:max(0, max_chars)]


# Preserve offsets in the visible text so the same tokens can locate a passage.
_HIDDEN = re.compile(DESTINATION + r"|https?://\S+", re.I)
_WORD = re.compile(r"[^\W_]+")


def _word_spans(text):
    visible = _HIDDEN.sub(lambda m: " " * len(m[0]), text)
    for match in _WORD.finditer(visible):
        word = match[0].lower()
        if len(word) <= 1 or word in STOPWORDS:
            continue
        if word.endswith("ies"):
            word = word[:-3] + "y"
        elif word.endswith(("ses", "xes", "zes", "ches", "shes")):
            word = word[:-2]
        elif word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        yield word, match.start(), match.end()


def _tokens(text):
    return (word for word, _, _ in _word_spans(text))


def _clip_passage(text, size, query, inherited, lead):
    lines = text.splitlines()
    # Tables and fenced code keep their existing clipping rules.
    if any(FENCE.match(line) or ("|" in line and TABLE_RULE.fullmatch(line)) for line in lines):
        return _cut(text, size)

    label = ""
    if inherited and inherited not in lines and inherited not in lead.splitlines() and len(inherited) + 2 < size:
        label = inherited + "\n\n"
    prefix = _cut(text, size - len(label))
    wanted = list(_tokens(query))
    terms = set(wanted)
    phrase = " " + " ".join(wanted) + " "
    best = None
    for sentence in re.finditer(r"[^\s].*?(?:[.!?](?=\s|$)|(?=\n)|$)", text):
        if HEADING.match(sentence[0]):
            continue
        words = list(_word_spans(sentence[0]))
        matches = [(word, start, end) for word, start, end in words if word in terms]
        if not matches:
            continue
        normalized = " " + " ".join(word for word, _, _ in words) + " "
        distinct = len({word for word, _, _ in matches})
        score = (distinct, phrase in normalized)
        if best is None or score > best[0]:
            best = (score, sentence, matches)
    if best is None:
        return label + prefix if prefix else ""

    _, sentence, matches = best
    start, end = sentence.span()

    heading_start = before = 0
    heading = inherited
    for offset, _, is_heading in _lines(text):
        if offset >= start:
            break
        if is_heading:
            heading_start = offset
            heading = LINE.match(text, offset)[0]
            before = min(len(text), offset + len(heading) + 1)
    marker = "[…]"
    label = heading + "\n\n" if heading and heading not in lead.splitlines() else ""
    # Reserve both omission markers before selecting the body so the anchor survives rendering.
    room = size - len(label) - 2 * (len(marker) + 1)
    if room <= 0:
        return prefix
    if end - start > room:
        # An oversized sentence may have matches far apart. Choose the densest run of
        # query terms that fits, counting repeated words only once.
        left = 0
        counts = Counter()
        best_window = (0, 0)
        for right, (word, _, last) in enumerate(matches):
            counts[word] += 1
            while left <= right:
                first, word_start, _ = matches[left]
                if last - word_start <= room and counts[first] == 1:
                    break
                counts[first] -= 1
                if not counts[first]:
                    del counts[first]
                left += 1
            if left <= right:
                first_offset = matches[left][1]
                score = (len(counts), first_offset - last)
                if score > best_window:
                    best_window = score
                    start, end = sentence.start() + first_offset, sentence.start() + last
        if not best_window[0]:
            return prefix

    spare = room - (end - start)
    body_start = max(before, start - spare // 2)
    if body_start > before and not text[body_start - 1].isspace():
        remainder = re.match(r"\S+", text[body_start:start])
        if remainder:
            body_start += remainder.end()
    body_end = min(len(text), body_start + room)
    if body_end < len(text) and not text[body_end].isspace():
        while body_end > end and not text[body_end - 1].isspace():
            body_end -= 1
    body = text[body_start:body_end].strip()
    return label + " ".join(filter(None, (
        marker if text[:heading_start].strip() or text[before:body_start].strip() else "", body,
        marker if text[body_end:].strip() else "",
    )))


@dataclass
class Chunk:
    text: str
    headings: list[str]


def _chunks(text, limit, headings):
    sections = [0, *(pos for pos in headings if pos)] if len(headings) >= 3 else [0]
    for start, end in zip(sections, [*sections[1:], len(text)]):
        section = text[start:end].strip()
        if not section:
            continue
        if len(headings) >= 3 and len(section) <= max(2000, limit // 3):
            yield Chunk(section, [headings[start]] if start in headings else [])
            continue
        inherited = headings.get(start, "")[:INHERITED_CHARS] if len(headings) >= 3 else ""
        group = []
        length = 0
        for block in _blocks(section):
            if group and length + len(block) > CHUNK_SIZE:
                yield _group(group, inherited)
                group, length = [], 0
            group.append(block)
            length += len(block) + 2
        if group:
            yield _group(group, inherited)


def _group(blocks, inherited):
    text = "\n\n".join(blocks)
    titles = [LINE.match(text, pos)[0] for pos, _, heading in _lines(text) if heading]
    # One additional copy for visible headings, two for a heading on an earlier chunk.
    if inherited and inherited not in titles:
        titles.extend([inherited, inherited])
    return Chunk(text, titles)


def _rank(chunks, query):
    counts = [Counter(_tokens("\n".join([chunk.text, *chunk.headings]))) for chunk in chunks]
    lengths = [c.total() for c in counts]
    average = sum(lengths) / len(counts) if counts else 0
    scores = [0.0] * len(counts)
    for term in sorted(set(_tokens(query))):
        df = sum(term in c for c in counts)
        if df:
            idf = math.log1p((len(counts) - df + .5) / (df + .5))
            for i, c in enumerate(counts):
                tf = c[term]
                scores[i] += idf * tf * (K1 + 1) / (tf + K1 * (1 - B + B * lengths[i] / average))
    # Keep strong alternatives while leaving room unused when only weak matches remain.
    floor = max(scores, default=0) / 2
    return sorted((i for i, score in enumerate(scores) if score > 0 and score >= floor),
                  key=lambda i: (-scores[i], i))


def excerpt(markdown: str, query: str = "", max_chars: int | None = None, title: str = "") -> tuple[str, dict]:
    total = len(markdown)
    if max_chars is None or total <= max_chars:
        return markdown, {"mode": "full", "chars_total": total}
    limit = max(0, max_chars)
    fallback = {"mode": "head_tail", "chars_total": total}
    if not query.strip():
        return head_tail(markdown, limit), fallback
    headings = {}
    for pos, _, heading in _lines(markdown):
        if heading:
            headings[pos] = LINE.match(markdown, pos)[0].strip()
    chunks = list(_chunks(markdown, limit, headings))
    ranked = _rank(chunks, query)
    if not ranked:
        return head_tail(markdown, limit), {**fallback, "no_match": True}

    # The page's own H1 often sits inside its <title> ("json — Python 3.15 documentation").
    plain = lambda t: " ".join(re.sub(r"[`*_\\]", "", t).split()).casefold()
    first_heading = plain(next(iter(headings.values()), "").lstrip("#"))
    wanted = plain(title)
    title_line = "# " + title.strip() if wanted and not (first_heading and first_heading in wanted) else ""
    # The lead is the first paragraph; a page that opens with headings keeps them with it.
    lead_blocks = []
    for block in _blocks(chunks[0].text):
        lead_blocks.append(block)
        if not HEADING.match(block) or len(lead_blocks) == 3:
            break
    lead = "\n\n".join(lead_blocks)
    if len(lead) > limit // 4:
        prefix = lead[:limit // 4]
        sentences = list(re.finditer(r"[.!?](?=\s|$)", prefix))
        lead = prefix[:sentences[-1].end()] if sentences else _cut(lead, limit // 4)
    pieces = {0: lead}

    def omitted(previous, index):
        gap = index - previous - 1
        return f"[… {gap} section{'s' if gap != 1 else ''} omitted …]" if gap else ""

    def render():
        out, previous = [title_line], -1
        for index in [*sorted(pieces), len(chunks)]:
            out += [omitted(previous, index), pieces.get(index, "")]
            previous = index
        return "\n\n".join(filter(None, out))

    def cost(*parts):
        return sum(len(part) + 2 for part in parts if part)

    # What render() would give, followed as pieces come: `order` is the pieces' places, between the ends.
    order = [-1, 0, len(chunks)]
    size = cost(title_line, lead, omitted(0, len(chunks))) - 2
    kept = 0
    for i in ranked:
        part = chunks[i].text
        if i == 0 and part == lead:
            continue
        pieces[i] = part
        at = bisect_left(order, i)
        before, after = order[at - 1], order[at]
        grown = size + (cost(part) - cost(lead) if i == 0 else
                        cost(omitted(before, i), part, omitted(i, after)) - cost(omitted(before, after)))
        excess = grown - limit
        if excess <= 0:
            size = grown
            if i:
                order.insert(at, i)
            kept += 1
            continue
        if i == ranked[0]:
            heading = chunks[i].headings[0] if chunks[i].headings else ""
            if short := _clip_passage(part, len(part) - excess, query, heading, lead if i else ""):
                pieces[i] = short
                kept += 1
                break
        if i:
            del pieces[i]
        else:
            pieces[0] = lead
        if i == ranked[0]:
            break
    return render()[:limit], {"mode": "query", "chars_total": total,
                              "sections_total": len(chunks), "sections_kept": kept}
