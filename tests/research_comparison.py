"""Compare research with manual MCP calls. Runs offline with synthetic articles."""
import argparse
import asyncio
import json
import logging
from dataclasses import dataclass
from statistics import median
from time import perf_counter

import httpx

from bilatu.backends import Page
from bilatu.config import Config, Lane
from bilatu.server import build

QUERY = "WAL writer checkpoint and shared memory requirements"
BUDGET = 4500
FIXTURES = (
    ("Concurrency", "WAL permits only one writer at a time."),
    ("Checkpoints", "A checkpoint copies WAL changes into the database file."),
    ("Deployment", "WAL requires shared memory on the same host."),
)
PAGES = {
    f"https://manual.example/{heading.lower()}": (heading, answer)
    for heading, answer in FIXTURES
}
APPENDIX = "This appendix lists sample inventories and instructions for completing the training exercise. "


@dataclass
class Counts:
    tool_calls: int = 0
    backend_searches: int = 0
    page_reads: int = 0
    request_tokens: int = 0
    response_tokens: int = 0


def tokens(text: str) -> int:
    """Approximate one token per four UTF-8 bytes, rounded up per payload."""
    return (len(text.encode("utf-8")) + 3) // 4


async def compare_once(mode: str) -> dict:
    counts = Counts()
    config = Config(lanes=(Lane(name="fixture", crw="http://fixture"),), degoog="http://degoog",
                    searxng="http://searx", lane_search=(), max_chars=20_000, per_domain_interval=0)
    mcp, state = build(config)

    async def search_reply(request: httpx.Request) -> httpx.Response:
        counts.backend_searches += 1
        await asyncio.sleep(0.020)
        return httpx.Response(200, json={"results": [
            {"url": url, "title": title, "snippet": "Synthetic manual page.",
             "sources": ["fixture-a"], "engines": ["fixture-b"]}
            for url, (title, _) in PAGES.items()
        ]})

    async def read_page(url: str, **kwargs) -> Page:
        counts.page_reads += 1
        await asyncio.sleep(0.030)
        title, answer = PAGES[url]
        markdown = f"# {title}\n\n{answer}\n\n## Appendix\n\n{APPENDIX * 120}"
        return Page(url=url, title=title, status=200, markdown=markdown, via="fixture")

    async def call(tool: str, arguments: dict) -> list[dict]:
        counts.tool_calls += 1
        counts.request_tokens += tokens(json.dumps({"name": tool, "arguments": arguments}, ensure_ascii=False))
        response = await mcp.call_tool(tool, arguments)
        texts = [item.text for item in response.content]
        counts.response_tokens += sum(tokens(content) for content in texts)
        return [json.loads(content) for content in texts]

    async def fetch(url: str) -> dict:
        args = {"url": url}
        if mode != "serial full fetch":
            args.update(query=QUERY, max_chars=BUDGET // len(PAGES))
        return (await call("fetch", args))[0]

    await state.client.aclose()
    async with httpx.AsyncClient(transport=httpx.MockTransport(search_reply)) as client:
        state.client = client
        state.fetcher.fetch = read_page
        started = perf_counter()
        if mode == "research":
            reply = (await call("research", {"query": QUERY, "sources": len(PAGES), "max_chars": BUDGET}))[0]
            evidence = reply["sources"]
        else:
            rows = await call("search", {"query": QUERY, "limit": len(PAGES)})
            if mode == "concurrent focused fetch":
                evidence = await asyncio.gather(*(fetch(row["url"]) for row in rows))
            else:
                evidence = [await fetch(row["url"]) for row in rows]
        elapsed = (perf_counter() - started) * 1000
    documents = {record["url"]: record["markdown"] for record in evidence}
    facts = sum(answer in documents.get(url, "") for url, (_, answer) in PAGES.items())
    assert set(documents) == set(PAGES), f"{mode} missed a fixture source"
    assert facts == len(PAGES), f"{mode} missed an answer statement"
    return {"mode": mode, "elapsed_ms": elapsed, "sources": len(documents), "answer_statements": facts,
            **vars(counts), "estimated_total_tokens": counts.request_tokens + counts.response_tokens}


async def main(repeats: int) -> None:
    modes = ("serial full fetch", "serial focused fetch", "concurrent focused fetch", "research")
    results = {mode: [] for mode in modes}
    for _ in range(repeats):
        for mode in modes:
            results[mode].append(await compare_once(mode))
    print(json.dumps([
        {**runs[0], "elapsed_ms": round(median(run["elapsed_ms"] for run in runs), 1)}
        for runs in results.values()
    ], indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=5, help="Number of independent runs per mode")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    logging.getLogger("bilatu").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(main(args.repeats))
