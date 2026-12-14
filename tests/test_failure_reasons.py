"""Why a fetch failed, the same on every interface: a busy backend is not the site blocking you."""
import json
from pathlib import Path

import httpx
import pytest

from bilatu import server
from bilatu.backends import BACKEND_BUSY, RETRYABLE, SITE_BLOCKED, TIMEOUT, BACKEND_UNAVAILABLE, FAILED
from bilatu.fetcher import Fetcher, summarize

from test_bilatu import cfg, crw_blocked, make_client, transport, trawl_fail
from test_lanes import trawl_saturated

URL = "https://en.wikipedia.org/wiki/Trawling"


def busy_routes():
    """Every crw refused by the site, every trawl's browser pool full."""
    routes = {(h, "/v1/scrape"): crw_blocked for h in ("pia-crw", "nord-crw")}
    routes.update({(h, "/scrape"): trawl_saturated for h in ("pia-trawl", "nord-trawl")})
    return routes


async def test_busy_pool_is_retryable_not_blocked():
    async with httpx.AsyncClient(transport=transport(busy_routes(), [])) as c:
        page = await Fetcher(cfg(), c).fetch(URL)
    assert not page.ok and not page.blocked and page.reason == BACKEND_BUSY
    assert any("saturated" in t for t in page.tried)


async def test_every_step_refused_by_the_site_is_blocked():
    routes = {(h, "/v1/scrape"): crw_blocked for h in ("pia-crw", "nord-crw")}
    routes.update({(h, "/scrape"): trawl_fail for h in ("pia-trawl", "nord-trawl")})
    async with httpx.AsyncClient(transport=transport(routes, [])) as c:
        page = await Fetcher(cfg(), c).fetch("https://walled.example/")
    assert page.blocked and page.reason == SITE_BLOCKED


async def test_mcp_fetch_reports_busy_as_retryable(monkeypatch):
    real = httpx.AsyncClient
    monkeypatch.setattr(server.httpx, "AsyncClient",
                        lambda **kw: real(transport=transport(busy_routes(), []), **{k: v for k, v in kw.items() if k != "transport"}))
    mcp, _ = server.build(cfg())
    out = json.loads((await mcp.call_tool("fetch", {"url": URL})).content[0].text)
    assert out["ok"] is False and out["blocked"] is False
    assert out["reason"] == "backend_busy" and out["retryable"] is True


def test_rest_and_firecrawl_report_busy_as_503(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch, busy_routes(), tokens=False) as client:
        r = client.get("/v1/fetch", params={"url": URL})
        assert r.status_code == 503 and r.headers["retry-after"] == "30"
        assert r.json()["reason"] == "backend_busy" and not r.json()["blocked"]
        r = client.get("/v1/raw", params={"url": URL, "fresh": "1"})
        assert r.status_code == 503 and r.json()["retryable"]
        r = client.post("/v1/scrape", json={"url": URL})
        assert r.status_code == 503 and "busy" in r.json()["error"] and r.headers["retry-after"] == "30"


@pytest.mark.parametrize("causes, reason", [
    ([SITE_BLOCKED, SITE_BLOCKED], SITE_BLOCKED),
    ([SITE_BLOCKED, BACKEND_BUSY], BACKEND_BUSY),
    ([TIMEOUT, BACKEND_UNAVAILABLE], TIMEOUT),
    ([SITE_BLOCKED, BACKEND_UNAVAILABLE], BACKEND_UNAVAILABLE),
    ([SITE_BLOCKED, FAILED], FAILED),
    ([], FAILED),
])
def test_summarize(causes, reason):
    assert summarize(causes) == reason


def test_skill_names_every_retryable_reason():
    """The bundled skill tells agents to abandon blocked sources; it must also tell them that a
    retryable reason is not the site."""
    skill = (Path(__file__).parent.parent / "skills" / "bilatu" / "SKILL.md").read_text()
    assert "retryable: true" in skill
    for reason in sorted(RETRYABLE):
        assert f"`{reason}`" in skill
    assert "retryable: true" in server.INSTRUCTIONS
