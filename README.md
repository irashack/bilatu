<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/brand/logo-dark.svg">
    <img src="docs/brand/logo.svg" alt="Bilatu logo: a red Basque hound's head in a magnifying glass" width="160">
  </picture>
</p>

# Bilatu

**Let your agents search and browse through your VPN, just like you.**

Bilatu is a self-hosted search engine, page reader and browser for AI agents and ordinary apps.
Every request leaves through the VPN exits you already run (Molebridge, gluetun or any proxy),
and when a site turns one exit away, Bilatu tries the next. It speaks MCP to agents, Tavily's and Firecrawl's APIs
to the many tools that already know them, and plain HTTP to everything else. *Bilatu* is Basque
for "search", and the hound in the logo is an *erbi txakur*, the Basque scent hound.

Molebridge is the recommended way to run the exits, not
a requirement: any exit that a crw or trawl can send its traffic through works.

Bilatu doesn't scrape pages itself. It sits on top of open-source tools that each do one job well:

| Job | Backend |
|---|---|
| Search | [Degoog](https://github.com/degoog-org/degoog) metasearch (several engines, merged), or any [SearXNG](https://github.com/searxng/searxng) instance, or both (SearXNG as the fallback); then DuckDuckGo's and Yahoo's own results pages, read through the lanes |
| Read a page | [crw](https://github.com/fastcrw/crw): plain HTTP, a Chrome-fingerprint HTTP tier, [LightPanda](https://github.com/lightpanda-io/browser), then [Camoucat](https://github.com/daijro/camoucat) |
| Pages that resist | [trawl](https://github.com/germondai/trawl), as a fallback |
| Clicks and typing | [camofox-browser](https://github.com/redf0x1/camofox-browser): tabs, accessibility snapshots with element refs |

## Research and ranking

Use the MCP [research tool](docs/research.md) to search and read several sources in
one call. It returns passages, headings, URLs and per-source failures.
Research can start reading before the slowest engine responds and replace a
stalled page with a faster candidate. See the [latency comparison](docs/research-latency.md)
for the effect on source coverage and request counts. The
[offline benchmark](docs/benchmark.md) compares answer retention and search
quality with v0.16.4. Ordinary searches still use the first backend with results
unless you enable [merged search](docs/search.md). Both modes support date
filters and preferred sources.

See [fetch metrics and adaptive routing](docs/fetch.md) for latency, cache hits,
fallbacks and lane selection. Set `adaptive_lanes = false` to use the previous
last-success policy alone. For Linux Docker, the experimental [Molebridge
guard overlay](deploy/guard/README.md) filters destinations at both exits.

## What it adds

- **Lanes.** A lane is one way out: a crw and/or a trawl whose traffic leaves through one exit,
  such as a VPN sidecar, or any HTTP or SOCKS proxy (a Molebridge proxy, gluetun's, anyone's).
  When one lane is refused, Bilatu tries the next, and it remembers per site which lane and
  which tool got through (crw, crw pinned to a browser, trawl, or camofox-browser), so later
  requests start with that step and fall back to the whole ladder when it fails: a site only
  trawl reads doesn't wait out every crw again. Every lane's fast crw is tried before any slow
  trawl (`ladder = "crw-first"`), and each step has its own time cap (`crw_timeout`,
  `trawl_timeout`), so one slow browser can't keep the other lanes from their turn.
- **A Molebridge proxy picks the place.** For a lane through a Molebridge proxy, `location`
  says where connections leave (`se`, `se-got`, a PIA region, `any`), and `session_per_site`
  keeps one server per site for as long as it works (the proxy username
  `<location>.s_<hash of the site>`), so a site sees one visitor rather than a crowd.
- **A success has to hold content.** A page that comes back with a 200 but is empty, only a
  "turn JavaScript on" shell, or a challenge interstitial (Cloudflare, DataDome, PerimeterX,
  Imperva, AWS WAF, Vercel, DDoS-Guard, Anubis and the like) or a short sign-in page ("log in to
  continue", a lone password box) counts as a refusal: Bilatu tries the
  next tool, then the next lane, and never caches it or remembers that lane for the site. Data
  is content however short: a declared type other than HTML (JSON, XML, a feed, plain text), a
  body that parses as JSON, or a browser's view of a text response (an IP echo, a status
  answer). `min_content_chars` (default 64) sets how
  little readable text counts as empty.
- **A few sites have a better door.** old.reddit.com asks every visitor to log in, so its pages are
  read from www.reddit.com (the `note` says so). A Discourse topic (`/t/<slug>/<id>`) loads its
  replies by script, so a plain read gets the first post; Bilatu first asks the forum's own raw
  view (`/raw/<id>`, 100 posts a page, up to 500) through the site's first crw and returns every
  post as a section headed by its number, author and time. When that view doesn't answer as
  Discourse's, the page itself is fetched as usual. A YouTube video (watch, youtu.be, shorts,
  live, embed) comes back with its channel, length, full description and transcript, with a
  timestamp every 30 seconds or so: the caption track the watch page lists (English written by
  people first, then English auto-captions, then any). Each lane reads its own watch page and
  caption track. The browser tries the player API and then the Show transcript panel.
  Bilatu remembers which route delivered timestamped text across videos. If it fails,
  Bilatu tries the other exits and can retry the browser in a fresh session.
  For browser transcripts, `via` is `camofox/youtube` regardless of the description’s source. A failed transcript read is retried on the next fetch.
  A Reddit thread is read in camofox-browser (Reddit refuses its JSON from VPN exits) and returned as a
  comment tree with each comment's author, age and points where shown, after opening a few of
  the largest "more replies" buttons, with a "served N of M" line. A Stack Exchange question
  (Stack Overflow, Super User, Server Fault, Ask Ubuntu, `*.stackexchange.com`) comes from the
  keyless Stack Exchange API: the question, then up to 30 answers by votes, each with its author
  and score and whether it was accepted. When a route fails, the page itself is fetched as
  usual. The idea of per-site routes comes from
  [donsetch](https://github.com/dondai44423/donsetch)'s domain adapters; no code is taken from it.
- **Cookie banners and app shells aren't pages.** A consent manager's banner and preference panel
  (OneTrust, Cookiebot, Didomi and the like) and its CSS are cut from what a fetch returns. When
  they, or a stylesheet, or a client-side app's shell that never rendered (Salesforce Lightning's
  "Loading" frame) are all a tool got back, that counts as a failure too. The lane's crw is asked
  again pinned to a full browser (`render_renderer`, Camoucat), waiting `render_wait_ms` (5000)
  after load; a lane whose crw has no browser sets `render = false`. When every step still gets
  only the shell, Bilatu opens the page in camofox-browser itself and reads its accessibility
  tree, and says so in the result's `note`.
- **Scanned PDFs are read with OCR.** A PDF with no text layer isn't a refusal: every exit
  downloaded it. Bilatu opens it in camofox-browser, takes the PDF Firefox's viewer loaded, and
  reads up to `ocr_max_pages` (15) pages with tesseract (`ocr_lang`, English in the image) in at
  most `ocr_timeout` seconds (60, beyond `fetch_deadline`), for PDFs up to `ocr_max_bytes`
  (25 MB). Each page is rendered at `ocr_max_pixels` (2200) on its longer side, and every OCR
  process runs under a memory limit. Each automatic browser fetch, this one and the fallback
  above, gets a browser context of its own that is closed afterwards, so one caller's cookies
  never reach another's. The result's `note` says "no text layer, OCR'd (9 of 9 pages)", and a page cap that
  cut it short is marked at the end. When OCR can't run, the answer is `ok: false` with
  `reason: "pdf_scanned"` and `blocked: false`, so a caller knows the document exists (Firecrawl's
  scrape answers 422). `bilatu ocr-check` checks the image's OCR tools against a bundled scan, and
  `/healthz` says `"ocr": "on"`, `"off"` or `"missing: ..."`.
- **A fragment of a PDF is never the document.** When crw may not read a PDF (it needs more memory than
  crw's sandbox allows), only the other lanes' crw are asked, and the answer is `ok: false` with
  `reason: "pdf_too_large"`. A browser is no help there: its viewer draws only the first pages. When
  that viewer is all a fetch got, the answer is `reason: "pdf_incomplete"`, naming the PDF's page
  count. Both have `blocked: false`, neither is cached, and Firecrawl's scrape answers 422. A short
  PDF whose every page the viewer drew is read, without the viewer's toolbar.
- **Large pages don't hold up the others.** A page over 200,000 characters is converted to Markdown in
  a child process with a memory limit (768 MiB), so the server goes on answering; a fetch that is
  cancelled or out of time stops its child.
- **Reranking, on your CPU.** With `rerank = true`, a small cross-encoder
  ([ms-marco-MiniLM-L6-v2](https://huggingface.co/cross-encoder/ms-marco-MiniLM-L6-v2),
  Apache-2.0, 23 MB int8 ONNX, baked into the image) reads the top `rerank_candidates` (20) search
  results and returns the best `limit` by how well each answers the query, with that relevance
  (0 to 1, the model's logit through a sigmoid at temperature 4, so strong matches land around
  0.8-0.95 and unrelated ones near 0) as each result's `score`. It scores eight passages at a
  time, one request at a time, and returns its working memory after each run (about 200 MiB
  resident with the model loaded). Tavily's advanced search and `extract` with a `query` use it
  to pick passages too. No paid API, no network. When it is off, missing, slower than
  `rerank_timeout` (3 s) or fails, the search backend's order stands; `/healthz` says which
  (`"rerank": "on"`, `"off"` or `"broken: ..."`). Outside the image, install `bilatu[rerank]`
  and point `rerank_model` at a directory holding `model.onnx` and `tokenizer.json`.
  Bilatu sets `ORT_DISABLE_TELEMETRY=1` before onnxruntime loads, so the runtime's Microsoft
  telemetry stays off: the reranker makes no network connections.
- **An empty search is a failure.** When every search backend fails or finds nothing, the search
  answers with an error, `search degraded`, naming each backend and what it did, not a success
  with no results: the MCP tool fails with that text, `/v1/search` and SearXNG's, Tavily's and
  Firecrawl's search answer 503. A caller knows to retry later rather than take "nothing found"
  as an answer, and a degraded answer is never cached.
- **A search lane that needs no service.** After Degoog and SearXNG, Bilatu reads DuckDuckGo's
  HTML results page and Yahoo's results page itself, both at once, through the lanes (the
  lanes' exits, not the metasearch backend's), and merges them (`lane_search`, on by default; web
  search only). No API key and no account. It is the fallback when the metasearch backend or its
  exit is down, and the only search with neither configured.
- **Metrics.** `GET /metrics` (Prometheus text, no token, counts and times only): searches by
  outcome (`ok`, `fallback`, `merged`, `degraded`), each backend's answers (`results`, `empty`, `failed`),
  and when a search last found results and last came back degraded. `/healthz` shows the last
  search's outcome. Alert on `increase(bilatu_searches_total{outcome="degraded"}[15m])`.
- **A deadline.** One fetch takes at most `fetch_deadline` seconds (90), its wait for a turn at
  the site included. Then the ladder stops and the answer is the usual refusal, with `tried`
  listing what ran and that it ran out of time, so an MCP or Tavily client never hangs. A scanned
  PDF's OCR has its own `ocr_timeout` on top, so such a fetch can take up to the two together.
- **Manners.** One request at a time per site, with a minimum interval between requests. At most 24 page
  reads run at once in all; further ones wait, within their deadline. Pages and
  searches are cached (`fresh` skips the cache). Crawls obey robots.txt. A refusal comes back as a refusal and is never
  retried in a loop.
- **Why a fetch failed.** A failed fetch has a `reason`: `site_blocked` (`blocked: true`) only when
  the site refused every exit and tool; `backend_busy`, `timeout` or `backend_unavailable`
  (`retryable: true`) when the cause was Bilatu's own side, such as a browser pool with no free
  browser, so asking again shortly may work; `gone` when the site answered 404 or 410 with no
  page worth reading (no other exit is asked then; change tracking reports such a page `removed`); `failed` when nothing says whose fault it was. REST
  answers 503 with `Retry-After` for `backend_busy`, 504 for `timeout`, 502 otherwise.
- **Safety.** Targets that resolve to private, loopback or link-local addresses are refused, and
  so is a page whose redirects or browser navigation end on one. The backends resolve names
  themselves, so a name that changes its answer between Bilatu's check and the backend's fetch
  (DNS rebinding) is not caught here: keep the exits' own private addresses unreachable from
  their lanes. Proxy passwords are read from files, and errors drop the URLs and `host:port` of the backends and proxies. Clients authenticate
  with tokens; with no `tokens_file`, everything is open, so set one on any address others can
  reach. A token file with an empty token, a line that is not `name:token` or a repeated token
  stops Bilatu from starting, and so does an empty proxy password, proxy URL or camofox key file.
  Each token gets its own browser context (cookies and sign-ins) for the `browse_*` tools.
  Logs hold timings, counts, site names and failure types, never a search query or a full URL:
  the HTTP client's per-request lines are off unless you pass `--log-requests`, and then their
  query strings are redacted.
  Callers' path patterns get half a second of matching per request; a pattern that runs out of
  time matches nothing.
- **One interface.** The MCP tools and the REST API share one cache and the same backends. MCP
  answers are clipped to `max_chars`; REST `/v1/fetch` returns the whole page unless asked for less.

## Setup and diagnostics

If you already have backends running, install Bilatu with Python 3.12 or later
and run the following from the directory where the server will run.

```sh
pip install .
bilatu --config bilatu.toml setup
bilatu --config bilatu.toml doctor
```

Setup asks for existing VPN-routed services or a dedicated proxy lane, search
providers, secret file paths and optional features. It creates a private TOML
file and refuses to overwrite an existing path. Manual TOML still works.
Doctor reads the configuration and secret files, checks optional tools, and
sends a HEAD request to each configured service without following redirects.
An HTTP 4xx demonstrates connectivity only. Verify proxy routing from the
reader itself. Exit codes are 0 for reachable services, 1 for service or
feature failures and 2 for invalid configuration or missing transport support.

## Quick start

The commands below are the run that was tested on a fresh host (Fedora, rootful Docker Engine 29,
two [PIA](https://www.privateinternetaccess.com/) exits through
[Molebridge](https://github.com/irashack/molebridge) v0.14.5), from installing Docker to the first
search. They now pin Molebridge v0.14.6, which adds `EXIT_MTU` for small paths. Other VPN providers, gluetun, or a plain proxy: [deploy/README.md](deploy/README.md) says
what to change. The first `up` builds crw from source (about 12 minutes); set `CRW_IMAGE`,
`CAMOFOX_IMAGE` and `BILATU_IMAGE` in `.env` to the ghcr.io images to skip the builds.

```sh
sudo dnf config-manager addrepo --from-repofile https://download.docker.com/linux/fedora/docker-ce.repo
sudo dnf install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo systemctl enable --now docker; sudo usermod -aG docker "$USER"   # then log in again
cd ~
curl -fsSLO https://github.com/irashack/molebridge/releases/download/v0.14.6/molebridge-v0.14.6.tar.gz
tar -xzf molebridge-v0.14.6.tar.gz          # .env's MB=../../molebridge-v0.14.6 expects it beside the clone
git clone https://github.com/irashack/bilatu.git && cd bilatu/deploy
cp .env.example .env   # then set: A_SERVER=us_chicago, B_PROVIDER=pia, B_EXIT_IF=pia, B_SERVER=de_berlin,
                       # A_SIDECAR_HOST_RESOLVERS=1.1.1.1, B_SIDECAR_HOST_RESOLVERS=1.1.1.1,
                       # PANEL_USER=<the output of: id -u>:<the output of: id -g>
for x in a b; do
  mkdir -p exit-$x/state/panel exit-$x/state/applier exit-$x/secrets/pia exit-$x/tunnel/wg_confs
  chmod 700 exit-$x/secrets exit-$x/secrets/pia exit-$x/tunnel/wg_confs
  cp resolv.conf.pia exit-$x/resolv.conf
done
mkdir -p exit-b/state/proxy exit-b/secrets/proxy secrets state/bilatu state/degoog
IMAGE=$(awk '/^ *image:/ {print $2; exit}' ../../molebridge-v0.14.6/compose.yaml)
for x in a b; do docker run --rm --user "$(id -u):$(id -g)" -v "$PWD/exit-$x/tunnel/wg_confs:/out" "$IMAGE" prepare-config --pia /out/pia.conf; done
for x in a b; do (umask 077
  read -rp "PIA username: " u && printf '%s' "$u" > exit-$x/secrets/pia/username
  read -rsp "PIA password: " p && printf '%s' "$p" > exit-$x/secrets/pia/password; echo); done
(umask 077; r() { head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n'; }
 r > exit-b/secrets/proxy/password
 printf 'CRW_CRAWLER__PROXY=socks5h://any.s_crw:%s@%s:1080\n' "$(cat exit-b/secrets/proxy/password)" 172.31.250.11 > exit-b/secrets/crw-proxy.env
 printf 'me:%s\n' "$(r)" > secrets/bilatu-tokens
 printf 'DEGOOG_SETTINGS_PASSWORDS=%s\n' "$(r)" > secrets/degoog.env
 r > secrets/camofox-key
 printf 'CAMOFOX_API_KEY=%s\nCRW_RENDERER__CAMOUFOX__API_KEY=%s\n' "$(cat secrets/camofox-key)" "$(cat secrets/camofox-key)" > secrets/camofox.env)
docker compose up -d
curl -s http://127.0.0.1:8080/healthz
curl -s -H "Authorization: Bearer $(cut -d: -f2 secrets/bilatu-tokens)" 'http://127.0.0.1:8080/v1/search?q=linux+kernel'
```

`secrets/bilatu-tokens` holds the token (`me:<token>`) your agents and apps use. Register Bilatu
with an MCP client as a streamable HTTP server at `http://<host>:8080/mcp`, with that token as a
bearer token; in Claude Code, for example:

```sh
claude mcp add --transport http bilatu http://127.0.0.1:8080/mcp --header "Authorization: Bearer <token>"
```

## Have your agent set this up

A coding agent with a shell (Claude Code, Codex and the like) can run the quick start for you.
It needs a Linux host where it may use `sudo` (or one with Docker Engine and the Compose plugin
already installed), and your VPN login, which you type into the prompts yourself so it never
enters the agent's context. Paste this into the agent:

> Set up Bilatu (https://github.com/irashack/bilatu) on this machine. Follow the README's
> "Quick start" and deploy/README.md: install Docker Engine and the Compose plugin if they are
> missing, put Molebridge beside the clone, fill in deploy/.env for my VPN provider (ask me which
> provider and which two exit locations I want), create the state and secret directories and the
> random secrets as shown, and run `docker compose up -d` in deploy/. Never read, print or store
> my VPN password: let me type it into the `read -rsp` prompt myself. When it is up, check that
> both exits verified (`docker compose logs exit-a exit-b`), that `/healthz` answers, and that a
> search through `/v1/search` returns results. Then register Bilatu with yourself as an MCP server
> (streamable HTTP at `http://127.0.0.1:8080/mcp`, the token from deploy/secrets/bilatu-tokens
> as a bearer token) and show me one search through the MCP `search` tool. If any step fails,
> stop and tell me which step and the error, rather than working around it.

## Interfaces

MCP (streamable HTTP at `/mcp`, or `bilatu stdio`):

| Tool | Does |
|---|---|
| `search(query, limit, fresh, …)` | Results with titles, URLs, snippets, engines and available publication dates. See [filters](docs/search.md) |
| `research(query, sources, max_chars, …)` | Read ranked sources and return cited excerpts within one budget |
| `fetch(url, fresh, max_chars, query, toc, section, must_contain, offset, include_links)` | The page as markdown (or the sections that answer `query`, its table of contents, one section, a phrase check or its links), or why every lane refused it |
| `crawl(url, limit, depth, query, max_chars, include_paths, exclude_paths)` | Several pages of a site: `pages`, the crawl's `status`, and `partial` when it did not finish. With `query`, pages without a match come without text, and long pages as the sections that answer it |
| `map_site(url, limit, search)` | A site's links; `search` keeps those with one of its words in their URL, best match first. `partial: true` and a `note` when not every link was seen |
| `browse_open`, `browse_act`, `browse_snapshot`, `browse_read`, `browse_screenshot`, `browse_close` | A real browser tab. See [browser tabs](docs/browser.md) |

REST (for apps):

| Endpoint | Returns |
|---|---|
| `GET /v1/search?q=` | JSON results (`&fresh=1` skips the cache), or `degraded` and `error` with status 503 when every search backend failed or found nothing |
| `GET /v1/fetch?url=` | JSON with `markdown`, or `blocked`/`reason`/`error`/`tried` and status 502 (503 when Bilatu's backends are busy, 504 out of time) |
| `GET /v1/raw?url=` | The page as the site sent it, with its content type. A feed reader can subscribe to `…/v1/raw?url=<feed>` |
| `GET /healthz` | Liveness, no token; `search` is the last search's outcome |
| `GET /metrics` | Prometheus counters and histograms, no token |

Fetched Markdown pages are tidied to drop skip links, share and ad lines, empty-alt images, menu link farms, copy-button text, and empty or link-only "related" sections.

For MCP `fetch` and REST `GET /v1/fetch`, pass `query` (the question you are reading the page for)
and `max_chars` (for example, `8000`) to receive matching sections in page order with gaps marked.
With just a character limit, Bilatu keeps the start and end of the page. Firecrawl-compatible
`POST /v1/scrape` and `/v2/scrape` accept the same options in JSON as `query` and `maxChars`
(`max_chars` also works). The response includes an `excerpt` field describing the selection.

More ways to read less (MCP `fetch` and `GET /v1/fetch`):

- `toc` (`toc=1` in REST) lists the page's headings, each with a section id (`s1`, `s2`, …; `s0`
  is the text before the first heading), its level and its size in characters.
- `section` returns one section by id, or by its heading's text, with its subsections
  (clipped to `max_chars`, start and end kept).
- `must_contain` takes up to 8 phrases (REST: repeat `must_contain=`). Each comes back with a
  `status`, its `count`, the `sections` it is in and up to three `excerpts`. A phrase not found is
  `absent` when Bilatu read the whole page and `unverified` when it read part of it (`partial`:
  Reddit replies it did not open, OCR pages it did not reach, answers past the first 30, the rest of a
  paywalled article). It comes with the `closest` passage, when one holds at least half its words.
  Phrases match literally, ignoring case, runs of whitespace, emphasis and the style of quotes and
  dashes, and a number matches as a whole (`30` is not in `300`). They are not regular expressions, so
  a caller's pattern can't tie up the server. A phrase over 200 characters is `unverified`, not checked
  by its start. Asked alone, `must_contain` returns only the
  findings; add `query`, `section` or `max_chars` to get text too.
- `offset` reads a long text without headings (a transcript) in windows of `max_chars`: pass the
  `next_offset` each answer gives, until there is none. With `section`, it counts within the section.
- `include_links` (`include_links=1` in REST) lists the links in the page's text, up to 100, each once.
  Asked alone, it returns only them.

`partial: true` says that only part of the page was read, and `note` why: a paywall or sign-up wall after
the first paragraphs, a video without its transcript, a thread without all its comments. `landed` is the
address a redirect led to. Text that a page's own markup hides (`display: none`, zero-size, invisible
characters) is dropped where Bilatu converts the HTML itself, except in tabs and accordions marked as such.

GitHub's "You signed in with another tab or window" session banners and signed-out comment
controls are cut from fetched pages. The ideas for these views come from donsetch; no code is
taken from it.

Tavily-compatible (for apps and agent frameworks that already speak Tavily: LibreChat,
LangChain, Open WebUI, the `tavily-python` and `@tavily/core` clients and the like). Set the
client's base URL to Bilatu (`http://bilatu:8080`, no path) and its API key to a Bilatu token:

| Endpoint | Does |
|---|---|
| `POST /search` | Tavily's search: `query`, `max_results` (0-20), `topic` (`news` searches news), `include_domains` / `exclude_domains` (and `include_domains_mode`), `search_depth` (`advanced` reads each result and returns its most relevant passages as `content`; `chunks_per_source`; each result's `content_source` says `page` or `snippet`), `include_raw_content` (`markdown` or `text`), `include_favicon` |
| `POST /extract` | Up to 20 `urls` read through the lanes, as `markdown` or `text` (`format`); `include_images`; `query` keeps the most relevant passages. Pages no lane returned are in `failed_results` |
| `POST /crawl` | A site from `url`: `max_depth` (up to 3), `limit` (up to 50), `select_paths` / `exclude_paths` (regular expressions, up to 20 of 200 characters each), `select_domains` / `exclude_domains`, `allow_external`, `format`. A crawl that failed answers 502, one that ran out of time 504, and 429 when the token's two crawls (or the server's four) are still running after 30 s |
| `POST /map` | Up to `limit` of the site's links, with the same filters. Bilatu asks crw's map for no more than it needs; a large site can take minutes, so crw stops after about two thirds of `timeout` (30 s) and the answer is the links found by then. When there are none, it is the links on the page itself, read in the time left. `partial` and `warning` say when not every link was seen |

```python
from tavily import TavilyClient
client = TavilyClient(api_key="<a Bilatu token>", api_base_url="http://bilatu:8080")
client.search("linux kernel release", search_depth="advanced")
```

The key may come as `Authorization: Bearer` or as `api_key` in the JSON body. A request may be 1 MiB long with
the key in the header and 128 KiB without. Errors use
Tavily's shape (`{"detail": {"error": ...}}`, with 400, 401, 413, 502, or 503 for a degraded search). What Bilatu has no
counterpart for is accepted and left out: `include_answer` returns `"answer": null` (Bilatu runs
no language model), `include_images` returns an empty list, crawl `instructions` and time filters
are ignored, and `include_usage` reports zero credits.

Firecrawl-compatible (a drop-in for Firecrawl's SDKs, `firecrawl-py` and `@mendable/firecrawl-js`,
and for tools that take a self-hosted Firecrawl URL). Set the client's API URL to Bilatu
(`http://bilatu:8080`, no path) and its API key to a Bilatu token. Both API versions are served:

| Endpoint | Does |
|---|---|
| `POST /v1/scrape`, `/v2/scrape` | One page read through the lanes: `formats` `markdown`, `html`, `rawHtml`, `links` (names or v2's `{"type": ...}` objects), `timeout` in milliseconds (up to 110 s), v2's `maxAge: 0` reads it fresh. `metadata` carries `title`, `description`, `language`, `sourceURL`, `url` and `statusCode` |
| `POST /v1/search`, `/v2/search` | Search: `query`, `limit` (up to 20), `sources` `web` and `news`, `includeDomains` / `excludeDomains`, `timeout` in milliseconds for the whole search; `scrapeOptions.formats` also reads each result. v1 answers with one list (web, then news), v2 with `data.web` and `data.news` |
| `POST /v1/map`, `/v2/map` | Up to `limit` (1000) of the site's links; `search` keeps the links that match it, best first; `includeSubdomains`. `warning` says when not every link was seen |
| `POST /v1/crawl`, `/v2/crawl` | Starts a crawl (`limit` up to 50 pages, `maxDepth` or v2's `maxDiscoveryDepth` up to 3, `includePaths` / `excludePaths` as regular expressions (up to 20 of 200 characters each), `allowExternalLinks`, `allowSubdomains`, `scrapeOptions.formats` `markdown` and `links`) and answers with its `id`; `GET /v1/crawl/<id>` (or v2) gives its status and pages, `DELETE` cancels it. `partial` and `warning` say when the path filter ran out of time. The path and host options filter the pages crw finds rather than steering its crawl. Only the token that started a crawl can read or cancel it; finished crawls are kept for an hour. A token keeps up to 12 million characters of them (its newest whatever its size), and the server 100 crawls: past that, the oldest go first, of the token that has the most. At most four crawls run at once and at most two per token, counted with those of the MCP tool and of Tavily's `/crawl` |

```python
from firecrawl import Firecrawl
fc = Firecrawl(api_key="<a Bilatu token>", api_url="http://bilatu:8080")
fc.scrape("https://example.org", formats=["markdown"])
```

Errors use Firecrawl's shape (`{"success": false, "error": ...}`): 400 for a bad request or a
refused address, 401, 403 when every lane was refused (a blocked page), 408 when it ran out of
time, 413 for a request over 1 MiB, 429 for too many crawls at once, 501 when the server has no backend for it, 502 when no
lane returned the page, 503 (with `Retry-After`) when Bilatu's fetch backends are busy or every search backend failed or found nothing (a v2 search for
`web` and `news` where only one found something answers with it and a `warning`). The messages are fixed: what a backend said stays in Bilatu's log. Formats Bilatu has no
counterpart for (`screenshot`, `json`, `summary` and the like) and page
`actions` are accepted and left out, with a `warning`; usage is reported as zero credits.

**Change tracking** (Firecrawl's `changeTracking` format; a read that was cut short answers 503 and leaves the last
snapshot as it was): a scrape with `{"type":
"changeTracking", "modes": ["git-diff"], "tag": "..."}` in v2's `formats` (v1: the name
`changeTracking` and `changeTrackingOptions`) reads the page fresh, compares its markdown with
the last tracked scrape of that URL and answers `changeTracking` with `previousScrapeAt`,
`changeStatus` (`new`, `same`, `changed`, or `removed` when it now answers 404 or 410) and, in
`git-diff` mode, `diff.text` and `diff.json` as Firecrawl gives them. Same or changed is decided
on the whole page (a hash of its normalized markdown); the copy kept for the next diff stops at
`max_chars`, and when either side was longer the answer adds `diffIncomplete: true`, since the
change may lie past what the diff shows. History is kept per token
and `tag`, in `changes_dir` (by default a `changes` directory beside `state_file`): each token
keeps its 1,000 most recently scraped pages, and a page not scraped for 90 days is forgotten (its
next scrape is `new`). `visibility` is always `visible`, and `json` mode (a language model's field comparison)
is left out with a warning. Run the scrape on a schedule (cron, a feed reader, an agent's task)
to watch a page; Bilatu has no scheduler or webhooks of its own.

SearXNG-compatible, for apps that take a SearXNG URL (Open WebUI, Perplexica and the like):
`GET /search?q=<query>&format=json` (`categories=news` for news) answers in SearXNG's JSON shape.
Give the app `http://anything:<token>@bilatu:8080/search?q=<query>` when it takes only a URL;
HTTP Basic carries the token. Only the first page is served (`pageno` above 1 is empty). A
degraded search answers 503 with each backend's result in `unresponsive_engines`.

Authenticate with `Authorization: Bearer <token>`, or HTTP Basic with the token as the password
(feed readers can send Basic).

## Configuration

```toml
# bilatu.toml
degoog = "http://degoog:4444"     # Degoog's native API
searxng = "http://searxng:8080"   # SearXNG's JSON API (format=json enabled); the fallback when Degoog
                                  # fails or finds nothing, or the only search backend without degoog
lane_search = ["duckduckgo", "yahoo"]   # engines' results pages read through the lanes, after degoog
                                         # and searxng (the default; [] turns it off)
lane_search_timeout = 25       # seconds one engine's results page may take
search_deadline = 60           # seconds one search may take across all backends; a backend with a
                               # fallback after it gets at most half of what is left
changes_dir = "/data/changes"  # Firecrawl change tracking's snapshots (default: beside state_file)
camofox = "http://camofox:9377"
camofox_key_file = "/run/secrets/camofox-key"   # camofox-browser's API key, sent as a Bearer token
per_domain_interval = 2.0      # seconds between requests to one site
fetch_cache_ttl = 900
fetch_deadline = 90            # seconds one fetch may take in all; then a refusal saying so.
                               # A step with steps after it leaves them half of what is left (up to 15 s)
ladder = "crw-first"           # every lane's crw, then every lane's trawl ("lane-first": lane by lane)
crw_timeout = 40               # seconds one step may take before the next step's turn
trawl_timeout = 45
state_file = "/data/state.json"   # per-site lane and tool memory
tokens_file = "/run/secrets/bilatu-tokens"   # name:token lines
cache_max_bytes = 134217728    # page cache budget in bytes of page text (128 MiB; least recently used go first)
cache_max_page_bytes = 4194304 # a page bigger than this is never cached (4 MiB)
min_content_chars = 64         # fewer readable characters than this: an empty page
rerank = true                  # the local reranker (default off)
render_renderer = "camoufox"   # crw's renderer for an app shell or cookie banner ("": neither the
                               # retry nor the camofox-browser fallback)
render_wait_ms = 5000          # how long that retry waits after load for client-side content
ocr = true                     # scanned PDFs: read in camofox-browser, OCR'd with tesseract
ocr_max_pages = 15
ocr_timeout = 60               # seconds for the download and every page together
ocr_max_bytes = 25000000
ocr_max_pixels = 2200          # each page's longer side when rendered for OCR
ocr_lang = "eng"               # tesseract languages installed in the image

[[lanes]]
name = "vpn-a"                 # tried first: tools inside a VPN sidecar's namespace
crw = "http://lane-a:3000"
trawl = "http://lane-a:8191"
# crw_key_file = "/run/secrets/crw"       # matches the server's [auth] api_keys
# trawl_key_file = "/run/secrets/trawl"   # when a bearer-auth gateway protects trawl

[[lanes]]
name = "mullvad-se"            # a Molebridge proxy-only exit
crw = "http://crw-b:3000"      # a crw whose own config sends it through the proxy (optional)
trawl = "http://trawl-p:8191"  # a trawl run with SCRAPE_MIN_TIER=4, handed the proxy per request
proxy = "socks5h://exit-b:1080"   # socks5h: names resolve at the far end. trawl can't log in to
                                  # SOCKS, so it is handed http://... at the same address
                                  # (Molebridge serves both on one port)
proxy_password_file = "/run/secrets/proxy-b-password"
location = "se"                # where connections leave
session_per_site = true        # one server per site: se.s_<hash>
render = false                 # its crw has HTTP tiers only: no rendered retry

[[lanes]]
name = "gluetun"               # any HTTP or SOCKS proxy works the same way
trawl = "http://trawl-p:8191"
proxy = "http://gluetun:8888"
```

crw refuses a proxy on a private address when it is handed one per request, so a proxy lane's
crw is a crw configured with that proxy itself (`proxy` under `[crawler]` in its config; a
Molebridge proxy wants the username and password in that URL), or the lane leaves crw
out and uses trawl alone. The older `trawl_proxy_file` (a file holding the whole proxy URL)
still works.

A proxy lane's trawl must start at its last tier (`SCRAPE_MIN_TIER=4` in its environment).
trawl hands the per-request proxy to most tiers, but its cheaper ones can open a page in the
browser pool's shared context, which has no proxy, so the page leaves directly. From tier 4,
every page goes through the proxy it is handed or is refused. Such a trawl can't serve a lane
without a proxy, so Bilatu refuses a config where a proxy lane and a direct lane share a trawl.
The proxy lanes can share one trawl, since each request carries its own proxy.

Firefox in trawl also makes requests of its own that no page asked for: update checks
(`aus5.mozilla.org`) and media-plugin downloads (OpenH264, Widevine from
`update.googleapis.com`). The per-request proxy doesn't carry them, so they leave directly. The
stack's trawls turn them off through trawl's `USER_PREFS` (a JSON object of Firefox prefs:
`app.update.disabledForTesting`, `media.gmp-*` and `media.eme.enabled`, as in
[`deploy/compose.yaml`](deploy/compose.yaml)). Where only a proxy may leave, also give
`USER_PREFS` a browser-wide proxy (`network.proxy.type` 1, with `network.proxy.http`/`ssl` and
their ports) for anything else. A page's per-request proxy still takes precedence, and the smoke
run ([`deploy/ci`](deploy/ci)) checks both.

camofox-browser 2.5.0 asks for its API key only on the routes that change something:
`GET /tabs`, a tab's snapshot and its screenshot answer anyone who reaches the port. That
includes every process in its network namespace, and any page its browser loads (through a
redirect, or a name rebound to 127.0.0.1). The `camofox` workflow
(`.github/workflows/camofox.yml`) builds `bilatu-camofox`: upstream's image plus a preload
([`deploy/camofox`](deploy/camofox)) that asks for the key on every route but `GET /health`,
and one that keeps query strings and fragments out of its log (camofox-browser logs each new
tab's full URL, so a search page's query would land in your logs).
Run it with `CAMOFOX_AUTH_MODE=required` and `CAMOFOX_API_KEY`, and give the same key to
Bilatu (`camofox_key_file`) and to crw's Camoucat tier (`api_key` under
`[renderer.camoufox]`, or `CRW_RENDERER__CAMOUFOX__API_KEY`, crw 0.52 or later).

Run `bilatu serve --host 0.0.0.0 --port 8080`, or `bilatu stdio` for a local MCP client.

To bring up Bilatu with everything it sits on behind your own VPN exits, use
[the stack](deploy/README.md): one `docker compose up`, on Molebridge or on gluetun.

crw's Camoucat tier is an opt-in cargo feature that official crw images leave out. The stack
builds it from upstream's release tag with upstream's own Dockerfile and `--features
cdp,impersonated,camoufox` (a long Rust build, once), as the `crw` workflow
(`.github/workflows/crw.yml`) does; any build of crw with that feature works (`CRW_IMAGE`).

Camoucat was called Camoufox until December 2026. crw and camofox-browser kept their names for
it, so the identifiers above are theirs and stay as they are: crw's `camoufox` feature, renderer
and `[renderer.camoufox]` table, camofox-browser's `CAMOFOX_*` variables, and Bilatu's own
`camofox_key_file`, `render_renderer = "camoufox"` and `bilatu-camofox` image, which name them.

## Responsible use

Bilatu fetches what a person's browser could fetch, at a person's pace. Respect the terms of the
sites you read. Bilatu doesn't log in for you, and it doesn't get around paywalls. Some backends,
trawl in particular, can pass browser challenges; whether you enable them is your decision, and
so is the responsibility for how you use them. The lane search reads DuckDuckGo's and Yahoo's
public results pages only when the metasearch backends find nothing, paced like any other site;
`lane_search = []` turns it off if their terms don't suit your use.

## Checking YouTube transcripts

Set `BILATU_LIVE_URL` to the running server’s base URL and supply its bearer token through
`BILATU_LIVE_TOKEN` if required. Run `python -m pytest -q tests/test_youtube_live.py` with the
test dependencies installed. It requests two fresh videos and checks for timestamped text.
To check other videos, set `BILATU_LIVE_VIDEOS` to space-separated video IDs.

## How it's made

Bilatu is written by AI coding agents, mainly Anthropic's Claude, with OpenAI's Codex for some
of the work, under its maintainer's direction. The maintainer decides what it does and how it
behaves, and runs it on their own network; the agents write the code, the tests and these docs,
and review each other's changes. A change merges only once CI passes: the unit tests, the
stack's Compose check and a smoke run through a proxy lane, and, for images, the checks each
image workflow runs before it pushes. The stack in `deploy/` was also run on real hosts with
real VPN exits; [what has been tested](deploy/README.md#what-has-been-tested) says exactly
what was checked and what wasn't. The logo was drawn with an image model from the maintainer's
brief and photos of the breed, then traced to SVG. Bug reports and pull requests are welcome.

## License

MIT. The backends keep their own licenses (Degoog, crw, LightPanda and trawl are AGPL-3.0,
Camoucat MPL-2.0, camofox-browser MIT). Bilatu talks to them over HTTP and includes none of
their code.
