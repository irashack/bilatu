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
and when a site turns one exit away, Bilatu tries the next. It speaks MCP to agents, Tavily's API
to the many tools that already know it, and plain HTTP to everything else. *Bilatu* is Basque
for "search", and the hound in the logo is an *erbi txakur*, the Basque scent hound.

Molebridge is the recommended way to run the exits, not
a requirement: any exit that a crw or trawl can send its traffic through works.

Bilatu doesn't scrape anything itself. It sits on top of open-source tools that each do one job well:

| Job | Backend |
|---|---|
| Search | [Degoog](https://github.com/degoog-org/degoog) metasearch (several engines, merged), or any [SearXNG](https://github.com/searxng/searxng) instance, or both (SearXNG as the fallback) |
| Read a page | [crw](https://github.com/fastcrw/crw): plain HTTP, a Chrome-fingerprint HTTP tier, [LightPanda](https://github.com/lightpanda-io/browser), then [Camoufox](https://github.com/daijro/camoufox) |
| Pages that resist | [trawl](https://github.com/germondai/trawl), as a fallback |
| Clicks and typing | [camofox-browser](https://github.com/redf0x1/camofox-browser): tabs, accessibility snapshots with element refs |

## What it adds

- **Lanes.** A lane is one way out: a crw and/or a trawl whose traffic leaves through one exit,
  such as a VPN sidecar, or any HTTP or SOCKS proxy (a Molebridge proxy, gluetun's, anyone's).
  When one lane is refused, Bilatu tries the next, and it remembers per site which lane got
  through, so later requests go there first. Every lane's fast crw is tried before any slow
  trawl (`ladder = "crw-first"`), and each step has its own time cap (`crw_timeout`,
  `trawl_timeout`), so one slow browser can't keep the other lanes from their turn.
- **A Molebridge proxy picks the place.** For a lane through a Molebridge proxy, `location`
  says where connections leave (`se`, `se-got`, a PIA region, `any`), and `session_per_site`
  keeps one server per site for as long as it works (the proxy username
  `<location>.s_<hash of the site>`), so a site sees one visitor rather than a crowd.
- **A success has to hold content.** A page that comes back with a 200 but is empty, only a
  "turn JavaScript on" shell, or a challenge interstitial (Cloudflare, DataDome, PerimeterX,
  Imperva, AWS WAF, Vercel, DDoS-Guard, Anubis and the like) counts as a refusal: Bilatu tries the
  next tool, then the next lane, and never caches it or remembers that lane for the site. Data
  is content however short: a declared type other than HTML (JSON, XML, a feed, plain text), a
  body that parses as JSON, or a browser's view of a text response (an IP echo, a status
  answer). `min_content_chars` (default 64) sets how
  little readable text counts as empty.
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
- **A deadline.** One fetch takes at most `fetch_deadline` seconds (90), its wait for a turn at
  the site included. Then the ladder stops and the answer is the usual refusal, with `tried`
  listing what ran and that it ran out of time, so an MCP or Tavily client never hangs.
- **Manners.** One request at a time per site, with a minimum interval between requests. Pages and
  searches are cached (an empty search result isn't, and `fresh` skips the cache). Crawls obey robots.txt. A refusal comes back as a refusal and is never
  retried in a loop.
- **Safety.** Targets that resolve to private, loopback or link-local addresses are refused. Proxy
  passwords are read from files and scrubbed from errors. Clients authenticate with tokens.
- **One interface.** The MCP tools and the REST API share one cache and one set of limits.

## Interfaces

MCP (streamable HTTP at `/mcp`, or `bilatu stdio`):

| Tool | Does |
|---|---|
| `search(query, limit, fresh)` | Results with title, URL, snippet and engines |
| `fetch(url, fresh, max_chars)` | The page as markdown, or why every lane refused it |
| `crawl(url, limit, depth)` / `map_site(url)` | Several pages of a site / its links |
| `browse_open`, `browse_act`, `browse_snapshot`, `browse_screenshot`, `browse_close` | A real browser tab |

REST (for apps):

| Endpoint | Returns |
|---|---|
| `GET /v1/search?q=` | JSON results (`&fresh=1` skips the cache) |
| `GET /v1/fetch?url=` | JSON with `markdown`, or `blocked`/`error`/`tried` and status 502 |
| `GET /v1/raw?url=` | The page as the site sent it, with its content type. A feed reader can subscribe to `…/v1/raw?url=<feed>` |
| `GET /healthz` | Liveness, no token |

Tavily-compatible (for apps and agent frameworks that already speak Tavily: LibreChat,
LangChain, Open WebUI, the `tavily-python` and `@tavily/core` clients and the like). Set the
client's base URL to Bilatu (`http://bilatu:8080`, no path) and its API key to a Bilatu token:

| Endpoint | Does |
|---|---|
| `POST /search` | Tavily's search: `query`, `max_results` (0-20), `topic` (`news` searches news), `include_domains` / `exclude_domains` (and `include_domains_mode`), `search_depth` (`advanced` reads each result and returns its most relevant passages as `content`; `chunks_per_source`), `include_raw_content` (`markdown` or `text`), `include_favicon` |
| `POST /extract` | Up to 20 `urls` read through the lanes, as `markdown` or `text` (`format`); `include_images`; `query` keeps the most relevant passages. Pages no lane returned are in `failed_results` |
| `POST /crawl` | A site from `url`: `max_depth` (up to 3), `limit` (up to 50), `select_paths` / `exclude_paths` (regular expressions), `select_domains` / `exclude_domains`, `allow_external`, `format` |
| `POST /map` | Up to `limit` of the site's links, with the same filters. Bilatu asks crw's map for no more than it needs; when that fails or outlasts `timeout` (30 s; a large site's sitemap can take minutes), the answer is the links on the page itself |

```python
from tavily import TavilyClient
client = TavilyClient(api_key="<a Bilatu token>", api_base_url="http://bilatu:8080")
client.search("linux kernel release", search_depth="advanced")
```

The key may come as `Authorization: Bearer` or as `api_key` in the JSON body. Errors use
Tavily's shape (`{"detail": {"error": ...}}`, with 400, 401 or 502). What Bilatu has no
counterpart for is accepted and left out: `include_answer` returns `"answer": null` (Bilatu runs
no language model), `include_images` returns an empty list, crawl `instructions` and time filters
are ignored, and `include_usage` reports zero credits.

SearXNG-compatible, for apps that take a SearXNG URL (Open WebUI, Perplexica and the like):
`GET /search?q=<query>&format=json` (`categories=news` for news) answers in SearXNG's JSON shape.
Give the app `http://anything:<token>@bilatu:8080/search?q=<query>` when it takes only a URL;
HTTP Basic carries the token. Only the first page is served (`pageno` above 1 is empty).

Authenticate with `Authorization: Bearer <token>`, or HTTP Basic with the token as the password
(feed readers can send Basic).

## Configuration

```toml
# bilatu.toml
degoog = "http://degoog:4444"     # Degoog's native API
searxng = "http://searxng:8080"   # SearXNG's JSON API (format=json enabled); the fallback when Degoog
                                  # fails or finds nothing, or the only search backend without degoog
camofox = "http://camofox:9377"
camofox_key_file = "/run/secrets/camofox-key"   # camofox-browser's API key, sent as a Bearer token
per_domain_interval = 2.0      # seconds between requests to one site
fetch_cache_ttl = 900
fetch_deadline = 90            # seconds one fetch may take in all; then a refusal saying so
ladder = "crw-first"           # every lane's crw, then every lane's trawl ("lane-first": lane by lane)
crw_timeout = 40               # seconds one step may take before the next step's turn
trawl_timeout = 45
state_file = "/data/state.json"   # per-site lane memory
tokens_file = "/run/secrets/bilatu-tokens"   # name:token lines
min_content_chars = 64         # fewer readable characters than this: an empty page
rerank = true                  # the local reranker (default off)

[[lanes]]
name = "vpn-a"                 # tried first: tools inside a VPN sidecar's namespace
crw = "http://lane-a:3000"
trawl = "http://lane-a:8191"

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
([`deploy/camofox`](deploy/camofox)) that asks for the key on every route but `GET /health`.
Run it with `CAMOFOX_AUTH_MODE=required` and `CAMOFOX_API_KEY`, and give the same key to
Bilatu (`camofox_key_file`) and to crw's Camoufox tier (`api_key` under
`[renderer.camoufox]`, or `CRW_RENDERER__CAMOUFOX__API_KEY`, crw 0.52 or later).

Run `bilatu serve --host 0.0.0.0 --port 8080`, or `bilatu stdio` for a local MCP client.

To bring up Bilatu with everything it sits on behind your own VPN exits, use
[the stack](deploy/README.md): one `docker compose up`, on Molebridge or on gluetun.

crw's Camoufox tier is an opt-in cargo feature that official crw images leave out. The stack
builds it from upstream's release tag with upstream's own Dockerfile and `--features
cdp,impersonated,camoufox` (a long Rust build, once), as the `crw` workflow
(`.github/workflows/crw.yml`) does; any build of crw with that feature works (`CRW_IMAGE`).

## Responsible use

Bilatu fetches what a person's browser could fetch, at a person's pace. Respect the terms of the
sites you read. Bilatu doesn't log in for you, and it doesn't get around paywalls. Some backends,
trawl in particular, can pass browser challenges; whether you enable them is your decision, and
so is the responsibility for how you use them.

## License

MIT. The backends keep their own licenses (Degoog, crw, LightPanda and trawl are AGPL-3.0,
Camoufox MPL-2.0, camofox-browser MIT). Bilatu talks to them over HTTP and includes none of
their code.
