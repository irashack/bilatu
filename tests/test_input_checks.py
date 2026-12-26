"""What a caller or a page hands over is checked in the form in which it is used."""
import asyncio
import ipaddress
import logging
import socket
from urllib.parse import urlsplit

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from bilatu import guard, logs
from bilatu.backends import Camofox
from bilatu.server import build
from test_bilatu import cfg

PUBLIC = "93.184.216.34"


@pytest.fixture
def names(monkeypatch):
    """The names that were looked up; each is a public site's."""
    asked = []

    async def lookup(self, host, *args, **kwargs):
        asked.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, 0))]
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", lookup)
    return asked


@pytest.mark.parametrize("url, sent", [
    ("https://faß.example/a?b=ü", "https://xn--fa-hia.example/a?b=ü"),
    ("https://user@MÜNCHEN.example:8443/", "https://user@xn--mnchen-3ya.example:8443/"),
    ("https://ΟΔΟΣ.example/", "https://xn--pxavbq.example/"),       # not the other final letter, "ς"
    ("https://i❤.example/", "https://xn--i-7iq.example/"),
    ("https://plain_name.example/", "https://plain_name.example/"),
])
async def test_the_name_checked_is_the_name_sent(names, url, sent):
    assert await guard.check_target(url) == sent
    assert names == [urlsplit(sent).hostname]


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/", "http://１２７.0.0.1/", "http://127。0。0。1/", "http://ex%61mple.com/",
    "http://[fe80::1%25eth0]/", "http://a／b.example/", "http://a＠b.example/", "http://a：80.example/"])
async def test_other_spellings_are_refused(names, url):
    with pytest.raises(guard.TargetRefused):
        await guard.check_target(url)
    assert not names


@pytest.mark.parametrize("address, public", [
    (PUBLIC, True), ("2606:4700::1111", True), ("64:ff9b::808:808", True),
    ("64:ff9b::7f00:1", False), ("64:ff9b::a00:1", False), ("::127.0.0.1", False), ("::ffff:127.0.0.1", False),
    ("::", False), ("::1", False), ("fec0::1", False), ("fd00::1", False), ("224.0.0.1", False), ("ff0e::1", False),
    ("10.0.0.1", False), ("169.254.169.254", False)])
def test_public_addresses(address, public):
    assert guard.is_public(ipaddress.ip_address(address)) is public


BAD_IDS = ["../sessions/me", "t1/../../x", "t1?a=b", "t1#a", "..", "", "t1%2f", "a" * 200]


@pytest.mark.parametrize("tab_id", BAD_IDS)
async def test_only_a_tab_id_reaches_the_browser(tab_id):
    asked = []
    mcp, state = build(cfg())
    state.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: asked.append(r) or httpx.Response(200, json={})))
    tools = {"browse_act": {"action": "refresh"}, "browse_snapshot": {}, "browse_read": {}, "browse_screenshot": {},
             "browse_close": {}}
    for name, args in tools.items():
        with pytest.raises(ToolError, match="no such tab"):
            await mcp.call_tool(name, {"tab_id": tab_id, **args})
    camofox = Camofox("http://browser", state.client)
    for call in (camofox.snapshot_info, camofox.close, camofox.screenshot):
        with pytest.raises(ValueError):
            await call(tab_id)
    assert not asked


def test_debug_stays_bilatus_own():
    root, library = logging.getLogger(), logging.getLogger("mcp")
    before = root.level, library.level
    try:
        logs.configure("debug")
        assert library.level == logging.INFO
        logs.configure("error")
        assert library.level == logging.ERROR
    finally:
        root.setLevel(before[0])
        library.setLevel(before[1])


def test_both_spellings_of_a_name_are_one_site():
    from bilatu.firecrawl import _host_ok
    from bilatu.search import host_matches
    written, sent = "https://www.münchen.example/a", "https://www.xn--mnchen-3ya.example/b"
    assert guard.site_of(written) == guard.site_of(sent) == "xn--mnchen-3ya.example"
    assert _host_ok(written, sent, False, False) and _host_ok(sent, written, False, False)
    assert host_matches(written, ["xn--mnchen-3ya.example"]) and host_matches(sent, ["münchen.example"])


@pytest.mark.parametrize("answer", [b"not json", b"[1]", b""])
async def test_a_converter_answer_that_makes_no_sense_is_a_failed_conversion(monkeypatch, answer):
    from bilatu import convert

    class Child:
        returncode = 0

        async def communicate(self, job):
            return answer, None

    async def start(*args, **kwargs):
        return Child()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    with pytest.raises(convert.ConversionFailed):
        await convert._in_child(b"")


async def test_closing_quietly_takes_any_id():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))) as c:
        await Camofox("http://camofox", c)._close_quietly("../x")
