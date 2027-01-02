# Fetch metrics

Bilatu serves Prometheus metrics at `/metrics`. Fetch requests count callers, including callers
served from the cache or a shared request. Fetch attempts count backend work. Attempt and
fallback metrics use configured lane names and fixed tool names. Browser steps use the
`camofox` lane label. Labels carry no target URLs, queries, site names, or caller identifiers.

Compare these across comparable traffic and deadlines:

**Fetch success rate**

```promql
sum(rate(bilatu_fetch_requests_total{outcome="ok"}[5m]))
/
sum(rate(bilatu_fetch_requests_total{outcome!="cancelled"}[5m]))
```

**p95 successful fetch latency in seconds**

```promql
histogram_quantile(0.95, sum by (le) (
  rate(bilatu_fetch_duration_seconds_bucket{outcome="ok"}[5m])
))
```

**Cache hit rate among lookups**

```promql
sum(rate(bilatu_fetch_cache_total{result="hit"}[5m]))
/
sum(rate(bilatu_fetch_cache_total{result=~"hit|miss"}[5m]))
```

`fresh=true` records a bypass. A caller joining a fetch in progress records a cache miss and
increments `bilatu_fetch_shared_total`.

**Fallback attempts per second by lane and tool**

```promql
sum by (lane, tool) (rate(bilatu_fetch_fallback_steps_total[5m]))
```

A fallback is a subsequent attempt in the same backend fetch. Continuation reads, such as
later Discourse pages, count as attempts without incrementing the fallback counter.

**Backend attempts per fetch caller**

```promql
sum(rate(bilatu_fetch_attempts_total[5m]))
/
sum(rate(bilatu_fetch_requests_total[5m]))
```

## VPN lane selection

Bilatu starts from the configured tool order and the site's last successful lane and tool.
Among eligible lanes with the same location and tool, it favors peers that have answered
more reliably and quickly. Bilatu keeps session-affine lanes in their existing order.
It uses up to 16 recent completed samples per lane and tool over five minutes, with a
probe after a deprioritized lane has been idle for a minute. Once a lane has four observations,
Bilatu can also sample a peer with no recent measurements. Backend saturation, service
timeouts, and unavailability count toward lane health. Site refusals and timeouts imposed
by a shorter caller budget do not. The fetch can still try any configured fallback within
the caller's remaining budget.

Set `adaptive_lanes = false` to compare against the configured order and site memory alone.
Compare success rate, p95 latency, and backend attempts per caller alongside cache and shared
request rates.

### YouTube captions

`bilatu_youtube_captions_total` counts attempts by lane, tool and outcome. A direct
read uses the configured lane name and `crw`. The browser has its own network path
and reports `camofox` and `browser`. Only `ok` means timestamped text was read.
`no_player` means the lane did not return the requested player. `no_captions` means
a playable video listed no tracks. Other misses count as `failed`. Each fresh
browser session counts separately.
