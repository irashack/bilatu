"""Firecrawl's changeTracking scrape format: snapshots per token, tag and URL, git-diff mode."""
import json

import httpx
import pytest
from starlette.testclient import TestClient

from bilatu.changes import Snapshots, git_diff, options_of
from test_firecrawl import TOKEN, _app


def page_route(pages):
    """crw answering each scrape with the next page in `pages` ((status, markdown))."""
    seen = []

    def fn(req):
        status, md = pages[min(len(seen), len(pages) - 1)]
        seen.append(json.loads(req.content)["url"])
        return httpx.Response(200, json={"success": True, "data": {
            "markdown": md, "metadata": {"statusCode": status, "renderedWith": "http"}}})
    return fn, seen


PRICES = "# Pricing\n\n" + "Plans for every team, billed monthly or yearly. " * 3 + "\n\nStarter: $9/mo\nPro: $29/mo\n"


def test_options_of():
    assert options_of({"formats": ["markdown"]}, 2) is None
    assert options_of({"formats": ["markdown", {"type": "changeTracking", "modes": ["git-diff"], "tag": "w"}]}, 2) == \
        {"modes": ["git-diff"], "tag": "w"}
    assert options_of({"formats": ["markdown", "changeTracking"],
                       "changeTrackingOptions": {"modes": ["git-diff", "json"]}}, 1) == \
        {"modes": ["git-diff", "json"], "tag": None}


def test_git_diff_shape():
    d = git_diff("# Pricing\nStarter: $9/mo\nPro: $29/mo", "# Pricing\nStarter: $12/mo\nPro: $39/mo")
    assert d["text"] == "@@ -1,3 +1,3 @@\n # Pricing\n-Starter: $9/mo\n-Pro: $29/mo\n+Starter: $12/mo\n+Pro: $39/mo"
    changes = d["json"]["files"][0]["chunks"][0]["changes"]
    assert changes[0] == {"type": "normal", "ln1": 1, "ln2": 1, "content": "# Pricing"}
    assert changes[1] == {"type": "del", "ln": 2, "content": "Starter: $9/mo"}
    assert changes[3] == {"type": "add", "ln": 2, "content": "Starter: $12/mo"}


def test_snapshots_survive_a_restart(tmp_path):
    opts = {"modes": [], "tag": None}
    assert Snapshots(str(tmp_path), 1000).track("t", "https://a.example/", "one", 200, opts)["changeStatus"] == "new"
    again = Snapshots(str(tmp_path), 1000).track("t", "https://a.example/", "one  \n", 200, opts)
    assert again["changeStatus"] == "same" and again["previousScrapeAt"]
    assert Snapshots(str(tmp_path), 1000).track("t", "https://a.example/", "one", 404, opts)["changeStatus"] == "removed"
    assert Snapshots(str(tmp_path), 1000).track("t", "https://a.example/", "one", 404, opts)["changeStatus"] == "same"
    assert Snapshots(str(tmp_path), 1000).track("t", "https://a.example/", "back", 200, opts)["changeStatus"] == "changed"


def test_scrape_tracks_changes(tmp_path, monkeypatch):
    route, seen = page_route([(200, PRICES), (200, PRICES), (200, PRICES.replace("$9", "$12"))])
    routes = {("pia-crw", "/v1/scrape"): route}
    auth = {"Authorization": f"Bearer {TOKEN}"}
    other = {"Authorization": "Bearer fc-other-456"}
    body = {"url": "https://shop.example/pricing",
            "formats": ["markdown", {"type": "changeTracking", "modes": ["git-diff"]}]}
    app = _app(tmp_path, monkeypatch, routes, tokens=f"hermes:{TOKEN}\nother:fc-other-456\n",
               state_file=str(tmp_path / "state.json"))
    with TestClient(app) as c:
        first = c.post("/v2/scrape", json=body, headers=auth).json()
        assert first["success"] and first["data"]["changeTracking"] == {
            "previousScrapeAt": None, "changeStatus": "new", "visibility": "visible"}
        assert "warning" not in first
        second = c.post("/v2/scrape", json=body, headers=auth).json()["data"]["changeTracking"]
        assert second["changeStatus"] == "same" and second["previousScrapeAt"] and "diff" not in second
        third = c.post("/v2/scrape", json=body, headers=auth).json()["data"]["changeTracking"]
        assert third["changeStatus"] == "changed"
        assert "-Starter: $9/mo" in third["diff"]["text"] and "+Starter: $12/mo" in third["diff"]["text"]
        # Each scrape read the page fresh, not from the cache.
        assert len(seen) == 3
        # Another token has its own history; so does a tag.
        assert c.post("/v2/scrape", json=body, headers=other).json()["data"]["changeTracking"]["changeStatus"] == "new"
        tagged = dict(body, formats=["markdown", {"type": "changeTracking", "tag": "daily"}])
        assert c.post("/v2/scrape", json=tagged, headers=auth).json()["data"]["changeTracking"]["changeStatus"] == "new"
        # v1: the format name and changeTrackingOptions; json mode needs a model and is left out.
        v1 = c.post("/v1/scrape", json={"url": "https://shop.example/pricing", "formats": ["changeTracking"],
                                        "changeTrackingOptions": {"modes": ["json"]}}, headers=auth).json()
        assert v1["data"]["changeTracking"]["changeStatus"] == "same" and "markdown" in v1["data"]
        assert "changeTracking mode json" in v1["warning"]
    assert len(list((tmp_path / "changes").glob("*.json"))) == 3


def test_snapshots_are_capped_per_token(tmp_path):
    """One token's tracking can't grow the disk without bound: past the cap its least recently
    scraped snapshots go, and another token's stay."""
    opts = {"modes": [], "tag": None}
    snaps = Snapshots(str(tmp_path), 1000, per_owner=3)
    snaps.track("other", "https://keep.example/", "kept", 200, opts)
    for i in range(5):
        snaps.track("t", f"https://a.example/{i}", "page", 200, opts)
    assert len(list(tmp_path.glob("*.json"))) == 4
    assert snaps.track("t", "https://a.example/0", "page", 200, opts)["changeStatus"] == "new"
    assert snaps.track("t", "https://a.example/4", "page", 200, opts)["changeStatus"] == "same"
    assert snaps.track("other", "https://keep.example/", "kept", 200, opts)["changeStatus"] == "same"
    # The cap holds across a restart, which rebuilds the index from the files.
    again = Snapshots(str(tmp_path), 1000, per_owner=2)
    assert len(list(tmp_path.glob("*.json"))) == 3
    assert again.track("other", "https://keep.example/", "kept", 200, opts)["changeStatus"] == "same"


def test_snapshots_expire(tmp_path, monkeypatch):
    import os
    import time as time_mod
    opts = {"modes": [], "tag": None}
    snaps = Snapshots(str(tmp_path), 1000, max_age=60)
    snaps.track("t", "https://a.example/", "one", 200, opts)
    now = time_mod.time()
    monkeypatch.setattr("bilatu.changes.time.time", lambda: now + 120)
    assert snaps.track("t", "https://a.example/", "one", 200, opts)["changeStatus"] == "new"
    monkeypatch.undo()
    # A snapshot file from before owners were recorded expires by its age on the next start.
    old = tmp_path / ("0" * 40 + ".json")
    old.write_text(json.dumps({"at": "2020-01-01T00:00:00.000Z", "markdown": "x"}))
    os.utime(old, (now - 3600, now - 3600))
    Snapshots(str(tmp_path), 1000, max_age=60)
    assert not old.exists()


def test_snapshots_in_memory_are_capped():
    opts = {"modes": [], "tag": None}
    snaps = Snapshots(None, 1000, per_owner=2)
    for i in range(4):
        snaps.track("t", f"https://a.example/{i}", "page", 200, opts)
    assert len(snaps.memory) == 2


def test_a_change_past_max_chars_is_still_changed(tmp_path):
    """The whole page decides same or changed; only the kept copy (the diff's base) is bounded."""
    opts = {"modes": ["git-diff"], "tag": None}
    snaps = Snapshots(str(tmp_path), 100)
    head = "# Long page\n" + "\n".join(f"line {i}" for i in range(50))
    assert snaps.track("t", "https://a.example/", head + "\nprice: $9", 200, opts)["changeStatus"] == "new"
    same = snaps.track("t", "https://a.example/", head + "\nprice: $9  \n", 200, opts)
    assert same["changeStatus"] == "same"
    out = snaps.track("t", "https://a.example/", head + "\nprice: $12", 200, opts)
    assert out["changeStatus"] == "changed" and out["diffIncomplete"] is True


def test_snapshot_without_a_hash_still_compares(tmp_path):
    """A snapshot written before hashes were kept is compared by its text."""
    opts = {"modes": [], "tag": None}
    snaps = Snapshots(str(tmp_path), 1000)
    key = Snapshots.key("t", None, "https://a.example/")
    snaps.put(key, {"at": "2026-01-01T00:00:00.000+00:00", "markdown": "one"}, "t")
    assert snaps.track("t", "https://a.example/", "one", 200, opts)["changeStatus"] == "same"
    assert snaps.track("t", "https://a.example/", "two", 200, opts)["changeStatus"] == "changed"



@pytest.mark.parametrize("gone_body", ["", "410 Gone", "# Not Found"])
def test_a_tracked_page_that_now_answers_410_is_removed(tmp_path, monkeypatch, gone_body):
    """A gone page usually has an empty or tiny body: that is the site's answer, not a refusal."""
    route, seen = page_route([(200, PRICES), (410, gone_body)])
    trawl_gone = lambda req: httpx.Response(200, json={"html": gone_body, "status": 410, "tier": 1})
    routes = {("pia-crw", "/v1/scrape"): route, ("nord-crw", "/v1/scrape"): route,
              ("pia-trawl", "/scrape"): trawl_gone, ("nord-trawl", "/scrape"): trawl_gone}
    auth = {"Authorization": f"Bearer {TOKEN}"}
    body = {"url": "https://shop.example/old", "formats": ["markdown", {"type": "changeTracking"}]}
    app = _app(tmp_path, monkeypatch, routes, state_file=str(tmp_path / "state.json"))
    with TestClient(app) as c:
        assert c.post("/v2/scrape", json=body, headers=auth).json()["data"]["changeTracking"]["changeStatus"] == "new"
        r = c.post("/v2/scrape", json=body, headers=auth)
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert data["changeTracking"]["changeStatus"] == "removed" and data["metadata"]["statusCode"] == 410
        assert c.post("/v2/scrape", json=body, headers=auth).json()["data"]["changeTracking"]["changeStatus"] == "same"
        # Untracked, the same page is a failure that says the page is gone, not "blocked".
        plain = c.post("/v2/scrape", json={"url": "https://shop.example/old", "maxAge": 0}, headers=auth)
        assert plain.status_code == 502 and "gone" in plain.text


def test_tracking_keeps_the_baseline_when_answers_fail(tmp_path, monkeypatch):
    from bilatu import stackexchange
    from test_routes import ANSWERS, QUESTION, crw_by_url

    answers = stackexchange.answers_api("stackoverflow", "231767")
    pages = {stackexchange.question_api("stackoverflow", "231767"): json.dumps(QUESTION),
             answers: json.dumps(ANSWERS)}
    auth = {"Authorization": f"Bearer {TOKEN}"}
    body = {"url": "https://stackoverflow.com/questions/231767/x", "formats": ["changeTracking"]}
    routes = {(host, "/v1/scrape"): crw_by_url(pages) for host in ("pia-crw", "nord-crw")}
    with TestClient(_app(tmp_path, monkeypatch, routes)) as c:
        # The capped answer list is partial but still a valid baseline.
        first = c.post("/v2/scrape", json=body, headers=auth)
        assert first.json()["data"]["changeTracking"]["changeStatus"] == "new"
        del pages[answers]
        failed = c.post("/v2/scrape", json=body, headers=auth)
        assert failed.status_code == 503 and failed.headers["retry-after"] == "30"
        plain = c.post("/v2/scrape", json={"url": body["url"], "maxAge": 0}, headers=auth)
        assert plain.status_code == 200 and "Bite code" not in plain.json()["data"]["markdown"]
        pages[answers] = json.dumps(ANSWERS)
        restored = c.post("/v2/scrape", json=body, headers=auth)
        assert restored.status_code == 200, restored.text
        assert restored.json()["data"]["changeTracking"]["changeStatus"] == "same"


@pytest.mark.parametrize("removed", [1, 2])
def test_restored_page_diff_remembers_truncation(removed):
    snaps = Snapshots(None, 5)
    opts = {"modes": ["git-diff"]}
    url = "https://shop.example/item"
    snaps.track("t", url, "price: $12", 200, opts)
    for _ in range(removed):
        snaps.track("t", url, "", 410, opts)
    restored = snaps.track("t", url, "price", 200, opts)
    assert restored["changeStatus"] == "changed" and restored["diff"]["text"] == ""
    assert restored["diffIncomplete"] is True
