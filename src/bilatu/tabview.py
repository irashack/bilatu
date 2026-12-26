"""What an agent sees of a browser tab: element refs that stay put, and only what an action changed.

camofox-browser numbers the refs of every snapshot from e1, so one element more near the top of a page
renames every ref below it. Here the lines of a new snapshot are matched with the last one's, and an
element that is still there keeps the ref it was shown with. `refs` translates that ref to the browser's
own. So an answer can leave the unchanged lines out, and the refs an agent already holds go on naming
the same elements.

A ref must not pass to another element: a click would then hit the wrong one. Snapshots do not say which
element a line is, so it is told by what is around it: the whole list item, table row or dialog it is in,
or else the nearest lines of content above and below. When that reads differently, or fits more than one
element, the element gets a new ref and the old one is refused. No ref is given out twice in a tab.

Snapshots are written by the page: nothing here trusts more than the shape of a line."""
from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from urllib.parse import urlsplit

# A line as camofox-browser annotates it: `- link "Home" [e14]:`. A ref anywhere else is page text. A quote
# in a name is escaped, and camofox-browser then puts the ref after that first quote, inside the name.
_ROLES = ("button|link|textbox|checkbox|radio|menuitem|tab|searchbox|slider|spinbutton|switch|combobox|listbox|"
          "option|select|dialog|alertdialog|gridcell|treeitem")
_REF_LINE = re.compile(rf'^(\s*-\s+(?:{_ROLES})(?:\s+"[^"]*")?) \[(e\d+)\](.*)$', re.I)
_WHOLE_NAME = re.compile(r'^(\s*-\s+\w+\s+"(?:[^"\\]|\\.)*")(.*)$')
# What an element belongs to: when one of these reads differently, so does what its buttons act on.
_RECORD = re.compile(r"\s*-\s+(listitem|row|article|dialog|alertdialog)\b")
RECORD_MAX = 60            # a longer one is a part of the page (an article around it all), not a record
# Lines that tell what is there, unlike a bare container or a control such as "Delete".
_CONTENT = re.compile(r"\s*-\s+(?!(?:button|checkbox|radio|switch|combobox|listbox|slider|spinbutton|textbox|searchbox|"
                      r"tab|menuitem|option)\b)[\w/]+(?:\s+\"|:\s*\S)")
CONTENT_NEAR = 4           # such lines above and below that place an element outside of a record
# Changes longer than this share of the snapshot say less than the snapshot itself.
MAX_CHANGE_SHARE = 0.6
# So do more changed lines than this, and comparing them line by line takes seconds.
MAX_CHANGED_LINES = 400
COMPARED = 200             # lines compared one by one between two that are lined up
REMOVED_SHOWN = 6          # removed lines quoted per change; the rest are counted
MAX_MATCHES = 20           # matches `find` returns
FOLLOWING = 3              # lines below a match that belong to it


@dataclass
class Tab:
    url: str
    heads: list[str]                         # each line up to its ref, or the whole line without one
    tails: list[str]                         # what follows the ref (a state, a value)
    names: list[str]                         # each line's ref as the agent knows it, or ""
    refs: dict[str, str]                     # that ref -> camofox-browser's
    next: int                                # the number the next new ref gets
    whole: bool                              # every part of the snapshot was read
    shown: list[str] = field(default_factory=list)   # `lines` as the agent last saw them
    title: str = ""
    # ref -> where its line starts in the snapshot, and where what places it starts and ends
    spans: dict[str, tuple[int, int, int]] = field(default_factory=dict)
    windows: list[tuple[int, int]] = field(default_factory=list)    # see Camofox.whole_snapshot

    def __post_init__(self):
        self.lines = [f"{head} [{name}]{tail}" if name else head
                      for head, name, tail in zip(self.heads, self.names, self.tails)]

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    def windows_of(self, name: str) -> list[tuple[int, int]]:
        """The windows that a ref and what places it were read in, when the snapshot came in several.
        The one its line ends in comes last: that one names the browser's refs."""
        if len(self.windows) < 2 or name not in self.spans:
            return []
        line, start, end = self.spans[name]
        window = lambda at: bisect_right(self.windows, at, key=lambda w: w[0]) - 1
        number = self.names.index(name)
        own = window(line + len(self.heads[number]) + len(name))
        around = range(window(min(line, start)), max(own, window(end)) + 1)
        return [self.windows[n] for n in around if n != own] + [self.windows[own]]

    def size(self) -> int:
        """Bytes kept, about: the lines, their parts, and the lines last shown when they are others."""
        lines = self.lines if self.shown is self.lines else [*self.lines, *self.shown]
        return 2 * sum(map(len, self.lines)) + sum(map(len, lines)) + 300 * len(lines)


def _page(url: str) -> tuple:
    """The page a URL names: a new query string or fragment (a filter, page 2) is the same page."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return (url,)
    return parts.scheme, parts.netloc, parts.path


def _pairs(old: list, new: list) -> list[tuple[int, int]]:
    """Which old line each new line is, in order, for the lines in both. The page chooses the lines, so
    this stays near linear: lines found once on both sides are lined up first, and only the short
    stretches between them are compared line by line."""
    out: list[tuple[int, int]] = []

    def gap(a: int, a_end: int, b: int, b_end: int) -> None:
        while a < a_end and b < b_end and old[a] == new[b]:
            out.append((a, b))
            a, b = a + 1, b + 1
        after = []
        while a < a_end and b < b_end and old[a_end - 1] == new[b_end - 1]:
            a_end, b_end = a_end - 1, b_end - 1
            after.append((a_end, b_end))
        if a < a_end and b < b_end and max(a_end - a, b_end - b) <= COMPARED:
            for x, y, size in SequenceMatcher(None, old[a:a_end], new[b:b_end], False).get_matching_blocks():
                out.extend((a + x + k, b + y + k) for k in range(size))
        out.extend(reversed(after))

    olds, news = Counter(old), Counter(new)
    where = {line: j for j, line in enumerate(new) if news[line] == 1}
    once = [(i, where[line]) for i, line in enumerate(old) if olds[line] == 1 and line in where]
    # The longest run of them that is in the same order on both sides.
    ends: list[int] = []
    last: list[int] = []
    before = [-1] * len(once)
    for n, (_, j) in enumerate(once):
        k = bisect_left(ends, j)
        ends[k:k + 1], last[k:k + 1] = [j], [n]
        before[n] = last[k - 1] if k else -1
    run, n = [], last[-1] if last else -1
    while n >= 0:
        run.append(once[n])
        n = before[n]
    a = b = 0
    for i, j in [*reversed(run), (len(old), len(new))]:
        gap(a, i, b, j)
        if i < len(old):
            out.append((i, j))
        a, b = i + 1, j + 1
    return out


def _places(heads: list[str], tails: list[str], refs: list[str]) -> list[tuple | None]:
    """For each line with a ref, (what places it, the first and the last line of that): the largest
    record it is in, by its text and the line's number in it, or the content lines around it. The values
    in a dialog's fields are no part of it, so typing into one does not rename its buttons; in a list or
    a table they may be all that differs."""
    out: list[tuple | None] = [None] * len(heads)
    ends, stack = {}, []                # records: first line -> the line after its last
    for i, line in enumerate([*heads, "- end"]):
        if not line.strip():
            continue
        while stack and _indent(line) <= stack[-1][1]:
            ends[stack.pop()[0]] = i
        if _RECORD.match(line):
            stack.append((i, _indent(line)))
    done = 0
    for start in sorted(ends):
        end = ends[start]
        if start < done or end - start > RECORD_MAX:
            continue
        done = end
        values = not _RECORD.match(heads[start])[1].endswith("dialog")
        mark = hash(tuple(heads[k].strip() + (tails[k] if values else "") for k in range(start, end)))
        for k in range(start, end):
            if refs[k]:
                out[k] = (mark, k - start), start, end - 1
    # Those in a record count too: a button beside a card acts on what the card says.
    content = [i for i, line in enumerate(heads) if _CONTENT.match(line)]
    marks = [hash(heads[i].strip()) for i in content]
    for i, ref in enumerate(refs):
        if ref and out[i] is None:
            at = bisect_left(content, i)
            after = at + (at < len(content) and content[at] == i)
            low, high = max(0, at - CONTENT_NEAR), min(len(content), after + CONTENT_NEAR)
            out[i] = ((tuple(marks[low:at]), tuple(marks[after:high])),
                      content[low] if low < at else i, content[high - 1] if after < high else i)
    return out


def _parse(snapshot: str) -> tuple[list[str], list[str], list[str], list[int]]:
    """Each line's text up to its ref, what follows, camofox-browser's ref or "", and where the line starts."""
    heads, tails, refs, at = [], [], [], []
    broken, start = [], 0
    for line in snapshot.split("\n"):
        m = _REF_LINE.match(line)
        head, ref, tail = m.groups() if m else (line, "", "")
        at.append(start)
        if ref and head.endswith('\\"') and (name := _WHOLE_NAME.match(head + tail)):
            head, tail = name.groups()
            broken.append((len(heads), line))
        heads.append(head)
        tails.append(tail)
        refs.append(ref)
        start += len(line) + 1
    count = Counter(filter(None, refs))
    for i, line in broken:
        if count[refs[i]] > 1:      # each ref is given once: this one is part of a name the page chose
            heads[i], tails[i], refs[i] = line, "", ""
    return heads, tails, refs, at


def observe(last: Tab | None, snapshot: str, url: str, whole: bool = True, first: int = 1) -> Tab:
    """The tab after a new snapshot. On another page every element gets a new ref and nothing counts
    as shown. `first` is the first ref's number in a tab not seen before."""
    heads, tails, theirs, at = _parse(snapshot)
    places = _places(heads, tails, theirs)
    names, following = [""] * len(heads), last.next if last else first
    same = last is not None and _page(last.url) == _page(url)
    if same:
        # Elements nobody can tell apart keep their refs only while the page's text stays as it was.
        still = heads == last.heads and [bool(r) for r in theirs] == [bool(n) for n in last.names]
        if still and not any(_RECORD.match(h) for h in heads):
            names = list(last.names)
        else:
            keys = [[(head, place and place[0]) for head, place in zip(hs, ps)]
                    for hs, ps in ((last.heads, _places(last.heads, last.tails, last.names)), (heads, places))]
            held: dict[tuple, list[str]] = {}
            for key, name in zip(keys[0], last.names):
                if name:
                    held.setdefault(key, []).append(name)
            count = Counter(key for key, ref in zip(keys[1], theirs) if ref)
            taken: Counter = Counter()
            for j, key in enumerate(keys[1]):
                n = len(held.get(key, ()))
                if theirs[j] and n == count[key] and (n == 1 or still):
                    names[j] = held[key][taken[key]]
                    taken[key] += 1
    for j, ref in enumerate(theirs):
        if ref and not names[j]:
            names[j], following = f"e{following}", following + 1
    refs = {name: ref for name, ref in zip(names, theirs) if name}
    ends = [*at[1:], len(snapshot)]
    spans = {name: (at[i], at[place[1]], ends[place[2]])
             for i, (name, place) in enumerate(zip(names, places)) if name}
    return Tab(url, heads, tails, names, refs, following, whole, last.shown if same else [], spans=spans)


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _parents(lines: list[str], at: int, indent: int) -> list[int]:
    """The lines above `at` that hold a line of this indent, outermost first."""
    found = []
    for i in range(at - 1, -1, -1):
        if indent == 0:
            break
        if lines[i].strip() and _indent(lines[i]) < indent:
            found.append(i)
            indent = _indent(lines[i])
    return found[::-1]


def changes(tab: Tab) -> str | None:
    """What changed since the agent last saw this tab, as `+` and `-` lines under the lines that hold
    them; "" when nothing did. None when the whole snapshot is the better answer. An element with a new
    ref is a change, also when it reads the same."""
    if not tab.shown or not tab.whole:      # what was not read is not gone
        return None
    lines, shown = tab.lines, tab.shown
    if shown == lines:
        return ""
    was, now = Counter(shown), Counter(lines)
    if max((now - was).total(), (was - now).total()) > MAX_CHANGED_LINES:
        return None
    parent, open_lines = [-1] * len(lines), []      # each line's holder
    for k, line in enumerate(lines):
        while open_lines and line.strip() and _indent(lines[open_lines[-1]]) >= _indent(line):
            open_lines.pop()
        parent[k] = open_lines[-1] if open_lines else -1
        if line.strip():
            open_lines.append(k)
    out: list[str] = []
    printed: set[int] = set()
    i = j = 0
    for a, b in [*_pairs(shown, lines), (len(shown), len(lines))]:
        if a > i or b > j:
            first = lines[j] if b > j else shown[i]
            holder, holders = j - 1, []
            while holder >= 0 and holder not in printed:
                if lines[holder].strip() and _indent(lines[holder]) < _indent(first):
                    printed.add(holder)
                    holders.append("  " + lines[holder])
                holder = parent[holder]
            out.extend(reversed(holders))
            removed = [line for line in shown[i:a] if line.strip()]
            out.extend("- " + line for line in removed[:REMOVED_SHOWN])
            if len(removed) > REMOVED_SHOWN:
                out.append(f"- [{len(removed) - REMOVED_SHOWN} more lines removed]")
            out.extend("+ " + line for line in lines[j:b] if line.strip())
            printed.update(range(j, b))
        i, j = a + 1, b + 1
        if len(out) > 3 * MAX_CHANGED_LINES:
            return None
    text = "\n".join(out)
    return text if len(text) <= MAX_CHANGE_SHARE * len(tab.text) else None


def find(lines: list[str], wanted: str) -> tuple[str, int]:
    """The lines holding `wanted` (any case), each under the lines that hold it and with the first few
    lines it holds, and how many lines matched in all."""
    needle = " ".join(wanted.split()).casefold()
    hits = [i for i, line in enumerate(lines) if needle in " ".join(line.split()).casefold()]
    keep: set[int] = set()
    for i in hits[:MAX_MATCHES]:
        keep.update(_parents(lines, i, _indent(lines[i])))
        keep.add(i)
        for k in range(i + 1, min(len(lines), i + 1 + FOLLOWING)):
            if _indent(lines[k]) <= _indent(lines[i]):
                break
            keep.add(k)
    out, last = [], -1
    for i in sorted(keep):
        if i > last + 1:
            out.append(" " * _indent(lines[i]) + "…")
        out.append(lines[i])
        last = i
    return "\n".join(out), len(hits)
