"""Cookie banners, consent panels and stylesheets that a fetch can return instead of the page.

A consent manager (OneTrust, Cookiebot, Didomi...) puts its whole preference panel in the page, and
a renderer that gives up early (a client-side app such as Salesforce Lightning) leaves that panel
and the site's CSS as the only text. `strip` removes both from fetched markdown; `verdict` says
when nothing but them was there, so the fetch counts as failed and a rendering tool gets its turn."""
from __future__ import annotations

import re

# One CSS rule: a selector list, then a declaration block with at least one `property: value`.
CSS_RULE = re.compile(r"[^{}\n;]{1,300}\{[^{}]*?[\w-]+\s*:[^{}]*\}")
# Consent managers' own markup and selectors.
CMP_NAME = re.compile(r"onetrust|optanon|ot-sdk|ot-pc|cookielaw\.org|cookiebot|didomi|truste|usercentrics|"
                      r"quantcast|iubenda|cookieyes|osano|termly|cc-window|cookie-?consent|consent-?banner", re.I)
# Lines a consent banner or preference panel starts with.
CONSENT_START = re.compile(
    r"we use cookies|this (?:web ?)?site uses cookies|we and our partners use|privacy preference center|"
    r"cookie (?:settings|preferences|consent|notice|policy)|manage (?:cookie|consent|privacy) (?:preferences|settings)|"
    r"your privacy choices|your privacy|by clicking .{0,40}accept", re.I)
# Lines a consent panel ends with (its buttons and the manager's credit).
CONSENT_END = re.compile(
    r"powered by (?:onetrust|cookiebot|didomi|usercentrics)|confirm my choices|allow all|accept all(?: cookies)?|"
    r"reject all|save (?:my )?(?:settings|preferences|choices)|cookies? details|cookie list|clear filters|"
    r"select all vendors|i accept|accept cookies|necessary cookies only", re.I)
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


def strip_css(text: str, force: bool = False) -> str:
    """Drop runs of CSS rules: those that name a consent manager, or (with `force`) all of them.
    A short run (one rule in a code example) is kept."""
    def drop(m: re.Match) -> str:
        run = m.group(0)
        if len(CSS_RULE.findall(run)) < 3:
            return run
        return "\n" if force or CMP_NAME.search(run) else run
    return re.sub(r"(?:" + CSS_RULE.pattern + r"\s*){3,}", drop, text)


def css_share(text: str) -> float:
    """The share of `text`'s characters that are CSS rules."""
    if not text:
        return 0.0
    return sum(len(m.group(0)) for m in CSS_RULE.finditer(text)) / len(text)


def _consent_span(lines: list[str]) -> tuple[int, int] | None:
    """The first..last line of a consent panel, when the lines between are mostly consent text and
    there are at least three consent markers; None otherwise."""
    starts = [i for i, line in enumerate(lines) if CONSENT_START.search(line)]
    ends = [i for i, line in enumerate(lines) if CONSENT_END.search(line)]
    if not starts or not ends:
        return None
    for start in starts:
        after = [e for e in ends if e >= start]
        if not after:
            continue
        # The furthest end whose span stays consent-dense.
        for end in reversed(after):
            body = [line for line in lines[start:end + 1] if re.search(r"\w", line)]
            if not body:
                continue
            dense = sum(1 for line in body if CONSENT_WORD.search(line) or CONSENT_END.search(line)) / len(body)
            markers = sum(1 for line in body if CONSENT_START.search(line) or CONSENT_END.search(line))
            if dense >= 0.3 and markers >= 3:
                return start, end
    return None


def strip_consent(markdown: str) -> str:
    """Remove consent banners and preference panels (repeatedly: a page can carry a banner and a
    panel apart from each other)."""
    lines = markdown.splitlines()
    for _ in range(4):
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
    out = re.sub(r"(?im)^[^\n]{0,80}(?:we use cookies|this (?:web ?)?site uses cookies)[^\n]{0,600}$\n?",
                 lambda m: "" if len(m.group(0)) < 700 and re.search(
                     r"accept|consent|settings|preferences|policy|learn more", m.group(0), re.I) else m.group(0), out)
    # A fence left holding nothing.
    out = re.sub(r"(?m)^```[^\n]*\n(?:\s*\n)*```\s*$\n?", "", out)
    return re.sub(r"\n{3,}", "\n\n", out).strip() + ("\n" if out.strip() else "")


def strip(markdown: str) -> str:
    """Fetched markdown without consent panels and consent-manager CSS (all CSS when the page is
    mostly CSS)."""
    text = strip_consent(strip_css(markdown, force=css_share(markdown) > 0.3))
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
    if left < 1500 and left < total * 0.5:
        what = "CSS" if css_share(text) > 0.3 else "a cookie banner"
        return f"boilerplate page ({status}: {what}, {left} characters of content)"
    return ""
