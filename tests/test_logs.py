import logging

import httpx

from bilatu import logs

from test_bilatu import make_client

SECRET = "rare-hedgehog-diagnosis"


def search_once(tmp_path, monkeypatch):
    def degoog(req):
        return httpx.Response(200, json={"results": [{"title": "Hedgehog", "url": "https://example.org/h",
                                                       "snippet": "spiny", "sources": ["Bing"]}]})
    with make_client(tmp_path, monkeypatch, {("degoog", "/api/search"): degoog}, tokens=False) as client:
        assert client.get("/v1/search", params={"q": SECRET}).status_code == 200
        assert client.get("/v1/search", params={"q": SECRET, "fresh": "1"}).status_code == 200


def test_default_logs_never_hold_the_query(tmp_path, monkeypatch, caplog):
    logs.configure("info")
    caplog.set_level(logging.DEBUG, logger="bilatu")
    search_once(tmp_path, monkeypatch)
    assert "search: backend" in caplog.text   # Bilatu still logs the search's timing
    assert SECRET not in caplog.text and "HTTP Request" not in caplog.text


def test_request_logging_redacts_the_query(tmp_path, monkeypatch, caplog):
    logs.configure("info", log_requests=True)
    try:
        caplog.set_level(logging.INFO)
        search_once(tmp_path, monkeypatch)
        assert "HTTP Request: GET http://degoog/api/search?redacted" in caplog.text
        assert SECRET not in caplog.text
    finally:
        logs.configure("info")


def test_redact_plain_strings():
    assert logs._redact("https://a.example/s?q=x") == "https://a.example/s?redacted"
    assert logs._redact("https://a.example/s") == "https://a.example/s"
    assert logs._redact(7) == 7
