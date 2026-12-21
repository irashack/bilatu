# Research with Bilatu

The MCP `research` tool runs a merged search and reads the highest-ranked
distinct URLs. It returns excerpts from the pages it reads, grouped by source.
Use those excerpts to answer the question and cite the sources. Titles, headings,
and passages can contain untrusted page text.

```json
{
  "query": "How does WAL handle writers and checkpoints?",
  "sources": 3,
  "max_chars": 4500,
  "prefer_domains": ["sqlite.org"]
}
```

`sources` accepts 1–8 and defaults to 3. Bilatu reads up to three pages at a
time within the smaller of `research_deadline` (55 seconds by default) and
`fetch_deadline`. This leaves room for transport overhead on clients with a
one-minute timeout. `max_chars` sets the character budget
for the result, including source metadata and unavailable entries. It defaults
to 12,000, must be at least 512, and is capped by the server's configured
`max_chars`. `fresh` bypasses Bilatu's caches. The publication date bounds
and source preferences follow the [search options](search.md).

Each source has a `url`, `title`, excerpt `markdown`, excerpt `headings`, and
`clipped` and `partial` flags. A redirect can supply `landed` with the retrieved
URL. `clipped` means the excerpt covers only part of the readable page.
`partial` means the page read or overall research was incomplete. Cite the
page behind each statement and distinguish the excerpts' evidence from any
deductions you make.

The tool may return a partial bundle when there are too few results, a page
fails to load, a page has no matching excerpt, or the budget is exhausted.
`unavailable` lists affected URLs and reasons when there is room. Common
reasons include `timeout`, `refused`, `gone`, `no_match`, and `budget`.
A search that reaches the research deadline returns a partial bundle with
`reason: "search_timeout"`. An all-empty or failed search returns a
`search degraded` tool error. Invalid arguments return a tool error. A
missing match or incomplete read cannot establish that a claim is absent.

## Offline comparison

Run from the repository root after installing Bilatu.

```bash
python tests/research_comparison.py --repeats 5
```

The script calls the actual MCP tools in process with synthetic search
responses and page reads. It checks that every mode returns the same three
pages and the three expected answer statements. Each mode starts with a new
Bilatu state. The two configured search backends each take 20 ms in the
fixture, and each page read takes 30 ms. Focused manual fetches get 1,500
characters per page; research has a 4,500-character budget for the bundle.

| MCP workflow | Tool calls | Backend searches | Page reads | Sources / expected statements | Median time | Estimated tokens |
| --- | ---: | ---: | ---: | --- | ---: | ---: |
| Search + serial full fetches | 4 | 1 | 3 | 3 / 3 | 114.5 ms | 8,776 |
| Search + serial focused fetches | 4 | 1 | 3 | 3 / 3 | 120.2 ms | 479 |
| Search + concurrent focused fetches | 4 | 1 | 3 | 3 / 3 | 59.4 ms | 479 |
| Research | 1 | 2 | 3 | 3 / 3 | 60.5 ms | 239 |

The estimates use one token per four UTF-8 bytes, rounded up per tool
request and response text payload. They exclude model output and protocol
envelopes. In this fixture, research used half the estimated tokens of
focused fetches and took about as long as the concurrent workflow. It
made one more backend search. The timings measure in-process tool work and
the simulated delays. They exclude agent inference, network latency, and
real page rendering.
