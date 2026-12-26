"""Extract readable Markdown from a browser's HTML using the standard parser."""
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

VOID = set("area base br col embed hr img input link meta param source track wbr".split())
DROP = set("script style noscript svg template head iframe form button nav header footer aside dialog".split())
NO_TEXT = set("script style noscript svg template head iframe".split())
ROLES = set("navigation banner contentinfo complementary dialog search".split())
NOISE = set(("cookie consent gdpr banner newsletter subscribe related recommended share sharing social "
             "breadcrumb sidebar footer header navbar nav menu promo advert ad ads popup modal").split())
# Text the page's own markup keeps from its readers, a place to hide instructions for an agent. An
# opened-on-click panel (ARIA's tabpanel and region) is the page's content.
_ZERO = re.compile(r"(?:0+(?:\.0*)?|\.0+)(?:px|em|rem|pt|%)?")
PANELS = {"tabpanel", "region"}
BLOCK = set("article aside blockquote div dl footer form h1 h2 h3 h4 h5 h6 header main nav ol p pre section table ul".split())


# The share of the page's text a <main>/<article> must hold to be taken as the main content.
MAIN_SHARE = 0.3
# Deeper quotes and lists keep the marks of this depth.
MAX_QUOTES, MAX_INDENT = 8, 10
# A table's short rows are filled up to its widest while that takes at most this many cells for each real one.
MAX_FILL, FILL_FREE = 4, 1000


@dataclass
class Node:
    tag: str
    attrs: dict = field(default_factory=dict)
    children: list = field(default_factory=list)
    visible: bool = True
    mute: bool = False      # its own text is not drawn; what it holds may be
    holds_table: bool = False
    size: int = 0           # characters of its text that are not space, once _measure has run
    numeric: bool = True    # no text but digits and space


def _style(attrs) -> dict[str, str]:
    """An element's inline style; of two declarations the last holds, as in a browser."""
    out = {}
    for part in (attrs.get("style") or "").split(";"):
        name, _, value = part.partition(":")
        out[name.strip().lower()] = value.replace("!important", "").strip().lower()
    return out


def _muted(parent: bool, attrs, style: dict[str, str]) -> bool:
    """Whether text right inside is not drawn. Both of these pass down until something sets them again,
    which a class may do as well."""
    size, seen = style.get("font-size"), style.get("visibility")
    if size and _ZERO.fullmatch(size) or seen in ("hidden", "collapse"):
        return True
    return parent and not (size or seen or attrs.get("class") or attrs.get("id"))


class Tree(HTMLParser):
    """`everything`: also menus, footers and the like; still nothing hidden."""

    def __init__(self, everything: bool = False):
        super().__init__()
        self.everything = everything
        self.root = Node("")
        self.stack = [self.root]
        self.open: dict[str, list[int]] = {}        # tag -> its places in the stack
        self.candidates = []
        self.body = self.root

    def _nearest(self, tags) -> int:
        """The place of the innermost open element of these kinds, 0 for none."""
        return max((places[-1] for t in tags if (places := self.open.get(t))), default=0)

    def _close(self, place: int) -> None:
        while len(self.stack) > place:
            self.open[self.stack.pop().tag].pop()

    def handle_starttag(self, tag, attrs):
        # Close optional end tags within their own containing list or table.
        if tag in BLOCK or tag in {"li", "tr", "td", "th", "dd", "dt"}:
            targets, stops = {"p"}, BLOCK - {"p"}
            if tag == "li":
                targets, stops = {"li"}, {"ul", "ol"}
            elif tag in {"dt", "dd"}:
                targets, stops = {"dt", "dd"}, {"dl"}
            elif tag in {"tr", "td", "th"}:
                targets = {"tr"} if tag == "tr" else {"td", "th"}
                stops = {"table"} if tag == "tr" else {"tr", "table"}
            if (place := self._nearest(targets)) > self._nearest(stops):
                self._close(place)
        attrs = dict(attrs)
        node = Node(tag, attrs)
        role = (attrs.get("role") or "").lower()
        names = (attrs.get("id") or "") + " " + (attrs.get("class") or "")
        dropped = (tag in NO_TEXT or ("hidden" in attrs and role not in PANELS)
                   or (attrs.get("aria-hidden") or "").lower() == "true"
                   or not self.everything and (tag in DROP or role in ROLES
                                               or names != " " and NOISE.intersection(re.split(r"[\W_]+", names.lower()))))
        # Some sites hide the whole page until their script has run: never drop it for that.
        style = _style(attrs) if attrs.get("style") else {}
        if tag not in {"html", "body", "main", "article"} and role not in PANELS | {"main"}:
            dropped = dropped or style.get("display") == "none" or bool(_ZERO.fullmatch(style.get("opacity") or "1"))
            node.mute = _muted(self.stack[-1].mute, attrs, style)
        node.visible = self.stack[-1].visible and not dropped
        if node.visible:
            self.stack[-1].children.append(node)
            if tag == "body":
                self.body = node
            if tag == "table":
                for ancestor in reversed(self.stack):
                    if ancestor.holds_table:
                        break           # and so do all of its own
                    ancestor.holds_table = True
            if tag in {"main", "article"} or role == "main":
                self.candidates.append(node)
        if tag not in VOID:
            self.open.setdefault(tag, []).append(len(self.stack))
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if place := self._nearest((tag,)):
            self._close(place)

    def handle_data(self, data):
        if self.stack[-1].visible and not self.stack[-1].mute:
            self.stack[-1].children.append(data)


def _descendants(node):
    for child in node.children:
        if isinstance(child, Node):
            yield child
            yield from _descendants(child)


def _measure(node):
    """Fill in `size` and `numeric` for a node and all it holds, each text read once."""
    for child in node.children:
        if isinstance(child, Node):
            _measure(child)
            node.size += child.size
            node.numeric = node.numeric and child.numeric
        else:
            node.size += len("".join(child.split()))
            node.numeric = node.numeric and re.fullmatch(r"[\d\s]*", child) is not None


def _table_parts(node):
    """A table's own rows, and the tables that stand in it outside any row."""
    for child in node.children:
        if isinstance(child, Node):
            if child.tag in {"tr", "table"}:
                yield child
            else:
                yield from _table_parts(child)


def _table(rows):
    if not rows:
        return ""
    width = max(map(len, rows))
    fill = width * len(rows) <= FILL_FREE + MAX_FILL * sum(map(len, rows))
    lines = [row + [""] * (width - len(row)) if fill or not n else row for n, row in enumerate(rows)]
    lines.insert(1, ["---"] * width)
    return "\n\n" + "\n".join("| " + " | ".join(row) + " |" for row in lines) + "\n\n"


def _code_text(node):
    if isinstance(node, str):
        return node
    classes = (node.attrs.get("class") or "").split()
    if {"code-caption", "code-title"}.intersection(classes):
        return ""
    if {"lineno", "line-number", "line-numbers-rows"}.intersection(classes):
        if node.numeric:
            return ""
    if node.tag == "br":
        return "\n"
    return "".join(_code_text(child) for child in node.children)


def html_markdown(html: str, everything: bool = False) -> str:
    tree = Tree(everything)
    tree.feed(html.replace("\0", ""))
    tree.close()
    root = tree.body
    _measure(tree.root)
    mains = [n for n in tree.candidates if n.tag != "article" or n.attrs.get("role") == "main"]
    # Several <article>s and no <main>: a forum thread or a list of posts, so the whole body.
    if not everything and (mains or len(tree.candidates) == 1):
        # The candidate with the most text: on recipe and news pages the first <article> is often
        # a "related" card. One holding under MAIN_SHARE of the body's text is not the main part.
        best = max(mains or tree.candidates, key=lambda n: n.size)
        if best.size >= MAIN_SHARE * root.size:
            root = best
    verbatim = []

    def render(node, depth=0, quotes=0):
        if isinstance(node, str):
            return re.sub(r"\s+", " ", node)
        tag = node.tag
        if tag == "pre":
            lang = ""
            for element in (node, *_descendants(node)):
                match = re.search(r"(?:^|\s)language-([^\s]+)", element.attrs.get("class") or "")
                if match:
                    lang = match[1]
                    break
            code = _code_text(node)
            verbatim.append("```" + lang + "\n" + code + ("" if code.endswith("\n") else "\n") + "```")
            return f"\n\n\0{len(verbatim)-1}\0\n\n"
        if tag == "table":
            out, rows = [], []
            for part in _table_parts(node):
                cells = [part] if part.tag == "table" else [
                    c for c in part.children if isinstance(c, Node) and c.tag in {"td", "th"}]
                if part.tag == "table" or part.holds_table:
                    # A row laid out with tables of its own: what its cells hold, one after another.
                    out += [_table(rows), *("\n\n" + render(c, 0, quotes).strip() + "\n\n" for c in cells)]
                    rows = []
                elif cells:
                    rows.append([" ".join(render(c).split()).replace("|", r"\|") for c in cells])
            return "".join([*out, _table(rows)])
        if tag in {"ul", "ol"}:
            marker = "- " if tag == "ul" else "1. "
            items = ["  " * min(depth, MAX_INDENT) + marker + render(c, depth + 1, quotes).strip() for c in node.children
                     if isinstance(c, Node) and c.tag == "li"]
            return ("\n" if depth else "\n\n") + "\n".join(items) + ("\n" if depth else "\n\n")
        content = "".join(render(c, depth, quotes + (tag == "blockquote")) for c in node.children)
        value = content.strip()
        if tag == "br":
            return "\n"
        if re.fullmatch("h[1-6]", tag):
            return "\n\n" + "#" * int(tag[1]) + " " + value + "\n\n"
        if tag in BLOCK or tag == "body":
            if tag == "blockquote" and quotes < MAX_QUOTES:
                value = "\n".join("> " + line for line in value.splitlines())
            return "\n\n" + value + "\n\n"
        if tag in {"dt", "dd"}:
            return value + "\n"
        if tag == "a":
            href = (node.attrs.get("href") or "").strip()
            if value and href and not href.lower().startswith("javascript:"):
                return f"[{value}]({href})"
        wrappers = {"b": "**", "strong": "**", "i": "*", "em": "*", "code": "`"}
        if tag in wrappers and value:
            return wrappers[tag] + value + wrappers[tag]
        return content

    text = re.sub(r"(?<![^\S\n])[^\S\n]++(?=\n)", "", render(root))
    text = re.sub(r"(?<=\S) {2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return re.sub("\0([0-9]+)\0", lambda m: verbatim[int(m[1])], text)
