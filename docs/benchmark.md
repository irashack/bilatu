# Bilatu quality benchmark

Run from the repository root with Bilatu and the test dependencies installed.

```sh
python tests/benchmark.py
python tests/benchmark.py --search-strategy merge
pytest -q tests/test_benchmark.py
```

The benchmark sends canned Degoog, SearXNG, and crw responses through Bilatu's search and
fetch paths using an in-memory HTTP transport. All pages and result lists are original
synthetic fixtures under the repository license. The result lists include a documentation
site, a discussion, a fragment duplicate, and distractors. The pages cover an operations
manual with a long paragraph, weakly related resources, a table, an executable command,
a query with no matches, and a Discourse thread whose second page times out.

The JSON report records the distinct relevant URLs in the first five, the fraction of those
slots occupied by duplicates after ignoring URL fragments, and search output size in UTF-8
bytes. For each page, it reports whether the labeled answer survives at 500, 1,000, and
2,000 characters, the excerpt length, and the number of characters from explicitly labeled
distractor phrases that appear in the excerpt. The partial thread also checks that a missing
phrase is reported as unverified. Backend counts include every simulated request and the
simulated timeout. Search latency covers the search call, and page latency covers the
fetch and all three excerpts. Treat those local timings as observations of a single run.

## v0.16.4 baseline and comparison

Baseline source came from the `v0.16.4` tag (`c390046`). To reproduce it with the same
fixtures and Python environment, set `PYTHONPATH` to that revision's `src` directory
when invoking the current benchmark script. The v0.16.4 API supports the default
strategy in this script. The comparison uses the 0.17 development branch.

| Search measure | v0.16.4 fallback | 0.17 fallback | 0.17 merge |
| --- | ---: | ---: | ---: |
| Relevant URLs in top five (2 available) | 0 | 0 | 1 |
| Duplicate rate in top five | 20% | 20% | 0% |
| Backends called | 1 | 1 | 2 |
| Backend failures | 0 | 0 | 0 |
| Output bytes | 726 | 726 | 781 |
| Observed search latency | 0.8 ms | 1.4 ms | 2.0 ms |

Page results below list the values at 500, 1,000, and 2,000 characters in that order.
Across the six cases, the benchmark made seven crw calls, including one simulated
timeout, in each version. Observed page latency ranged from 8–26 ms on the baseline
and 14–42 ms on the comparison runs.

| Extraction measure | v0.16.4 | 0.17 |
| --- | --- | --- |
| Labeled answers retained (out of 5) | 4, 4, 4 | 5, 5, 5 |
| Manual distractor characters | 360, 840, 1,800 | 160, 400, 880 |
| Manual excerpt characters | 490, 994, 1,994 | 312, 564, 1,068 |
| Resources distractor characters | 0, 360, 360 | 0, 0, 0 |
| Resources excerpt characters | 152, 537, 537 | 152, 152, 152 |

The table, code, and partial-discussion answers survived every budget in both versions.
The no-match query used the head/tail excerpt in both versions. The missing phrase on
the partial discussion was unverified in both versions.

Regression tests also exercise login-wall detection, old Reddit URL rewriting, Discourse
raw replies, and the Stack Exchange API route. Markdown cleanup covers prose accidentally
wrapped in untyped fences, standalone code captions, and HTML-marked line numbers.
The table fixtures check that the HTML conversion preserves the header and first column.
For sites where crw omits cells or headers, set `source_html_hosts = ["docs.example"]`
in the server TOML. On those exact hosts Bilatu requests raw HTML from crw on
the first read and converts it locally. This keeps table and code markup available
without fetching the page twice. It can increase transfer and cache size. Data
missing from the original HTML still requires a different source.

## Live checks

The offline fixture results above are reproducible independently of deployed backends.
Use the [deployment smoke tests](../deploy/ci/smoke.sh) for live backend integration.
For a release quality comparison, give each deployment the same search query and page
URL, with a fixed top-five search limit and fetch budgets of 500, 1,000, and 2,000
characters. Record the deployment revision, query, URL, strategy, relevant URLs and
expected answer phrases before running the check. Save returned URLs, answer retention,
response size, request latency and failures, and backend call counts from deployment
logs or metrics. Keep live runs separate from the offline baseline because pages, engines,
and network conditions change. No live quality results are included here.
