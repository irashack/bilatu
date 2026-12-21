"""Offline Bilatu benchmark using original synthetic fixtures and in-memory HTTP."""
import argparse
import asyncio
import json
from collections import Counter
from dataclasses import dataclass
from time import perf_counter
from urllib.parse import urldefrag

import httpx

from bilatu import __version__, views
from bilatu.config import Config, Lane
from bilatu.excerpt import excerpt
from bilatu.fetcher import Fetcher
from bilatu.server import State

BUDGETS = (500, 1000, 2000)
FILLER = "General information. "
MANUAL = "https://docs.example/manual"
TOPIC = "https://forum.example/t/gateway-timeout/7"
RETRY = "The retry limit is 12."
PARTIAL_ANSWER = "The gateway timeout is 45 seconds."
RESOURCES = "Retry tips for apprentice gardeners. "
TOPIC_FILLER = "Conversation about hobbies. "
ABSENT = "The timeout can be disabled."


@dataclass(frozen=True)
class Case:
    name: str
    query: str
    url: str
    answer: str
    irrelevant: tuple[str, ...] = ()
    no_match: bool = False
    partial: bool = False


CASES = (
    Case("manual", "retry limit", MANUAL, RETRY, (FILLER.strip(),)),
    Case("resources", "retry limit", "https://docs.example/resources", RETRY, (RESOURCES.strip(),)),
    Case("table", "pear storage temperature", "https://docs.example/storage", "| Pear | 4 C |"),
    Case("code", "activate quartz", "https://docs.example/cli", "quartz activate --safe"),
    Case("no-match", "xylophone", "https://docs.example/manual", "", (FILLER.strip(),), no_match=True),
    Case("partial", "gateway timeout", TOPIC, PARTIAL_ANSWER, (TOPIC_FILLER.strip(),), partial=True),
)

HTML = {
    MANUAL: f"<main><h1>Operations manual</h1><p>Reference for service operators.</p>"
            f"<h2>Settings</h2><p>{FILLER * 150}{RETRY}</p><h2>Appendix</h2>"
            "<p>Document history.</p></main>",
    "https://docs.example/resources":
        f"<main><h1>Service configuration</h1><p>Reference for service operators.</p>"
        f"<h2>Limits</h2><p>{RETRY} The retry limit applies per hour.</p>"
        f"<h2>Resources</h2><p>{RESOURCES * 10}</p>"
        f"<h2>Appendix</h2><p>{FILLER * 150}</p></main>",
    "https://docs.example/storage":
        f"<main><h1>Storage temperature</h1><p>Reference for produce handlers.</p>"
        f"<h2>Fruit</h2><table><tr><th>Fruit</th><th>Temperature</th></tr>"
        f"<tr><th>Pear</th><td>4 C</td></tr></table><h2>Appendix</h2><p>{FILLER * 150}</p></main>",
    "https://docs.example/cli":
        f"<main><h1>Command reference</h1><p>Reference for service operators.</p>"
        f"<h2>Activate</h2><pre><code class='language-sh'>quartz activate --safe</code></pre>"
        f"<h2>Appendix</h2><p>{FILLER * 150}</p></main>",
}
THREAD = "".join(
    f"user{i} | 2024-01-01 12:00:00 UTC | #{i}\n\n"
    f"{PARTIAL_ANSWER if i == 75 else TOPIC_FILLER.strip()}\n\n-------------------------\n\n"
    for i in range(1, 101)
)

# The first provider ranks a mirror twice and puts the manual outside the first five.
MIRROR = "https://mirror.example/guide"
NOISE = [f"https://community.example/thread/{n}" for n in range(4)]
SEARCH = {
    "degoog": [MIRROR, MIRROR + "#install", *NOISE, MANUAL],
    "searxng": [MANUAL, TOPIC, *NOISE],
}
RELEVANT = {MANUAL, TOPIC}


async def run(strategy="fallback"):
    calls = Counter()
    failures = Counter()

    def respond(request):
        host = request.url.host
        calls[host] += 1
        if host in SEARCH:
            return httpx.Response(200, json={"results": [
                {"url": url, "title": "Operations manual" if url == MANUAL else "Gateway advice",
                 "snippet": "Retry limits and gateway timeouts.", "engine": host}
                for url in SEARCH[host]
            ]})
        assert host == "crw" and request.url.path == "/v1/scrape"
        url = json.loads(request.content)["url"]
        data = {"metadata": {"statusCode": 200, "renderedWith": "fixture"}}
        if url == "https://forum.example/raw/7":
            data.update(rawHtml=THREAD, contentType="text/plain")
        elif url == "https://forum.example/raw/7?page=2":
            failures[host] += 1
            raise httpx.ReadTimeout("fixture page two timeout")
        else:
            data.update(rawHtml=HTML[url], contentType="text/html")
        return httpx.Response(200, json={"success": True, "data": data})

    options = {} if strategy == "fallback" else {"search_strategy": strategy}
    cfg = Config((Lane("fixture", crw="http://crw"),), degoog="http://degoog", searxng="http://searxng",
                 lane_search=(), per_domain_interval=0, allow_private_targets=True, **options)
    state = State(cfg)
    await state.client.aclose()
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        state.client = client
        fetcher = Fetcher(cfg, client)
        started = perf_counter()
        rows = await state.search("service retry limit and gateway timeout", 5)
        urls = [urldefrag(row["url"])[0] for row in rows[:5]]
        search = {
            "relevant_top_five": len(RELEVANT.intersection(urls)),
            "duplicate_rate_top_five": (len(urls) - len(set(urls))) / len(urls) if urls else 0,
            "urls": [row["url"] for row in rows[:5]],
            "output_bytes": len(json.dumps(rows, ensure_ascii=False).encode()),
            "latency_ms": round(1000 * (perf_counter() - started), 3),
        }
        pages = {}
        for case in CASES:
            started = perf_counter()
            page = await fetcher.fetch(case.url, fresh=True)
            result = {}
            for budget in BUDGETS:
                text, info = excerpt(page.markdown, case.query, budget, page.title)
                result[budget] = {"answer_retained": case.answer in text if case.answer else None,
                                  "irrelevant_chars": sum(text.count(s) * len(s) for s in case.irrelevant),
                                  "output_chars": len(text), "no_match": info.get("no_match", False)}
            pages[case.name] = {
                "ok": page.ok, "partial": page.partial, "budgets": result,
                "missing_phrase": views.must_contain(page.markdown, [ABSENT], page.partial)[0]["status"],
                "latency_ms": round(1000 * (perf_counter() - started), 3),
            }
    return {"version": __version__, "strategy": strategy, "search": search, "pages": pages,
            "backend_calls": dict(calls), "backend_failures": dict(failures)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--search-strategy", choices=("fallback", "merge"), default="fallback")
    args = parser.parse_args()
    print(json.dumps(asyncio.run(run(args.search_strategy)), indent=2))
