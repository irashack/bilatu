"""A request's body is read up to a fixed size, whoever sends it."""
import asyncio
import json

import pytest

from bilatu.server import TokenAuth

TOKEN = "tvly-bilatu-123"
CHUNK = 16 * 1024


async def post(path, body=b"", chunks=0, token="", headers=(), tokens=None):
    """(status, answer, bytes taken from the client, body the app got) of one request. `chunks`: that
    many chunks of 16 KiB in place of `body`, with no length declared."""
    parts = [b"x" * CHUNK] * chunks or [body]
    taken, sent, got = 0, [], []

    async def app(scope, receive, send):
        more = True
        while more:
            message = await receive()
            got.append(message.get("body", b""))
            more = message.get("more_body", False)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    async def receive():
        nonlocal taken
        part = parts.pop(0)
        taken += len(part)
        return {"type": "http.request", "body": part, "more_body": bool(parts)}

    async def send(message):
        sent.append(message)
    head = [*headers, *([(b"authorization", f"Bearer {token}".encode())] if token else [])]
    await TokenAuth(app, {TOKEN: "me"} if tokens is None else tokens)(
        {"type": "http", "method": "POST", "path": path, "headers": head}, receive, send)
    answer = json.loads(b"".join(m.get("body", b"") for m in sent[1:]) or b"{}")
    return sent[0]["status"], answer, taken, b"".join(got)


@pytest.mark.parametrize("path", ["/search", "/extract", "/crawl", "/map", "/healthz"])
async def test_without_a_token_little_is_read(path):
    status, answer, taken, got = await post(path, chunks=1000)
    assert status == 413 and not got and "too large" in json.dumps(answer)
    assert taken <= TokenAuth.MAX_BODY_NO_TOKEN + CHUNK


@pytest.mark.parametrize("path", ["/search", "/v1/scrape", "/v2/search", "/mcp"])
async def test_with_a_token_a_body_has_a_limit_too(path):
    status, answer, taken, got = await post(path, chunks=1000, token=TOKEN)
    assert status == 413 and not got and taken <= TokenAuth.MAX_BODY + CHUNK
    assert ("detail" if path == "/search" else "success") in answer


async def test_a_server_without_tokens_has_the_limit():
    status, _, taken, _ = await post("/mcp", chunks=1000, tokens={})
    assert status == 413 and taken <= TokenAuth.MAX_BODY + CHUNK


async def test_a_declared_length_is_enough_to_refuse():
    status, _, taken, _ = await post("/search", chunks=1000, headers=[(b"content-length", b"16384000")])
    assert status == 413 and taken == 0


async def test_a_padded_length_is_read_as_a_number():
    for length, status in ((b"0" * 5000 + b"16384000", 413), (b"0" * 30 + b"2", 200)):
        assert (await post("/search", b"{}", headers=[(b"content-length", length)]))[0] == status


async def test_a_client_that_leaves_while_sending():
    messages = [{"type": "http.request", "body": b"{", "more_body": True}, {"type": "http.disconnect"}]
    ran = []

    async def app(*_):
        ran.append(1)

    async def receive():
        return messages.pop(0)
    await TokenAuth(app, {TOKEN: "me"})({"type": "http", "path": "/search", "headers": []}, receive, None)
    assert not ran and not messages


async def test_a_streaming_answer_hears_the_client_leave_and_no_sooner():
    left, heard = asyncio.Event(), []
    messages = [{"type": "http.request", "body": b"{", "more_body": True}, {"type": "http.request", "body": b"}"}]

    async def receive():
        if messages:
            return messages.pop(0)
        await left.wait()
        return {"type": "http.disconnect"}

    async def app(scope, receive, send):
        heard.append(await receive())
        waiting = asyncio.create_task(receive())
        await asyncio.sleep(0.02)
        assert not waiting.done()
        left.set()
        heard.append(await waiting)
    await TokenAuth(app, {TOKEN: "me"})({"type": "http", "path": "/search", "headers": []}, receive, None)
    assert heard == [{"type": "http.request", "body": b"{}", "more_body": False}, {"type": "http.disconnect"}]


async def test_an_unknown_token_is_refused_before_the_body():
    status, _, taken, _ = await post("/v1/scrape", chunks=1000, token="other")
    assert status == 401 and taken == 0


@pytest.mark.parametrize("chunks,token", [(8, ""), (64, TOKEN)])
async def test_a_body_up_to_the_limit_arrives_whole(chunks, token):
    status, _, _, got = await post("/search", chunks=chunks, token=token)
    assert status == 200 and got == b"x" * CHUNK * chunks


async def test_an_ordinary_body_arrives():
    assert (await post("/v1/scrape", b'{"url": "https://example.com"}', token=TOKEN))[3] == b'{"url": "https://example.com"}'
