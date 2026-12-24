"""Proxy lanes, a session per site, and the crw-first ladder with per-step caps."""
import asyncio
import json
from pathlib import Path
from urllib.parse import unquote, urlsplit

import httpx
import pytest

from bilatu.backends import Trawl, binary_body, without_byte_map
from bilatu.config import Config, Lane, load
from bilatu.fetcher import Fetcher
from test_bilatu import cfg, crw_blocked, crw_ok, transport, trawl_ok


def test_proxy_url_for_a_molebridge_lane(tmp_path):
    pw = tmp_path / "pw"
    pw.write_text("s3cret/+:@\n")
    lane = Lane("mullvad-se", trawl="http://trawl", proxy="socks5h://10.0.0.11:1080",
                proxy_password_file=str(pw), location="se", session_per_site=True)
    a, b = lane.trawl_proxy("example.org"), lane.trawl_proxy("bbc.co.uk")
    pa = urlsplit(a)
    assert pa.scheme == "http" and pa.hostname == "10.0.0.11" and pa.port == 1080
    assert unquote(pa.password) == "s3cret/+:@"
    user = unquote(pa.username)
    assert user.startswith("se.s_") and len(user) == len("se.s_") + 12
    assert lane.trawl_proxy("example.org") == a                      # the same site keeps its session
    assert unquote(urlsplit(b).username) != user                      # another site gets another
    import re
    assert re.fullmatch(r"[a-z0-9_-]{1,63}\.[a-z0-9_]{1,32}", user)   # Molebridge's username grammar


def test_proxy_url_plain_and_gluetun(tmp_path):
    assert Lane("gluetun", trawl="http://t", proxy="http://gluetun:8888").trawl_proxy("x.org") == "http://gluetun:8888"
    pw = tmp_path / "pw"
    pw.write_text("pw")
    assert Lane("mb", trawl="http://t", proxy="socks5h://p:1080", proxy_password_file=str(pw)).trawl_proxy("x.org") \
        == "http://any:pw@p:1080"     # a password and no location: "any"; trawl gets SOCKS with a password as HTTP CONNECT
    assert Lane("u", trawl="http://t", proxy="socks5h://de@p:1080", proxy_password_file=str(pw),
                location="se").trawl_proxy("x.org") == "http://de:pw@p:1080"   # a user in the URL is kept
    assert Lane("old", crw="http://c").trawl_proxy("x.org") is None
    assert Lane("s", trawl="http://t", proxy="socks5h://p:1080").trawl_proxy("x.org") == "socks5h://p:1080"  # no login: kept
    assert Lane("s", trawl="http://t", proxy="socks5h://p:1080", location="se").trawl_proxy("x.org") == "http://se@p:1080"


@pytest.mark.parametrize("kw, error", [
    ({}, "neither crw nor trawl"),
    ({"trawl": "http://t", "proxy": "ftp://p:21"}, "socks5"),
    ({"trawl": "http://t", "proxy": "socks5h://u:pw@p:1080"}, "proxy_password_file"),
    ({"trawl": "http://t", "proxy": "socks5h://p:1080", "location": "SE"}, "location"),
    ({"trawl": "http://t", "proxy": "socks5h://p:1080", "trawl_proxy_file": "/x"}, "both"),
])
def test_bad_lanes_refused(kw, error):
    with pytest.raises(ValueError, match=error):
        Lane("bad", **kw)


def test_config_file_with_proxy_lanes(tmp_path):
    (tmp_path / "pw").write_text("pw")
    (tmp_path / "bilatu.toml").write_text(f'''
ladder = "crw-first"
[[lanes]]
name = "pia"
crw = "http://127.0.0.1:3000"
trawl = "http://127.0.0.1:8191"
[[lanes]]
name = "mullvad-se"
crw = "http://127.0.0.1:3001"
trawl = "http://127.0.0.1:8192"
proxy = "socks5h://198.51.100.11:1080"
proxy_password_file = "{tmp_path}/pw"
location = "se"
session_per_site = true
[[lanes]]
name = "gluetun"
trawl = "http://127.0.0.1:8192"
proxy = "http://gluetun:8888"
''')
    cfg = load(tmp_path / "bilatu.toml")
    assert [lane.name for lane in cfg.lanes] == ["pia", "mullvad-se", "gluetun"]
    assert cfg.lanes[2].crw is None
    (tmp_path / "bad.toml").write_text('ladder = "random"\n[[lanes]]\nname = "a"\ncrw = "http://c"\n')
    with pytest.raises(ValueError, match="ladder"):
        load(tmp_path / "bad.toml")


def test_proxy_lane_needs_a_trawl_of_its_own(tmp_path):
    """A trawl handed a proxy per request opens pages directly in its cheaper tiers, so a proxy
    lane's trawl (SCRAPE_MIN_TIER=4) can't be the one a direct lane uses."""
    (tmp_path / "bilatu.toml").write_text('''
[[lanes]]
name = "pia"
trawl = "http://127.0.0.1:8191"
[[lanes]]
name = "mullvad"
trawl = "http://127.0.0.1:8191/"
proxy = "http://proxy:8888"
''')
    with pytest.raises(ValueError, match="SCRAPE_MIN_TIER=4"):
        load(tmp_path / "bilatu.toml")


def three_lanes(tmp_path, **kw):
    (tmp_path / "pw").write_text("pw")
    return Config(lanes=(Lane("pia", "http://pia-crw", "http://pia-trawl"),
                         Lane("nord", "http://nord-crw", "http://nord-trawl"),
                         Lane("mullvad", None, "http://mv-trawl", proxy="socks5h://proxy-b:1080",
                              proxy_password_file=str(tmp_path / "pw"), location="se", session_per_site=True)),
                  per_domain_interval=0, allow_private_targets=True, **kw)


async def test_crw_first_tries_every_crw_before_a_trawl(tmp_path):
    calls = []
    routes = {("pia-crw", "/v1/scrape"): crw_blocked, ("nord-crw", "/v1/scrape"): crw_ok()}
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        page = await Fetcher(three_lanes(tmp_path), c).fetch("https://example.org/")
    assert page.ok and page.via.startswith("nord/crw") and calls == [("pia-crw", "/v1/scrape"), ("nord-crw", "/v1/scrape")]


async def test_proxy_lane_hands_trawl_its_session(tmp_path):
    calls, proxies = [], []

    def trawl(req):
        proxies.append(json.loads(req.content).get("proxy"))
        return trawl_ok(req)
    routes = {(h, "/v1/scrape"): crw_blocked for h in ("pia-crw", "nord-crw")}
    routes.update({("pia-trawl", "/scrape"): lambda r: httpx.Response(500, json={"error": "no"}),
                   ("nord-trawl", "/scrape"): lambda r: httpx.Response(500, json={"error": "no"}),
                   ("mv-trawl", "/scrape"): trawl})
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        page = await Fetcher(three_lanes(tmp_path), c).fetch("https://www.example.org/a")
    assert page.ok and page.via.startswith("mullvad/trawl")
    assert [t.split(":")[0] for t in page.tried] == ["pia/crw", "nord/crw", "pia/trawl", "nord/trawl", "mullvad/trawl"]
    assert unquote(urlsplit(proxies[0]).username).startswith("se.s_")
    assert "pw" not in json.dumps(page.tried)


async def test_a_slow_step_hits_its_cap_and_the_next_lane_runs(tmp_path):
    """PIA's trawl used the whole 90 s on g2.com, so the other lanes never ran."""
    class T(httpx.AsyncBaseTransport):
        def __init__(self):
            self.calls = []

        async def handle_async_request(self, request):
            self.calls.append(request.url.host)
            if request.url.host.endswith("-crw"):
                return httpx.Response(403, json={"success": False, "error": "Blocked by anti-bot (datadome)"})
            if request.url.host == "pia-trawl":
                await asyncio.sleep(30)
            return httpx.Response(200, json={"html": "<html><body><p>" + "words " * 200 + "</p></body></html>",
                                             "status": 200, "tier": 3})

    t = T()
    async with httpx.AsyncClient(transport=t) as c:
        f = Fetcher(three_lanes(tmp_path, trawl_timeout=0.2, fetch_deadline=5), c)
        page = await f.fetch("https://g2.example/reviews")
    assert page.ok and page.via.startswith("nord/trawl")
    assert page.tried[2] == "pia/trawl: no answer in 0.2 s"


@pytest.mark.parametrize("name", ["bilatu.toml", "bilatu.gluetun.toml", "ci/bilatu.smoke.toml"])
def test_stack_configs_load(name):
    """The deploy/ stack's configs pass Bilatu's own checks (a proxy lane on its own trawl)."""
    from pathlib import Path
    cfg = load(Path(__file__).parent.parent / "deploy" / name)
    assert cfg.lanes


TRAWL_SATURATED = (Path(__file__).parent / "fixtures" / "trawl-pool-saturated.json").read_text()


def trawl_saturated(req):
    """trawl's answer when every browser is busy (429, FlareSolverr's envelope): "status" is "error"."""
    return httpx.Response(429, content=TRAWL_SATURATED, headers={"content-type": "application/json"})


async def test_trawl_error_status_is_a_failed_step(tmp_path):
    """homelab-ops #6002: {"status": "error"} raised ValueError, so the fetch skipped its other lanes."""
    calls = []
    routes = {(h, "/v1/scrape"): crw_blocked for h in ("pia-crw", "nord-crw")}
    routes.update({("pia-trawl", "/scrape"): trawl_saturated, ("nord-trawl", "/scrape"): trawl_ok})
    async with httpx.AsyncClient(transport=transport(routes, calls)) as c:
        page = await Fetcher(three_lanes(tmp_path), c).fetch("https://en.wikipedia.org/wiki/Trawling")
    assert page.ok and page.via.startswith("nord/trawl")
    assert page.tried[2] == "pia/trawl: Browser pool saturated, retry shortly"


async def test_trawl_error_status_parses():
    async with httpx.AsyncClient(transport=transport({("t", "/scrape"): trawl_saturated}, [])) as c:
        page = await Trawl("http://t", c).scrape("https://en.wikipedia.org/wiki/Trawling")
    # trawl's own pool is full: Bilatu is busy, the site refused nothing.
    assert not page.blocked and not page.ok and page.status == 429 and page.reason == "backend_busy"
    assert page.error == "Browser pool saturated, retry shortly"


async def test_trawl_error_status_with_html_keeps_the_error():
    def fn(req):
        return httpx.Response(200, json={"status": "error", "error": "Last failure: http-403",
                                         "html": "<html><title>Just a moment...</title></html>"})
    async with httpx.AsyncClient(transport=transport({("t", "/scrape"): fn}, [])) as c:
        page = await Trawl("http://t", c).scrape("https://example.org/")
    assert page.blocked and page.error == "Last failure: http-403"


async def test_an_unreadable_answer_fails_the_step_not_the_fetch(tmp_path):
    routes = {(h, "/v1/scrape"): crw_blocked for h in ("pia-crw", "nord-crw")}
    routes.update({("pia-trawl", "/scrape"): lambda r: httpx.Response(200, json=["not", "an", "object"]),
                   ("nord-trawl", "/scrape"): lambda r: httpx.Response(200, json={"html": 42}),
                   ("mv-trawl", "/scrape"): trawl_ok})
    async with httpx.AsyncClient(transport=transport(routes, [])) as c:
        page = await Fetcher(three_lanes(tmp_path), c).fetch("https://example.org/")
    assert page.ok and page.via.startswith("mullvad/trawl")
    assert page.tried[3] == "nord/trawl: nord/trawl sent an answer bilatu could not read: TypeError"


BINARY = {
    "pdf": b"%PDF-1.7\n1 0 obj\n<< /Length 9 >>\nstream\n" + bytes(range(256)) * 40,
    "mp3": b"ID3\x04" + b"\0" * 2000 + b"\xff\xfb\x90\x64" + bytes(range(256)) * 40,
}


@pytest.mark.parametrize("kind", BINARY)
@pytest.mark.parametrize("encoding", ["utf-8", "cp1252"])
@pytest.mark.parametrize("raw", [False, True])
async def test_a_file_from_trawl_is_a_failed_step_and_is_never_converted(tmp_path, monkeypatch, kind, encoding, raw):
    """trawl decodes a PDF or an MP3 as text; converting it OOM-killed the server."""
    def never(html):
        raise AssertionError("a binary body was converted")
    monkeypatch.setattr("bilatu.convert.html_markdown", never)
    monkeypatch.setattr("bilatu.convert.html_text", never)
    body = BINARY[kind].decode(encoding, "replace")
    routes = {(h, "/v1/scrape"): crw_blocked for h in ("pia-crw", "nord-crw")}
    routes.update({(h, "/scrape"): lambda r: httpx.Response(200, json={"html": body, "statusCode": 200, "tier": 1})
                   for h in ("pia-trawl", "nord-trawl")})
    async with httpx.AsyncClient(transport=transport(routes, [])) as c:
        page = await Fetcher(cfg(), c).fetch("https://example.com/report", raw=raw)
    assert not page.ok and not page.raw and not page.markdown
    assert any("a file, not a page" in t for t in page.tried)


@pytest.mark.parametrize("text", [
    "", "plain words\r\n\twith tabs\f and \x1b[1mcolor\x1b[0m", '{"a": [1, 2]}',
    "<html><body><p>" + "\ufffd" * 500 + " a page in another charset</p></body></html>",
    "<html><body>about the %PDF- header</body></html>",
    "status: ok\x00", "a\x00b\x01c\x02",
    "<html><body><p>" + "An ordinary page with a few odd characters. \x00\x02\x1f" * 3 + "word " * 400 + "</p></body></html>",
])
def test_text_and_pages_are_not_binary(text):
    assert not binary_body(text)


@pytest.mark.parametrize("text, charset", [
    ("Быстрая коричневая лиса прыгает через ленивую собаку. ", "windows-1251"),
    ("Быстрая коричневая лиса прыгает через ленивую собаку. ", "koi8-r"),
    ("いろはにほへと、日本語のページです。", "shift_jis"),
    ("いろはにほへと、日本語のページです。", "euc_jp"),
    ("いろはにほへと、日本語のページです。", "iso2022_jp"),
    ("这是一个普通的中文网页。", "gb18030"),
    ("這是一個普通的中文網頁。", "big5"),
    ("이것은 평범한 한국어 페이지입니다. ", "euc_kr"),
    ("هذه صفحة عربية عادية. ", "windows-1256"),
    ("זהו דף רגיל בעברית. ", "windows-1255"),
    ("นี่คือหน้าเว็บภาษาไทยธรรมดา ", "tis-620"),
    ("Žluťoučký kůň úpěl ďábelské ódy. ", "windows-1250"),
])
def test_a_page_in_any_language_is_not_binary_even_decoded_wrongly(text, charset):
    page = f"<html><body><p>{text * 50}</p></body></html>"
    assert not binary_body(page)
    for wrong in ("utf-8", "latin-1", "cp1252"):
        assert not binary_body(page.encode(charset).decode(wrong, "replace"))


async def test_a_refusal_with_a_binary_body_is_still_a_refusal():
    body = BINARY["mp3"].decode("latin-1")
    routes = {("trawl", "/scrape"): lambda r: httpx.Response(200, json={"html": body, "statusCode": 403, "tier": 1})}
    async with httpx.AsyncClient(transport=transport(routes, [])) as c:
        page = await Trawl("http://trawl", c).scrape("https://example.com/")
    assert page.blocked and page.error == "blocked (403)" and not page.raw


def trawl_answer(raw: bytes, kind: str, html: str | None = None, **more) -> bytes:
    """What trawl 1.13.0 answers on /scrape, in its key order and as compact as it writes it: a file
    it recognizes has an empty `html`, and every page's bytes come again in `body`, one key a byte."""
    head = {"url": "https://example.com/report", "html": raw.decode() if html is None else html, "cookies": [],
            "statusCode": 200, "tier": 1, "timings": [{"tier": 1, "status": "success"}], **more}
    tail = {"responseHeaders": {"content-type": kind}, "contentType": kind}
    dump = lambda d: json.dumps(d, separators=(",", ":"), ensure_ascii=False).encode()     # noqa: E731
    body = ",".join(f'"{i}":{b}' for i, b in enumerate(raw)).encode()
    return dump(head)[:-1] + b',"body":{' + body + b"}," + dump(tail)[1:]


async def pieces(data: bytes, size: int):
    for i in range(0, len(data), size):
        yield data[i:i + size]


@pytest.mark.parametrize("size", [1, 7, 11, 12, 13, 4096, 10**6])
async def test_trawls_byte_map_is_dropped_however_the_answer_is_split(size):
    tricky = '<p>"body":{"0":1} is text here, } too</p>'
    data = trawl_answer(tricky.encode(), "text/html; charset=utf-8")
    want = {**json.loads(data), "body": {}}
    assert len(json.loads(data)["body"]) == len(tricky)
    assert json.loads(await without_byte_map(pieces(data, size), 10**6)) == want
    empty = trawl_answer(b"", "text/html")
    assert json.loads(await without_byte_map(pieces(empty, size), 10**6)) == json.loads(empty)
    assert await without_byte_map(pieces(b"not JSON", size), 10**6) == b"not JSON"
    assert await without_byte_map(pieces(data, size), 100) is None


@pytest.mark.parametrize("kind, raw, html, ok", [
    ("application/pdf", b"%PDF-1.6 " + bytes(range(256)) * 4096, "", False),
    ("text/html; charset=utf-8", b"<html><body>" + b"<p>Words of an ordinary page.</p>" * 32768 + b"</body></html>",
     None, True),
])
async def test_a_megabyte_from_trawl_is_read_in_little_memory(kind, raw, html, ok):
    """v0.17.3 parsed `body` into a dict: about 180 bytes for each byte of the page or file."""
    import tracemalloc
    data = trawl_answer(raw, kind, html)

    class Answer(httpx.AsyncByteStream):
        async def __aiter__(self):
            for i in range(0, len(data), 65536):
                yield data[i:i + 65536]
    routes = {("trawl", "/scrape"): lambda r: httpx.Response(200, stream=Answer())}
    async with httpx.AsyncClient(transport=transport(routes, [])) as c:
        tracemalloc.start()
        try:
            page = await Trawl("http://trawl", c).scrape("https://example.com/report")
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    assert peak < 10 * len(raw), f"{peak / len(raw):.0f} bytes a byte"
    assert page.ok is ok
    if not ok:
        assert page.error == "the site sent a file, not a page (application/pdf trawl cannot read)"
        assert not page.blocked and page.reason == "failed"


async def test_an_answer_too_large_to_read_is_a_failed_step(monkeypatch):
    monkeypatch.setattr("bilatu.backends.TRAWL_ANSWER_MAX", 1 << 20)
    data = trawl_answer(b"<p>word</p>" * 200_000, "text/html")
    routes = {("trawl", "/scrape"): lambda r: httpx.Response(200, content=data)}
    async with httpx.AsyncClient(transport=transport(routes, [])) as c:
        page = await Trawl("http://trawl", c).scrape("https://example.com/")
    assert not page.ok and page.reason == "failed" and "over 1 MiB" in page.error


async def test_a_refusal_with_a_file_is_a_refusal_and_an_empty_page_is_not_a_file():
    answers = {"403": trawl_answer(b"%PDF-1.6", "application/pdf", "", statusCode=403),
               "empty": trawl_answer(b"", "text/html", "")}
    for name, data in answers.items():
        routes = {("trawl", "/scrape"): lambda r, data=data: httpx.Response(200, content=data)}
        async with httpx.AsyncClient(transport=transport(routes, [])) as c:
            page = await Trawl("http://trawl", c).scrape("https://example.com/")
        assert not page.ok and "file" not in page.error, name
        assert page.blocked is (name == "403")
