"""Target checks, per-site pacing and a small TTL cache."""
from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
from collections import OrderedDict
from urllib.parse import urlsplit

import idna
from mcp.server.mcpserver.exceptions import ToolError


class TargetRefused(ToolError, ValueError):
    """The URL is not one Bilatu fetches (scheme, or a private address). A ToolError, so an MCP
    client reads the reason rather than a bare "Error executing tool"."""


def site_of(url: str) -> str:
    """The registrable-ish part of the host that pacing and lane memory key on."""
    parts = host_of(url).split(".")
    if len(parts) > 2 and parts[-2] in ("co", "com", "org", "net", "ac", "gov", "edu") and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _ascii_host(host: str) -> str:
    """A host in the ASCII form a browser gives it. Python's own resolver goes by older rules, under
    which some names are another site's ("ß" becomes "ss")."""
    try:
        plain = idna.uts46_remap(host, std3_rules=False, transitional=False)
        return ".".join(p if p.isascii() else "xn--" + p.encode("punycode").decode() for p in plain.split("."))
    except (idna.IDNAError, UnicodeError) as exc:
        raise TargetRefused("not a valid host name") from exc


def host_of(url: str) -> str:
    """The URL's host for comparing: ASCII and lower case, without a final dot; "" when it has none."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if not host.isascii():
        try:
            host = _ascii_host(_written_host(parts.netloc))
        except TargetRefused:
            pass                # no name a browser would open: compared as written
    return host.rstrip(".")


def _written_host(netloc: str) -> str:
    """The host as written: lowering it first, as `hostname` does, can change a Greek name."""
    host = netloc.rpartition("@")[2]
    return host.rpartition(":")[0] if ":" in host else host


NAT64 = ipaddress.ip_network("64:ff9b::/96")
SITE_LOCAL = ipaddress.ip_network("fec0::/10")


def is_public(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Whether an address is one site's on the internet. An IPv6 address that stands for an IPv4 one
    is as public as that is; the old "::a.b.c.d" form is nobody's."""
    if addr.version == 6:
        if addr in NAT64:
            return is_public(ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF))
        if int(addr) >> 32 == 0 or addr in SITE_LOCAL:
            return False
    return addr.is_global and not addr.is_multicast


async def check_target(url: str, allow_private: bool = False) -> str:
    """Return the normalized URL or raise TargetRefused."""
    try:
        parts = urlsplit(url.strip())
        parts.port                      # a bad port raises here, not later in a backend
    except ValueError as exc:           # a malformed [IPv6] host, or a port that is not a number
        raise TargetRefused("not a valid URL") from exc
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise TargetRefused("only http and https URLs with a host are fetched")
    if "\\" in parts.netloc:
        # Browsers and the backends (WHATWG URL parsers) read a backslash as "/", so they see a
        # different host than Python does: http://127.0.0.1\@example.com/ is example.com here and
        # 127.0.0.1 there. Refuse it rather than vouch for a host the backend will not use.
        raise TargetRefused("a backslash in the host part of a URL is not fetched")
    if "%" in parts.netloc.rpartition("@")[2]:
        raise TargetRefused("an escaped character or a zone in the host part of a URL is not fetched")
    host = parts.hostname
    if not host.isascii():
        # The backend gets the very name that is checked here.
        host = _ascii_host(_written_host(parts.netloc))
        user, at, _ = parts.netloc.rpartition("@")
        try:
            port = "" if parts.port is None else f":{parts.port}"
            parts = urlsplit(parts._replace(netloc=f"{user}{at}{host}{port}").geturl())
        except ValueError as exc:
            raise TargetRefused("not a valid URL") from exc
        if parts.hostname != host:          # a character that turned into a delimiter
            raise TargetRefused("not a valid host name")
    if allow_private:
        return parts.geturl()
    try:
        addrs = [ipaddress.ip_address(host)]
    except ValueError:
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except (socket.gaierror, UnicodeError) as exc:
            raise TargetRefused(f"{host} does not resolve") from exc
        addrs = [ipaddress.ip_address(info[4][0]) for info in infos]
    for addr in addrs:
        if not is_public(addr):
            raise TargetRefused(f"{host} resolves to a non-public address")
    return parts.geturl()


async def check_landing(url: str, allow_private: bool = False) -> None:
    """Raise TargetRefused when the URL a backend ended on (after redirects or in-browser
    navigation) is not public. Backends follow redirects themselves, so check_target alone only
    vouches for the first hop. A host the server cannot resolve passes: the lane got the page
    through a public exit, and the server's resolver is not the lane's."""
    if not url or allow_private:
        return
    try:
        await check_target(url)
    except TargetRefused as exc:
        if "does not resolve" in str(exc):
            return
        host = urlsplit(url.strip()).hostname or url
        raise TargetRefused(f"the page led to {host}, a non-public address") from exc


class Pacer:
    """At most one request to a site at a time, and a minimum interval between them."""

    def __init__(self, interval: float):
        self.interval = interval
        self._locks: dict[str, asyncio.Lock] = {}
        self._last: dict[str, float] = {}

    async def __call__(self, site: str):
        lock = self._locks.setdefault(site, asyncio.Lock())
        await lock.acquire()
        try:
            wait = self._last.get(site, 0.0) + self.interval - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
        except BaseException:               # cancelled (a deadline) while holding the site's turn
            lock.release()
            raise
        return _Release(self, site, lock)


class _Release:
    def __init__(self, pacer: Pacer, site: str, lock: asyncio.Lock):
        self.pacer, self.site, self.lock = pacer, site, lock

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.pacer._last[self.site] = time.monotonic()
        self.lock.release()


class TTLCache:
    """Least recently used entries go first once there are more than `entries`, or, with a
    `size` function, once their sizes add up to more than `max_bytes`. A value bigger than
    `max_item_bytes` is not kept at all."""

    def __init__(self, entries: int, max_bytes: int = 0, max_item_bytes: int = 0, size=None):
        self.entries, self.max_bytes, self.max_item_bytes = entries, max_bytes, max_item_bytes
        self.size = size
        self.bytes = 0
        self._data: OrderedDict[tuple, tuple[float, object, int]] = OrderedDict()

    def __len__(self) -> int:
        return len(self._data)

    def get(self, key: tuple):
        item = self._data.get(key)
        if item is None:
            return None
        expires, value, _ = item
        if expires < time.monotonic():
            self._drop(key)
            return None
        self._data.move_to_end(key)
        return value

    def put(self, key: tuple, value, ttl: float):
        if ttl <= 0:
            return
        n = self.size(value) if self.size else 0
        if self.max_item_bytes and n > self.max_item_bytes:
            self._drop(key)            # an older, smaller copy would be stale now
            return
        self._drop(key)
        self._data[key] = (time.monotonic() + ttl, value, n)
        self.bytes += n
        while len(self._data) > self.entries or (self.max_bytes and self.bytes > self.max_bytes):
            _, (_, _, old) = self._data.popitem(last=False)
            self.bytes -= old

    def pop(self, key: tuple) -> None:
        self._drop(key)

    def _drop(self, key: tuple) -> None:
        item = self._data.pop(key, None)
        if item is not None:
            self.bytes -= item[2]
