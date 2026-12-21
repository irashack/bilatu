# Offline research latency comparison

Run from the repository root with Bilatu's dependencies installed and the `v0.17.0` tag
available locally.

```bash
python tests/research_latency.py --repeats 5
```

The script extracts the tag's `src` into a temporary directory under `/var/tmp`. It runs the
released and working-tree packages in separate processes, selected through `PYTHONPATH`. Each
sample creates a fresh Bilatu state and calls the actual MCP `research` tool for three sources.
Mock HTTP responses exercise the real search adapters, research scheduler, page fetcher, and
site pacing without network access.

The fixture uses a 600 ms research deadline, 20 ms fast searches and site pacing, and 30 ms
fast page reads. The candidate uses a 40 ms search grace period and an 80 ms hedge delay when
those settings are available. The same query seeks three distinct statements about WAL in all
four scenarios.

| Scenario | Fixture |
| --- | --- |
| Fast peers | Both search backends and all three pages respond quickly. |
| Slow secondary search | The secondary search takes 500 ms and repeats the primary results. |
| Stuck top-three page | The highest-ranked page never responds. Rank four has the missing fact. |
| Same-domain results with slow peer | The three highest-ranked pages share a paced site, and the highest-ranked read takes 500 ms. Other domains have the same three facts. |

Latency is the median in-process MCP call time, including fixture delays. Coverage counts
the expected statements actually present in returned excerpts. Request counts include started
search and page requests, including canceled requests. The script also reports returned
source count and the tool's `partial` flag. If a count or flag varies over the repetitions,
the output lists its observed values. The benchmark has no timing assertions.

## Sample results

Five independent samples per scenario and version on the Product host. Each cell shows
v0.17.0 → candidate. Total requests include search and page requests.

| Scenario | Median latency | Facts covered | Sources | Total requests | Partial |
| --- | ---: | ---: | ---: | ---: | --- |
| Fast peers | 68.4 → 73.3 ms | 3 → 3 | 3 → 3 | 5 → 5 | No → No |
| Slow secondary search | 562.5 → 104.4 ms | 3 → 3 | 3 → 3 | 5 → 5 | No → No |
| Stuck top-three page | 602.9 → 143.3 ms | 2 → 3 | 2 → 3 | 5 → 6 | Yes → No |
| Same-domain results with slow peer | 602.4 → 174.2 ms | 2 → 3 | 2 → 3 | 4 → 6 | Yes → No |

Both versions started two search requests in every scenario. The candidate's additional
requests in the stuck-page and same-domain cases were page reads. The fixture measures the
scheduling changes with controlled delays. Real backend timings and overlap can differ.
