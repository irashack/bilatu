"""Conservative cleanup of site chrome in fetched Markdown."""
import re
from itertools import groupby

# Characters no reader sees: zero-width spaces, soft hyphens, direction overrides and Unicode tags
# (which can spell out hidden text). The zero-width joiners stay: Persian and emoji need them.
_INVISIBLE = re.compile("[\u00ad\u200b\u2060-\u2064\ufeff\u202a-\u202e\u2066-\u2069\U000e0000-\U000e007f]")
# Recognize inline destinations with escapes and parenthesized URL components.
_DEST = r"\((?:\\.|[^()\\\n]|\((?:\\.|[^()\\\n])*\))*\)"
_LINK = re.compile(r"(?<!!)\[([^\[\]\n]*)\]" + _DEST)
_IMAGE = re.compile(r"!\[([^\[\]\n]*)\]" + _DEST)
_BULLET = re.compile(r"^(?:[-+*]|\d+[.)])\s+")
_SKIP = re.compile(r"(?:skip to (?:main )?content|jump to content)", re.I)
_LABELS = ("remove ads|advertisement|ad|sponsored|newsletter sign up|sign up for our newsletter|"
           "share this article|share this|share|copy link|tweet|pin|print|save|rate|email|facebook|"
           "twitter|x|linkedin|whatsapp|reddit|pinterest")
_CHROME = re.compile(rf"(?:{_LABELS})(?:\s+(?:{_LABELS}))*", re.I)
_MULTI = re.compile(rf"(?:sources|{_LABELS})(?:\s+(?:sources|{_LABELS}))+", re.I)
_COPY = re.compile(r"\s*([\w+#.-]{1,20}\s*)?(copy|copy code|copy to clipboard|use with ai\s*copy)\s*", re.I)
_CODE_CAPTION = re.compile(r"\s*Language:\s*[\w+#.-]+\s+Filename(?::|\s)\s*[^\s`]+\s*", re.I)
_PROSE_LINE = re.compile(r"(?:\d+[.)]\s+)?(?:[A-Z][A-Za-z ]{1,25}: )?[A-Z][a-z][\w ,.'’!?-]*[.!?]")
_FENCE = re.compile(r"^ {0,3}(`{3,}(?!`)[^`\n]*|~{3,}[^\n]*)$")
_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*)|$)")
_RELATED = re.compile("related|related stories|related articles|more stories|more from|you may also like|"
                      "you'll also love|recommended|read more|read next|popular|trending|most read|"
                      "newsletter|sign up|follow us|share this", re.I)


def _skip(line):
    # Skip targets normally point into this page; main-content links can use full URLs.
    link = _LINK.fullmatch(line)
    if link:
        label = link[1].casefold()
        return _SKIP.fullmatch(label) and (label == "skip to main content" or "](#" in line)
    return _SKIP.fullmatch(line)


def _chrome(line):
    # Sources is a control only in a group of links.
    label = " ".join(_LINK.sub(r" \1 ", line).split())
    return _CHROME.fullmatch(label) or (
        len(_LINK.findall(line)) >= 2 and _MULTI.fullmatch(label)
    )


def _images(line):
    # Keep informative alt text and the original destination together.
    return _IMAGE.sub(lambda m: "" if m[1].strip().casefold() in {"", "image", "icon", "logo", "photo"}
                      else m[0], line)


def _lines(markdown):
    # Treat each fence as one opaque item after removing adjacent copy controls.
    lines = iter(markdown.splitlines(keepends=True))
    result = []
    for line in lines:
        opener = _FENCE.fullmatch(line.rstrip("\r\n"))
        if not opener:
            result.append(line)
            continue
        i = len(result) - 1
        while i >= 0 and not result[i].strip():
            i -= 1
        while i >= 0 and (not result[i].strip() or _COPY.fullmatch(result[i]) or _CODE_CAPTION.fullmatch(result[i])):
            if result[i].strip():
                del result[i]
            i -= 1
        marker = opener[1][0]
        size = len(opener[1]) - len(opener[1].lstrip(marker))
        close = re.compile(rf" {{0,3}}{marker}{{{size},}}[ \t]*")
        block = [line]
        closed = False
        for body in lines:
            if len(block) == 1 and (_COPY.fullmatch(body) or _CODE_CAPTION.fullmatch(body)):
                continue
            block.append(body)
            if close.fullmatch(body.rstrip("\r\n")):
                closed = True
                break
        # Explicit language labels and incomplete fences keep their verbatim body.
        content = [body.rstrip("\r\n") for body in block[1:-1] if body.strip()]
        if (closed and not opener[1].lstrip(marker).strip() and content
                and all(_PROSE_LINE.fullmatch(line) and len(line.split()) >= 7 for line in content)):
            result.extend(block[1:-1])
        else:
            result.append("".join(block))
    return result


def _farm_line(line):
    label = _BULLET.sub("", line.strip())
    if "\n" in label or label.startswith(">"):
        return False
    links = list(_LINK.finditer(label))
    if len(links) != 1:
        return False
    outside = label[:links[0].start()] + label[links[0].end():]
    return "|" not in outside and len(re.findall(r"\w", outside)) <= 3


def _farms(lines):
    # Measure both ends of the entire run against the same document.
    size = sum(map(len, lines))
    offset = 0
    result = []
    for candidate, group in groupby(lines, _farm_line):
        run = list(group)
        end = offset + sum(map(len, run))
        last_char = end - (len(run[-1]) - len(run[-1].rstrip("\r\n")))
        at_edge = 5 * last_char <= size or 10 * offset >= 7 * size
        if not (candidate and len(run) >= 10 and at_edge):
            result.extend(run)
        offset = end
    return result


def _short_item(line):
    if "\n" in line.rstrip("\r\n") or _FENCE.fullmatch(line.rstrip("\r\n")):
        return False
    item = _BULLET.sub("", line.strip())
    rest = _LINK.sub("", _IMAGE.sub("", item))
    if "|" in rest or item.startswith(">"):
        return False
    visible = _LINK.sub(r" \1 ", _IMAGE.sub(r" \1 ", item))
    return not rest.strip() or len(visible.split()) <= 3


def _sections(lines):
    # Work backwards so removing an empty child can expose an empty parent.
    result = []
    for line in reversed(lines):
        heading = _HEADING.fullmatch(line.rstrip("\r\n"))
        if heading:
            level = len(heading[1])
            related = _RELATED.fullmatch(re.sub(r"(?<!\s)\s++#+$", "", heading[2] or "").strip())
            count = 0
            removable = True
            for body in reversed(result):
                other = _HEADING.fullmatch(body.rstrip("\r\n"))
                if other and len(other[1]) <= level:
                    break
                if body.strip() and (not related or not _short_item(body)):
                    removable = False
                    break
                count += 1
            if removable:
                if count:
                    del result[-count:]
                continue
        result.append(line)
    return result[::-1]


def _duplicates(lines):
    # Only blank lines may intervene between identical headings.
    previous = None
    for line in lines:
        if line.strip():
            heading = line.rstrip("\r\n")
            if heading == previous:
                continue
            previous = heading if _HEADING.fullmatch(heading) else None
        yield line


def _spacing(lines):
    # Blank lines within opaque fence items never enter a whitespace group.
    result = []
    for blank, group in groupby(lines, lambda line: not line.strip()):
        run = list(group)
        result.extend(["\n"] if blank and len(run) >= 3 else run)
    while result and not result[-1].strip():
        result.pop()
    if result and not _FENCE.fullmatch(result[-1].splitlines()[0]):
        result[-1] = result[-1].rstrip()
    elif result:
        fence = result[-1].splitlines()
        marker = re.match(r" {0,3}(`+|~+)", fence[0])[1]
        if len(fence) > 1 and re.fullmatch(rf" {{0,3}}{marker[0]}{{{len(marker)},}}[ \t]*", fence[-1]):
            result[-1] = result[-1].rstrip()
    return "".join(result).lstrip()


# Each pass can uncover something for the next; ordinary pages settle in two or three.
MAX_PASSES = 8


def tidy(markdown: str) -> str:
    """Remove recognizable page chrome, including sections emptied by earlier rules."""
    markdown = _INVISIBLE.sub("", markdown)
    for _ in range(MAX_PASSES):
        lines = []
        for line in _farms(_lines(markdown)):
            if not _FENCE.fullmatch(line.splitlines()[0]):
                line = _images(line)
                label = _BULLET.sub("", line.strip())
                if _skip(label) or _chrome(label):
                    continue
            lines.append(line)
        cleaned = _spacing(_sections(list(_duplicates(lines))))
        if cleaned == markdown:
            break
        markdown = cleaned
    return markdown
