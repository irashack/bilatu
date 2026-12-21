"""Compare offline MCP research latency against the v0.17.0 release."""
import argparse
import asyncio
import io
import json
import logging
import os
import subprocess
import sys
import tarfile
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

import httpx

BASELINE = "v0.17.0"
REPO = Path(__file__).resolve().parents[1]
QUERY = "WAL writer checkpoint and shared memory requirements"
FACTS = (
    "WAL permits only one writer at a time.",
    "A checkpoint copies WAL changes into the database file.",
    "WAL requires shared memory on the same host.",
)
FAST_SEARCH = 0.02
FAST_PAGE = 0.03
SLOW = 0.5
HARD_DEADLINE = 0.6
PACE = 0.02
TUNING = {"research_search_grace": 0.04, "research_hedge_delay": 0.08}


@dataclass(frozen=True)
class Document:
    url: str
    fact: int
    delay: float | None = FAST_PAGE

    @property
    def title(self) -> str:
        return ("Writers", "Checkpoints", "Deployment")[self.fact]


@dataclass(frozen=True)
class Scenario:
    name: str
    documents: tuple[Document, ...]
    secondary_delay: float = FAST_SEARCH


FAST_DOCUMENTS = (
    Document("https://writers.example/guide", 0),
    Document("https://checkpoints.example/guide", 1),
    Document("https://deployment.example/guide", 2),
)
SCENARIOS = (
    Scenario("fast peers", FAST_DOCUMENTS),
    Scenario("slow secondary search", FAST_DOCUMENTS, secondary_delay=SLOW),
    Scenario("stuck top-three page", (
        Document("https://primary.example/wal", 2, delay=None),
        *FAST_DOCUMENTS,
    )),
    Scenario("same-domain results with slow peer", (
        Document("https://manual.example/writer", 0, delay=SLOW),
        Document("https://manual.example/checkpoint", 1),
        Document("https://manual.example/deployment", 2),
        *FAST_DOCUMENTS,
    )),
)


async def run_scenario(case: Scenario) -> dict:
    from bilatu.config import Config, Lane
    from bilatu.server import build

    options = {key: value for key, value in TUNING.items() if key in Config.__dataclass_fields__}
    cfg = Config(
        lanes=(Lane("fixture", crw="http://fixture-crw"),), degoog="http://fixture-degoog",
        searxng="http://fixture-searxng", allow_private_targets=True, lane_search=(),
        per_domain_interval=PACE, research_deadline=HARD_DEADLINE, **options,
    )
    mcp, state = build(cfg)
    docs = {doc.url: doc for doc in case.documents}
    counts = {"search_requests": 0, "page_requests": 0}

    async def respond(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host in ("fixture-degoog", "fixture-searxng"):
            counts["search_requests"] += 1
            await asyncio.sleep(case.secondary_delay if host == "fixture-searxng" else FAST_SEARCH)
            return httpx.Response(200, json={"results": [
                {"url": doc.url, "title": doc.title, "snippet": "Synthetic WAL manual.",
                 "sources": [host], "engines": [host]}
                for doc in case.documents
            ]})
        if host != "fixture-crw" or request.url.path != "/v1/scrape":
            raise AssertionError(f"unexpected fixture route {request.url}")
        counts["page_requests"] += 1
        doc = docs[json.loads(request.content)["url"]]
        if doc.delay is None:
            await asyncio.Event().wait()
        else:
            await asyncio.sleep(doc.delay)
        markdown = (f"# {doc.title}\n\n{FACTS[doc.fact]}\n\n"
                    + "This guide describes write-ahead logging for database applications. " * 2)
        return httpx.Response(200, json={
            "success": True,
            "data": {"markdown": markdown,
                     "metadata": {"statusCode": 200, "renderedWith": "http", "title": doc.title}},
        })

    await state.client.aclose()
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        state.client = state.fetcher.client = client
        started = perf_counter()
        reply = await mcp.call_tool("research", {"query": QUERY, "sources": 3, "max_chars": 4500})
        elapsed_ms = (perf_counter() - started) * 1000

    payload = json.loads(reply.content[0].text)
    covered = {fact for fact in FACTS if any(fact in source["markdown"] for source in payload["sources"])}
    return {
        "elapsed_ms": elapsed_ms, "covered_facts": len(covered), "sources": len(payload["sources"]),
        **counts, "requests": sum(counts.values()), "partial": payload["partial"],
    }


async def worker(repeats: int, source: Path) -> list[dict]:
    import bilatu

    loaded_from = Path(bilatu.__file__).resolve()
    if not loaded_from.is_relative_to(source):
        raise RuntimeError(f"loaded Bilatu from {loaded_from}, expected a module under {source}")
    results = []
    for case in SCENARIOS:
        samples = [await run_scenario(case) for _ in range(repeats)]
        result = {"scenario": case.name, "median_ms": round(median(s["elapsed_ms"] for s in samples), 1)}
        for key in samples[0]:
            if key == "elapsed_ms":
                continue
            values = sorted({sample[key] for sample in samples})
            result[key] = values[0] if len(values) == 1 else values
        results.append(result)
    return results


def measure(source: Path, repeats: int) -> list[dict]:
    env = {**os.environ, "PYTHONPATH": str(source)}
    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--worker", str(source), "--repeats", str(repeats)],
        cwd=REPO, env=env, check=True, stdout=subprocess.PIPE, text=True,
    )
    return json.loads(result.stdout)


def compare(repeats: int) -> dict:
    with TemporaryDirectory(prefix="bilatu-research-latency-", dir="/var/tmp") as scratch:
        archive = subprocess.run(["git", "archive", BASELINE, "src"], cwd=REPO, check=True, capture_output=True)
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as files:
            files.extractall(scratch, filter="data")
        baseline = measure(Path(scratch) / "src", repeats)
    return {
        "repeats": repeats, "expected_facts": len(FACTS),
        BASELINE: baseline, "working tree": measure(REPO / "src", repeats),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=5, help="Independent runs per case and version")
    parser.add_argument("--worker", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    logging.getLogger("bilatu").setLevel(logging.CRITICAL)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    results = asyncio.run(worker(args.repeats, args.worker)) if args.worker else compare(args.repeats)
    print(json.dumps(results, indent=2))
