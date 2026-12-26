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
| `include_domains` | Return only results on these hostnames and their subdomains (up to 20). |
| `exclude_domains` | Leave out results on these hostnames and their subdomains (up to 20). |
| `news` | Search news instead of the web (`news=1` in REST). |
| `prefer_domains` | Boost matching hostnames and their subdomains. Use a list in MCP or repeat the query parameter in REST. |
| `prefer_official` | Boost recognized official sources, including `.gov` hosts and project or vendor documentation hosts such as `docs.python.org` and `learn.microsoft.com`. |

Use `1` for REST booleans. For example, to find recent Python documents and
favor the project's documentation:

```text
GET /v1/search?q=asyncio+tasks&date_from=2025-01-01&prefer_domains=docs.python.org&include_undated=1
```

Use calendar dates in `YYYY-MM-DD` form, or a time before today such as `7d`, `2w`, `3mo` (30 days
each) or `1y`. Either bound may be omitted. With a
bound, Bilatu asks the engines for that range: Degoog's custom range, DuckDuckGo's
date filter in the lane search, and the smallest SearXNG window that holds it. Many
engines ignore a range, so each result is then checked by its own day, which appears
as `published_at`. The day comes from the first of these that is present:

1. A publication field supplied by a backend. Timestamps with offsets are converted
   to UTC, and timestamps without offsets are interpreted as UTC. A `null` value
   means these fields conflicted.
2. The date an engine prints before a snippet and sets off with an ellipsis or a
   middle dot, such as `Dec 4, 2026 ...` or `6 days ago ·` (`date_source: "snippet"`).
3. A full date in the URL's path, such as `/2026/12/14/` (`date_source: "url"`).

A result with none of these is undated. An undated DuckDuckGo result from a page
limited to the range counts as inside it (`date_source: "engine_range"`), on the
engine's word. DuckDuckGo may go by the day a page last changed. Other undated and
conflicting results are left out unless `include_undated` is set. Retrieval
timestamps and dates in the text of a snippet play no part.

When a date bound leaves fewer results than `limit`, the default strategy adds
results from the next backend for up to 10 seconds. An otherwise successful search
can return an empty list after filtering.

Explicit domain matches rank first, then recognized official sources when
requested, then other results. Preferences remain optional and permit all
sources to appear. With the local reranker enabled, Bilatu chooses candidates
in preference order and reranks within each preference group using the time
left in the search deadline. A source preference is a hostname heuristic.
Use `prefer_domains` for a project or primary source that Bilatu does not
recognize.

`include_domains` and `exclude_domains` are filters, checked on every result. Up to four included
hostnames also go to the engines as `site:` terms, so an engine can look for more pages there. When
a filter leaves fewer results than `limit`, the default strategy adds results from the next backend,
as it does for dates. An empty list means the engines answered and nothing matched the filter. Search
again without it before concluding that the information does not exist. The MCP `research` tool
takes both options too.
