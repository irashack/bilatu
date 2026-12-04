"""The optional local reranker: order, fallback, Tavily passages."""
import asyncio
import time

import httpx

from bilatu import server
from bilatu.rerank import Reranker, rerank
from bilatu.tavily import best_chunks
from test_bilatu import cfg, transport


class Fake(Reranker):
    """Scores a passage by how many of the query's words it holds; optionally slow or broken."""

    def __init__(self, delay=0.0, fail=False):
        super().__init__("/nonexistent")
        self.delay, self.fail, self.calls = delay, fail, 0

    def score_sync(self, query, passages):
        self.calls += 1
        if self.fail:
            raise RuntimeError("model file is corrupt")
        time.sleep(self.delay)
        words = set(query.lower().split())
        return [sum(w in p.lower() for w in words) / 10 for p in passages]


ROWS = [{"title": "Spiders in film", "url": "https://a.example", "snippet": "movies"},
        {"title": "Spider anatomy", "url": "https://b.example", "snippet": "spiders have eight legs"},
        {"title": "Legs of a spider", "url": "https://c.example", "snippet": "how many legs"}]


async def test_rerank_orders_and_scores():
    out = await rerank(Fake(), "spider legs how many", ROWS, 2)
    assert [r["url"] for r in out] == ["https://c.example", "https://b.example", "https://a.example"]
    assert out[0]["score"] > out[1]["score"] > out[2]["score"]


async def test_rerank_falls_back_to_backend_order():
    assert await rerank(None, "q", ROWS, 1) == ROWS
    assert await rerank(Fake(fail=True), "spider legs", ROWS, 1) == ROWS
    assert await rerank(Fake(delay=0.5), "spider legs", ROWS, 0.05) == ROWS     # too slow


async def test_missing_model_is_reported_not_fatal():
    r = Reranker("/nonexistent/model")
    assert await rerank(r, "spider legs", ROWS, 5) == ROWS
    assert r.broken


def degoog(req):
    return httpx.Response(200, json={"results": [
        {"title": r["title"], "url": r["url"], "snippet": r["snippet"], "sources": ["Bing"]} for r in ROWS]})


def test_search_reranks_candidates_and_health_says_so(monkeypatch):
    real = httpx.AsyncClient
    calls = []
    monkeypatch.setattr(server.httpx, "AsyncClient",
                        lambda **kw: real(transport=transport({("degoog", "/api/search"): degoog}, calls),
                                          **{k: v for k, v in kw.items() if k != "transport"}))
    mcp, state = server.build(cfg(rerank=True, rerank_candidates=3))
    state.reranker = Fake()
    rows = asyncio.run(state.search("spider legs how many", 1))
    assert [r["url"] for r in rows] == ["https://c.example"]       # the best of 3 candidates, not Degoog's first

    from starlette.testclient import TestClient
    app = mcp.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")
    with TestClient(app) as c:
        assert c.get("/healthz").json()["rerank"] == "on"
    off = server.build(cfg())[1]
    assert off.reranker is None


async def test_tavily_passages_use_the_reranker():
    text = ("Unrelated navigation text that goes on for a while about nothing.\n\n"
            "Spiders have eight legs, attached to the cephalothorax.\n\n"
            "Another paragraph about the weather in spring and other things.\n\n"
            "How many legs? Eight, in every spider species known.")
    picked = await best_chunks(Fake(), text, "spider legs how many", 1, 2)
    assert picked == ["How many legs? Eight, in every spider species known."]
    # Off or broken: word overlap decides, and still answers.
    assert await best_chunks(Fake(fail=True), text, "spider legs how many", 1, 2)


def test_rest_search_reports_where_the_time_went(tmp_path, monkeypatch):
    from test_bilatu import make_client
    with make_client(tmp_path, monkeypatch, {("degoog", "/api/search"): degoog}, tokens=False) as c:
        r = c.get("/v1/search", params={"q": "spider legs"})
        assert r.status_code == 200
        timing = r.headers["server-timing"]
        assert timing.startswith("backend;dur=") and "rerank;dur=" in timing
        assert c.get("/v1/search", params={"q": "spider legs"}).headers["server-timing"] == "cache"


def test_onnxruntime_telemetry_is_off_before_it_loads(tmp_path, monkeypatch):
    """onnxruntime's 1DS telemetry uploads to Microsoft unless ORT_DISABLE_TELEMETRY is set
    before a session exists."""
    import os
    import sys
    import types

    seen = {}

    class Session:
        def __init__(self, *a, **kw):
            seen["env"] = os.environ.get("ORT_DISABLE_TELEMETRY")

    class Tok:
        @staticmethod
        def from_file(path):
            t = types.SimpleNamespace(enable_truncation=lambda **kw: None, enable_padding=lambda **kw: None)
            return t

    ort = types.ModuleType("onnxruntime")
    ort.SessionOptions = lambda: types.SimpleNamespace()
    ort.InferenceSession = Session
    tok = types.ModuleType("tokenizers")
    tok.Tokenizer = Tok
    monkeypatch.setitem(sys.modules, "onnxruntime", ort)
    monkeypatch.setitem(sys.modules, "tokenizers", tok)
    monkeypatch.delenv("ORT_DISABLE_TELEMETRY", raising=False)
    (tmp_path / "model.onnx").write_bytes(b"")
    r = Reranker(str(tmp_path))
    r._load()
    assert not r.broken
    assert seen["env"] == "1"
