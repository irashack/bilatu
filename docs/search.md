# Search ranking and filters

With the default `search_strategy = "fallback"`, Bilatu tries Degoog, SearXNG, and
the lane search in configured order. It uses the first backend with eligible
results. Each backend leaves time for the next.

Set `search_strategy = "merge"` in the server TOML to query the configured
backends concurrently. Bilatu combines up to 100 candidates from each backend
under the same `search_deadline`. It keeps successful results when other
backends fail or time out. A search with no results from any backend returns
the usual degraded error. The REST endpoint returns HTTP 503 in that case.

Merge removes common tracking parameters and combines engine attribution
for duplicate URLs. Distinct schemes, hosts, paths, nontracking query
parameters, and fragments can identify different resources. Bilatu adds
`1 / (20 + rank)` for a URL's first appearance in each backend, with ranks
starting at 1. For ties, Bilatu prefers whichever URL appeared first when
interleaving the backend lists in configured order.

## Request options

The MCP `search` tool and `GET /v1/search` accept these options.

| Option | Behavior |
| --- | --- |
| `fresh` | Bypasses the Bilatu search cache and cached engine results pages. |
| `date_from` | Include results published on or after this date. |
| `date_to` | Include results published on or before this date. |
| `include_undated` | Include unknown and conflicting dates when a date bound is set. |
| `prefer_domains` | Boost matching hostnames and their subdomains. Use a list in MCP or repeat the query parameter in REST. |
| `prefer_official` | Boost recognized official sources, including `.gov` hosts and project or vendor documentation hosts such as `docs.python.org` and `learn.microsoft.com`. |

Use `1` for REST booleans. For example, to find recent Python documents and
favor the project's documentation:

```text
GET /v1/search?q=asyncio+tasks&date_from=2025-01-01&prefer_domains=docs.python.org&include_undated=1
```

Use calendar dates in `YYYY-MM-DD` form. Either bound may be omitted. Bilatu
uses explicit publication fields supplied by a backend. Timestamps with
offsets are converted to UTC, and timestamps without offsets are interpreted as
UTC. The normalized day appears as `published_at`. An absent field means the
publication date is unknown. A `null` value means explicit dates conflicted.
Retrieval timestamps and dates mentioned in snippets play no part in filtering.
The lane search currently supplies undated results. Backend coverage therefore
varies. By default, a date filter excludes unknown or conflicting dates. An
otherwise successful search can return an empty list after filtering.

Explicit domain matches rank first, then recognized official sources when
requested, then other results. Preferences remain optional and permit all
sources to appear. With the local reranker enabled, Bilatu chooses candidates
in preference order and reranks within each preference group using the time
left in the search deadline. A source preference is a hostname heuristic.
Use `prefer_domains` for a project or primary source that Bilatu does not
recognize.
