"""Cookie banners, consent panels and stylesheets that a fetch can return instead of the page.

A consent manager (OneTrust, Cookiebot, Didomi...) puts its whole preference panel in the page, and
a renderer that gives up early (a client-side app such as Salesforce Lightning) leaves that panel
and the site's CSS as the only text. `strip` removes both from fetched markdown; `verdict` says
when nothing but them was there, so the fetch counts as failed and a rendering tool gets its turn."""
from __future__ import annotations

import re

# A selector list and one brace block (possessive: no backtracking, linear in the text); a block
# counts as a CSS rule when it holds a `property: value` declaration (_is_rule).
CSS_BLOCK = re.compile(r"[^{}\n;]{1,300}+\{[^{}]*+\}")
CSS_DECL = re.compile(r"[\w-]\s*:")
FENCE = re.compile(r"^ {0,3}(?:`{3,}|~{3,})", re.M)
# Consent managers' own markup and selectors.
CMP_NAME = re.compile(r"onetrust|optanon|ot-sdk|ot-pc|cookielaw\.org|cookiebot|didomi|truste|usercentrics|"
                      r"quantcast|iubenda|cookieyes|osano|termly|cc-window|cookie-?consent|consent-?banner", re.I)
# Lines a consent banner or preference panel starts with.
CONSENT_START = re.compile(
    r"we use cookies|this (?:web ?)?site uses cookies|we and our partners use|privacy preference center|"
    r"cookie (?:settings|preferences|consent|notice|policy)|manage (?:cookie|consent|privacy) (?:preferences|settings)|"
    r"your privacy choices|your privacy|by clicking .{0,40}accept", re.I)
# A consent panel's own buttons: a span needs two different ones (a cookie policy page has none).
CONSENT_BUTTON = re.compile(r"confirm my choices|allow all|accept all(?: cookies)?|reject all|"
                            r"save (?:my )?(?:settings|preferences|choices)|necessary cookies only|accept cookies|"
                            r"i accept|powered by (?:onetrust|cookiebot|didomi|usercentrics)", re.I)
# Lines a consent panel ends with (its buttons and the manager's credit).
CONSENT_END = re.compile(
    r"powered by (?:onetrust|cookiebot|didomi|usercentrics)|confirm my choices|allow all|accept all(?: cookies)?|"
    r"reject all|save (?:my )?(?:settings|preferences|choices)|cookies? details|cookie list|clear filters|"
    r"select all vendors|i accept|accept cookies|necessary cookies only", re.I)
COOKIE_LINE = re.compile(r"we use cookies|this (?:web ?)?site uses cookies", re.I)
# Words almost every line of a consent panel carries.
CONSENT_WORD = re.compile(r"cookie|consent|privacy|vendor|partner|preference|tracking|advertis|"
                          r"personal data|opt[- ]out|legitimate interest|leg\.interest|always active", re.I)
# A Salesforce Experience Cloud (Lightning/Aura) page whose components never rendered.
APP_SHELL = re.compile(r"sorry to interrupt\s+css error|^\s*loading\s*$(?:.|\n){0,400}^\s*article detail\s*$",
                       re.I | re.M)


def _words(text: str) -> int:
    """Readable characters: letters and digits, link targets and image URLs left out."""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\]\([^)]*\)", "]", text)
    text = re.sub(r"https?://\S+", " ", text)
    return len(re.findall(r"\w", text))


def _rules(text: str) -> list[re.Match]:
    return [m for m in CSS_BLOCK.finditer(text) if CSS_DECL.search(m.group(0))]


def _runs(text: str) -> list[tuple[int, int]]:
    """(start, end) of each run of three or more CSS rules separated only by whitespace."""
    runs, start, end, count = [], -1, -1, 0
    for m in _rules(text):
        if count and text[end:m.start()].strip() == "":
            end, count = m.end(), count + 1
            continue
        if count >= 3:
            runs.append((start, end))
        start, end, count = m.start(), m.end(), 1
    if count >= 3:
        runs.append((start, end))
    return runs


def _outside_fences(text: str) -> list[tuple[str, bool]]:
    """`text` cut into (piece, inside a fenced code block)."""
    pieces, inside, at = [], False, 0
    for m in FENCE.finditer(text):
        pieces.append((text[at:m.start()], inside))
        at, inside = m.start(), not inside
    pieces.append((text[at:], inside))
    return pieces


def strip_css(text: str, force: bool = False) -> str:
    """Drop runs of three or more CSS rules: those that name a consent manager, or (with `force`)
    all of them outside fenced code. A rule or two, and a CSS example in a code block, stay."""
    out = []
    for piece, fenced in _outside_fences(text):
        kept, at = [], 0
        for start, end in _runs(piece):
            run = piece[start:end]
            if CMP_NAME.search(run) or (force and not fenced):
                kept.append(piece[at:start] + "\n")
                at = end
        kept.append(piece[at:])
        out.append("".join(kept))
    return "".join(out)


def css_share(text: str) -> float:
    """The share of `text`'s characters that are CSS rules outside fenced code (a consent
    manager's CSS counts anywhere)."""
    if not text:
        return 0.0
    css = 0
    for piece, fenced in _outside_fences(text):
        css += sum(len(m.group(0)) for m in _rules(piece) if not fenced or CMP_NAME.search(m.group(0)))
    return css / len(text)


# How far a consent panel can reach, in lines, and how many candidate starts and ends are tried:
# the scan stays bounded whatever the page.
SPAN_LINES, SPAN_TRIES = 400, 40


def _consent_span(lines: list[str]) -> tuple[int, int] | None:
    """The first..last line of a consent panel: a span from a consent opener to a consent ending,
    at most SPAN_LINES long, whose lines are mostly consent text, with at least three consent
    markers and two different consent buttons. None otherwise."""
    word = [bool(CONSENT_WORD.search(line) or CONSENT_END.search(line)) for line in lines]
    text = [bool(re.search(r"\w", line)) for line in lines]
    marker = [bool(CONSENT_START.search(line) or CONSENT_END.search(line)) for line in lines]
    button = [(m.group(0).lower() if (m := CONSENT_BUTTON.search(line)) else "") for line in lines]
    starts = [i for i, line in enumerate(lines) if CONSENT_START.search(line)][:SPAN_TRIES]
    ends = [i for i, line in enumerate(lines) if CONSENT_END.search(line)]
    for start in starts:
        after = [e for e in ends if start <= e < start + SPAN_LINES][-SPAN_TRIES:]
        for end in reversed(after):
            rows = [i for i in range(start, end + 1) if text[i]]
            if not rows:
                continue
            dense = sum(word[i] for i in rows) / len(rows)
            markers = sum(marker[i] for i in rows)
            buttons = {button[i] for i in rows if button[i]}
            if dense >= 0.3 and markers >= 3 and len(buttons) >= 2:
                return start, end
    return None


def strip_consent(markdown: str) -> str:
    """Remove consent banners and preference panels (repeatedly: a page can carry a banner and a
    panel apart from each other)."""
    lines = markdown.splitlines()
    # Most pages have no consent opener: then no line needs a closer look.
    for _ in range(4 if CONSENT_START.search(markdown) else 0):
        span = _consent_span(lines)
        if span is None:
            break
        start, end = span
        # A trailing "Powered by ..." credit or logo line right after the span goes too.
        while end + 1 < len(lines) and (not lines[end + 1].strip() or CMP_NAME.search(lines[end + 1])):
            end += 1
        lines = lines[:start] + lines[end + 1:]
    out = "\n".join(lines)
    # Single-line cookie notices that sit alone ("We use cookies ... Accept").
    if COOKIE_LINE.search(out):
        out = re.sub(r"(?im)^[^\n]{0,80}(?:we use cookies|this (?:web ?)?site uses cookies)[^\n]{0,600}$\n?",
                     lambda m: "" if len(m.group(0)) < 700 and re.search(
                         r"\baccept|\bagree|\bconsent|got it|dismiss|reject all|cookie settings|manage preferences", m.group(0), re.I) else m.group(0), out)
    # A fence left holding nothing.
    out = re.sub(r"(?m)^```[^\n]*\n(?:[ \t]*\n)*```[ \t]*$\n?", "", out)
    return re.sub(r"\n{3,}", "\n\n", out).strip() + ("\n" if out.strip() else "")


# GitHub's page chrome: the session banners every page carries, and the per-comment controls a
# signed-out reader sees (a discussion's markdown opens with three banners).
GITHUB_SESSION = re.compile(
    r"(?:You (?:signed in with|signed out in|switched accounts on) another tab or window\. "
    r"\[?Reload\]?(?:\([^)]*\))? to refresh your session\.\s*)+(?:Dismiss alert)?[ \t]*")
GITHUB_CHROME = re.compile(r"(?m)^[ \t]*(?:You can\u2019t perform that action at this time\.|"
                           r"You can't perform that action at this time\.|Comment options|All reactions)[ \t]*$\n?")
GITHUB_VOTE = re.compile(r"(\d[\d,.]*[kK]?)?[ \t]*You must be logged in to vote[ \t]*")


def strip_github(markdown: str) -> str:
    if "refresh your session" not in markdown and "perform that action" not in markdown:
        return markdown
    out = GITHUB_SESSION.sub("", markdown)
    out = GITHUB_CHROME.sub("", out)
    return GITHUB_VOTE.sub(lambda m: f"{m.group(1)} votes" if m.group(1) else "", out)


def strip(markdown: str) -> str:
    """Fetched markdown without consent panels, consent-manager CSS (all CSS when the page is
    mostly CSS) and GitHub's session banners."""
    text = strip_consent(strip_css(strip_github(markdown), force=css_share(markdown) > 0.3))
    # Nothing removed: the page as it came, whitespace and all.
    return markdown if " ".join(text.split()) == " ".join(markdown.split()) else text


def verdict(text: str, status: int | str = "no status") -> str:
    """Why `text` is only boilerplate (a cookie banner, CSS, an app shell that never rendered),
    or "" when it carries content of its own."""
    total = _words(text)
    if not total:
        return ""
    cleaned = strip(text)
    left = _words(cleaned)
    if APP_SHELL.search(text) and left < 3000:
        return f"empty page ({status}: the app shell never rendered)"
    if left < 400 and left < total * 0.5:
        what = "CSS" if css_share(text) > 0.3 else "a cookie banner"
        return f"boilerplate page ({status}: {what}, {left} characters of content)"
    return ""
