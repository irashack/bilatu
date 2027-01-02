"""Opt-in smoke test against a running server, with its normal exits and no cache."""
import os
import re

import httpx
import pytest


@pytest.mark.skipif(not os.getenv("BILATU_LIVE_URL"), reason="needs a running Bilatu server")
@pytest.mark.parametrize("vid", os.getenv("BILATU_LIVE_VIDEOS", "8P4f357Jtts dQw4w9WgXcQ").split())
def test_live_transcript(vid):
    endpoint = os.environ["BILATU_LIVE_URL"].rstrip("/") + "/v1/fetch"
    headers = {}
    if token := os.getenv("BILATU_LIVE_TOKEN"):
        headers["Authorization"] = "Bearer " + token
    response = httpx.get(endpoint, params={"url": f"https://www.youtube.com/watch?v={vid}", "fresh": 1},
                         headers=headers, timeout=120)
    response.raise_for_status()
    page = response.json()
    assert page["ok"] and not page.get("partial"), page.get("note")
    assert re.search(r"^## Transcript \(.+\)\n\n\[\d+:(?:\d\d:)?\d\d\] \S", page["markdown"], re.M)
