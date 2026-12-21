"""Configuration: one TOML file (BILATU_CONFIG), secrets only by file path."""
from __future__ import annotations

import hashlib
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, urlunsplit


@dataclass(frozen=True)
class Lane:
    """One way out to the internet: a crw and/or a trawl whose traffic leaves through one exit.
    Lanes are tried in the order they are listed.

    A lane can also be an HTTP or SOCKS proxy (`proxy`), such as a Molebridge proxy, gluetun's
    HTTP proxy or any other: trawl is handed it per request. With a Molebridge proxy, `location`
    picks where the connection leaves (`se`, `se-got`, `any`) and `session_per_site` keeps one
    server per site (the username `<location>.s_<hash of the site>`). The lane's crw, if any, is
    one whose own configuration sends it through the same proxy: crw refuses a private proxy
    handed to it per request."""

    name: str
    crw: str | None = None
    trawl: str | None = None
    # The proxy, without a password: socks5h://host:1080 (names resolve at the far end) or
    # http://host:8888. A user name in the URL is kept as it is.
    proxy: str | None = None
    # A file holding the proxy's password (Molebridge: secrets/proxy/password).
    proxy_password_file: str | None = None
    # Molebridge proxy username: where the connection leaves. Unset with a password: "any".
    location: str | None = None
    session_per_site: bool = False
    # Older form: a file holding the whole proxy URL, password included.
    trawl_proxy_file: str | None = None
    # Whether this lane's crw has a full browser (Config.render_renderer) to retry a page that came
    # back as an unrendered app shell, a cookie banner or CSS. Off for a crw with HTTP tiers only.
    render: bool = True
    crw_key_file: str | None = None
    trawl_key_file: str | None = None

    def __post_init__(self):
        if not self.crw and not self.trawl:
            raise ValueError(f"bilatu: lane {self.name!r} names neither crw nor trawl")
        if self.proxy and self.trawl_proxy_file:
            raise ValueError(f"bilatu: lane {self.name!r} sets both proxy and trawl_proxy_file")
        if self.proxy:
            parts = urlsplit(self.proxy)
            if parts.scheme not in ("http", "https", "socks5", "socks5h") or not parts.hostname:
                raise ValueError(f"bilatu: lane {self.name!r}: proxy must be an http(s):// or socks5(h):// URL with a host")
            if parts.password:
                raise ValueError(f"bilatu: lane {self.name!r}: put the proxy's password in proxy_password_file, not the URL")
        if self.location and not re.fullmatch(r"[a-z0-9_-]{1,63}", self.location):
            raise ValueError(f"bilatu: lane {self.name!r}: location is 1-63 of a-z, 0-9, _ and -")

    def backend_key(self, tool: str) -> str | None:
        path = self.crw_key_file if tool == "crw" else self.trawl_key_file
        if path is None:
            return None
        value = read_secret(path, f"{tool}_key_file")
        if not value.isascii() or not value.isprintable() or " " in value:
            raise ValueError(f"bilatu: invalid {tool} bearer key")
        return value

    def trawl_proxy(self, site: str = "") -> str | None:
        """The proxy URL trawl is handed for one request to `site`, credentials included.

        trawl can't log in to a SOCKS proxy, so a SOCKS proxy with credentials is handed to it in
        its HTTP CONNECT form at the same address (http://); a Molebridge proxy serves both on one
        port. A SOCKS-only proxy that wants a password needs an HTTP proxy for trawl instead."""
        if self.trawl_proxy_file:
            # Never None here: that would send the request without the lane's proxy.
            return read_secret(self.trawl_proxy_file, f"lane {self.name!r} trawl_proxy_file")
        if not self.proxy:
            return None
        parts = urlsplit(self.proxy)
        password = (read_secret(self.proxy_password_file, f"lane {self.name!r} proxy_password_file")
                    if self.proxy_password_file else "")
        user = unquote(parts.username) if parts.username else ""
        if not user and (self.location or self.session_per_site or password):
            user = self.location or "any"
            if self.session_per_site and site:
                user += ".s_" + hashlib.sha256(site.encode()).hexdigest()[:12]
        if not user and not password:
            return self.proxy
        auth = quote(user, safe="") + (":" + quote(password, safe="") if password else "")
        host = parts.netloc.rsplit("@", 1)[-1]
        scheme = "http" if parts.scheme.startswith("socks") else parts.scheme
        return urlunsplit((scheme, f"{auth}@{host}", parts.path, "", ""))


@dataclass(frozen=True)
class Config:
    lanes: tuple[Lane, ...]
    degoog: str | None = None
    # A SearXNG (or Degoog in its SearXNG mode) JSON search API. With degoog set too, it is the
    # fallback when Degoog fails or finds nothing.
    searxng: str | None = None
    # The lane search, tried after degoog and searxng (or alone when neither is set): these
    # engines' own results pages, read through the lanes and parsed ("duckduckgo", "yahoo").
    # Free, no API key. Empty: off.
    lane_search: tuple[str, ...] = ("duckduckgo", "yahoo")
    # Seconds one engine's results page may take, lanes and pacing included. Within it, a lane's
    # step leaves time for the next lane rather than taking it all.
    lane_search_timeout: float = 25.0
    # Seconds one search may take in all, across Degoog, SearXNG and the lane search. A backend
    # with another after it gets at most half of what is left, so the fallback always gets a turn.
    search_deadline: float = 60.0
    search_strategy: str = "fallback"
    adaptive_lanes: bool = True
    research_deadline: float = 55.0
    research_search_grace: float = 0.75
    research_hedge_delay: float = 2.0
    # Exact hostnames where crw's Markdown omits original table cells or code markup.
    source_html_hosts: tuple[str, ...] = ()
    camofox: str | None = None
    # A file holding camofox-browser's API key (its CAMOFOX_API_KEY), sent as a Bearer token.
    camofox_key_file: str | None = None
    # Seconds between two requests to one site, across all lanes and callers.
    per_domain_interval: float = 2.0
    fetch_cache_ttl: float = 900.0
    # Seconds one fetch may take in all, waiting for its turn at the site included. When it runs
    # out, the ladder stops and the answer is a refusal whose `tried` says so.
    fetch_deadline: float = 90.0
    # The order tools are tried in. "crw-first": every lane's crw (fast, light) before any
    # trawl (slow, a browser), so a slow trawl can't keep the other lanes from their turn.
    # "lane-first": crw then trawl on one lane before the next lane.
    ladder: str = "crw-first"
    # Seconds one step may take before the next step gets its turn (within fetch_deadline).
    crw_timeout: float = 40.0
    trawl_timeout: float = 45.0
    search_cache_ttl: float = 600.0
    # Where Firecrawl change tracking keeps each tracked page's last snapshot (empty: a
    # "changes" directory beside state_file, or memory only without one).
    changes_dir: str | None = None
    cache_entries: int = 2000
    # The page cache's budget: at most this many bytes of page text in all (HTML and markdown
    # both count), and no page bigger than cache_max_page_bytes is kept.
    cache_max_bytes: int = 128 * 1024 * 1024
    cache_max_page_bytes: int = 4 * 1024 * 1024
    # Where the per-domain lane memory survives restarts (empty: memory only).
    state_file: str | None = None
    # name:token lines; unset means no authentication (a local, single-user run).
    tokens_file: str | None = None
    # Refuse URLs that resolve to private, loopback or link-local addresses.
    allow_private_targets: bool = False
    max_chars: int = 60000
    # A page with fewer readable characters than this is empty, whatever its status said.
    min_content_chars: int = 64
    # The local reranker (bilatu[rerank], a cross-encoder model directory). Off: the search
    # backend's order. On but missing, slow or failing: the backend's order too.
    rerank: bool = False
    rerank_model: str = "/opt/bilatu/models/ms-marco-MiniLM-L6-v2"
    rerank_timeout: float = 3.0
    # How many search results the reranker sees; the best `limit` of them are returned.
    rerank_candidates: int = 20
    # A page that comes back as an app shell, a cookie banner or CSS is retried once on the lane's
    # crw pinned to this renderer, waiting render_wait_ms after load for client-side content; when
    # every step fails that way and camofox is set, Bilatu reads the page in camofox-browser
    # itself. Empty: neither.
    render_renderer: str = "camoufox"
    render_wait_ms: int = 5000
    # Scanned PDFs (no text layer): opened in camofox-browser and read with tesseract, at most
    # ocr_max_pages pages in ocr_timeout seconds (beyond fetch_deadline), PDFs up to ocr_max_bytes.
    ocr: bool = True
    ocr_max_pages: int = 15
    ocr_timeout: float = 60.0
    ocr_max_bytes: int = 25_000_000
    # pdftoppm renders each page's longer side to this many pixels (about 200 dpi on Letter), so a
    # huge page cannot allocate a huge raster; the OCR tools also run under a memory limit.
    ocr_max_pixels: int = 2200
    ocr_lang: str = "eng"
    extra: dict = field(default_factory=dict)

    def camofox_key(self) -> str | None:
        if not self.camofox_key_file:
            return None
        return read_secret(self.camofox_key_file, "camofox_key_file")


def read_secret(path: str, what: str) -> str:
    """A secret file's content, stripped. An empty or blank file is an error, not "no secret":
    a configured secret that silently turned into none would fail open."""
    try:
        value = Path(path).read_text().strip()
    except OSError as exc:
        raise ValueError(f"bilatu: {what} cannot be read ({type(exc).__name__})") from None
    if not value:
        raise ValueError(f"bilatu: {what} is empty")
    return value


def load(path: str | os.PathLike | None = None) -> Config:
    path = path or os.environ.get("BILATU_CONFIG", "bilatu.toml")
    data = tomllib.loads(Path(path).read_text())
    lanes = tuple(Lane(**lane) for lane in data.pop("lanes", []))
    if not lanes:
        raise ValueError("bilatu: the config names no [[lanes]]")
    names = [lane.name for lane in lanes]
    if len(set(names)) != len(names):
        raise ValueError("bilatu: lane names must be unique")
    hosts = data.get("source_html_hosts", [])
    if not isinstance(hosts, list) or any(not isinstance(h, str) or not re.fullmatch(r"[a-zA-Z0-9.-]+", h)
                                          or not h.strip(".") for h in hosts):
        raise ValueError("bilatu: source_html_hosts must be a list of hostnames")
    data["source_html_hosts"] = tuple(h.lower().rstrip(".") for h in hosts)
    seconds = data.get("research_deadline", Config.research_deadline)
    if type(seconds) not in (int, float) or not 0 < seconds < float("inf"):
        raise ValueError("bilatu: research_deadline must be positive and finite")
    for name in ("research_search_grace", "research_hedge_delay"):
        value = data.get(name, getattr(Config, name))
        if type(value) not in (int, float) or not 0 <= value < float("inf"):
            raise ValueError(f"bilatu: {name} must be nonnegative and finite")
    if data.get("search_strategy", "fallback") not in ("fallback", "merge"):
        raise ValueError('bilatu: search_strategy is "fallback" or "merge"')
    if not isinstance(data.get("adaptive_lanes", True), bool):
        raise ValueError("bilatu: adaptive_lanes must be a boolean")
    if data.get("ladder", "crw-first") not in ("crw-first", "lane-first"):
        raise ValueError('bilatu: ladder is "crw-first" or "lane-first"')
    # A trawl handed a proxy per request still opens pages without it in its cheaper tiers (its
    # pool's shared browser context has none), so a proxy lane's trawl must be one that runs
    # with SCRAPE_MIN_TIER=4 (every request through the proxy it is handed, or refused), and
    # that trawl can't also serve a lane without a proxy.
    direct = {lane.trawl.rstrip("/") for lane in lanes if lane.trawl and not (lane.proxy or lane.trawl_proxy_file)}
    for lane in lanes:
        if lane.trawl and (lane.proxy or lane.trawl_proxy_file) and lane.trawl.rstrip("/") in direct:
            raise ValueError(f"bilatu: lane {lane.name!r} hands its proxy to the trawl a lane without a proxy "
                             "uses; give proxy lanes their own trawl, run with SCRAPE_MIN_TIER=4")
    from .engines import ENGINES
    data["lane_search"] = tuple(data.get("lane_search", Config.lane_search))
    if unknown_engines := [e for e in data["lane_search"] if e not in ENGINES]:
        raise ValueError(f"bilatu: unknown lane_search engines: {', '.join(unknown_engines)} "
                         f"(known: {', '.join(ENGINES)})")
    known = {f for f in Config.__dataclass_fields__ if f not in ("lanes", "extra")}
    unknown = set(data) - known
    if unknown:
        raise ValueError(f"bilatu: unknown config keys: {', '.join(sorted(unknown))}")
    config = Config(lanes=lanes, **data)
    # Secret files are read again on each use (so they can rotate). An empty one stops the server
    # now; a missing one (not mounted yet) fails each use until it appears, never open.
    secrets = [("camofox_key_file", config.camofox_key_file)] + [
        (f"lane {lane.name!r} {name}", getattr(lane, name))
        for lane in lanes for name in ("proxy_password_file", "trawl_proxy_file", "crw_key_file", "trawl_key_file")]
    for what, secret in secrets:
        if secret and Path(secret).exists():
            read_secret(secret, what)
    return config
