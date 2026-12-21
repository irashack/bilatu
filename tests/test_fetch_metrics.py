"""Fetch measurements and lane selection under reproducible backend conditions."""
import httpx

from bilatu.backends import BACKEND_BUSY, Page
from bilatu.config import Lane
from bilatu.fetcher import Fetcher
from bilatu.lane_history import PROBE_INTERVAL, SAMPLES, WINDOW, LaneHistory
from bilatu.metrics import Metrics

from test_bilatu import cfg, crw_blocked, crw_ok


async def test_fetch_metrics_count_callers_attempts_and_fallbacks():
    def respond(request):
        if request.url.host == "pia-crw":
            return crw_blocked(request)
        return crw_ok()(request)

    lanes = (Lane("pia", "http://pia-crw"), Lane("nord", "http://nord-crw"))
    metrics = Metrics()
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        fetcher = Fetcher(cfg(lanes=lanes), client, metrics)
        url = "https://private-test-site.example/a?example=query-value"
        assert (await fetcher.fetch(url)).ok
        assert (await fetcher.fetch(url)).ok
        assert (await fetcher.fetch(url, fresh=True)).ok

    assert metrics.get("bilatu_fetch_requests_total", outcome="ok", reason="none") == 3
    assert metrics.get("bilatu_fetch_cache_total", result="miss") == 1
    assert metrics.get("bilatu_fetch_cache_total", result="hit") == 1
    assert metrics.get("bilatu_fetch_cache_total", result="bypass") == 1
    assert metrics.get("bilatu_fetch_attempts_total", lane="pia", tool="crw",
                       outcome="failed", reason="site_blocked") == 1
    assert metrics.get("bilatu_fetch_attempts_total", lane="nord", tool="crw",
                       outcome="ok", reason="none") == 2
    assert metrics.get("bilatu_fetch_fallback_steps_total", lane="nord", tool="crw") == 1
    report = metrics.render()
    assert 'bilatu_fetch_duration_seconds_bucket{le="+Inf",outcome="ok"} 3' in report
    assert 'bilatu_fetch_attempt_duration_seconds_count{lane="nord",tool="crw"} 2' in report
    assert 'bilatu_fetch_attempt_duration_seconds_bucket{lane="nord",le="+Inf",tool="crw"} 2' in report
    assert "private-test-site" not in report and "query-value" not in report
    assert not fetcher.history._history.get(("pia", "crw"))


async def test_adaptive_lanes_improve_observed_latency_and_attempts(monkeypatch):
    import bilatu.fetcher as fetcher_module

    class Clock:
        now = 1000.0

        def monotonic(self):
            return self.now

    clock = Clock()
    monkeypatch.setattr(fetcher_module, "time", clock)
    lanes = (Lane("slow", "http://slow"), Lane("busy", "http://busy"), Lane("fast", "http://fast"))
    recovering = False

    async def fake_one(self, lane, tool, url, raw, site):
        if lane.name == "slow":
            clock.now += 1
        elif lane.name == "busy" and not recovering:
            clock.now += .5
            return Page(url, error="saturated", reason=BACKEND_BUSY)
        else:
            clock.now += .05
        return Page(url, markdown="readable content", via=tool)

    monkeypatch.setattr(Fetcher, "_one", fake_one)
    adaptive = Fetcher(cfg(lanes=lanes), None)
    original = Fetcher(cfg(lanes=lanes, adaptive_lanes=False), None)
    for fetcher in (adaptive, original):
        for lane in lanes:
            if fetcher is adaptive:
                fetcher.history.record(lane.name, "crw", clock.now,
                                       {"slow": 1, "busy": .5, "fast": .05}[lane.name], lane.name != "busy")
        for i in range(5):
            site = f"{i}.example"
            fetcher.memory[site] = "busy" if i % 2 else "slow"
            assert (await fetcher.fetch(f"https://{site}/a")).ok

    def totals(fetcher):
        m = fetcher.metrics
        return (m.get("bilatu_fetch_duration_seconds_sum", outcome="ok"),
                m.get("bilatu_fetch_requests_total", outcome="ok", reason="none"),
                sum(m.get("bilatu_fetch_attempt_duration_seconds_count", lane=lane.name, tool="crw")
                    for lane in lanes))

    adaptive_time, adaptive_ok, adaptive_attempts = totals(adaptive)
    original_time, original_ok, original_attempts = totals(original)
    assert adaptive_time < original_time
    assert adaptive_ok == original_ok == 5
    assert adaptive_attempts / adaptive_ok < original_attempts / original_ok

    recovering = True
    clock.now += PROBE_INTERVAL
    reads = [await adaptive.fetch(f"https://probe-{i}.example/a") for i in range(3)]
    assert any(page.via == "busy/crw" for page in reads)
    assert adaptive.metrics.get("bilatu_fetch_attempts_total", lane="busy", tool="crw",
                                outcome="ok", reason="none") >= 1


def test_lane_history_expiration_bound_location_and_affinity():
    history = LaneHistory()
    a, b = (Lane(name, f"http://{name}") for name in ("a", "b"))
    for i in range(SAMPLES + 10):
        history.record("a", "crw", i, .1, False)
    assert len(history._history["a", "crw"]) == SAMPLES

    def order(lanes, now):
        return history.order(lanes, lambda _: "crw", now)

    assert order([a, b], 30) == [b, a]
    assert order([a, b], 30 + WINDOW) == [a, b]
    history.record("a", "crw", 500, .1, False)
    located = Lane("b", "http://b", location="se")
    assert order([a, located], 500) == [a, located]
    affine = [Lane(name, f"http://{name}", session_per_site=True) for name in ("a", "b")]
    assert order(affine, 500) == affine


def test_lane_history_discovers_unmeasured_peers_without_repeating_the_probe():
    from bilatu.lane_history import DISCOVERY_SAMPLES

    history = LaneHistory()
    a, b = (Lane(name, f"http://{name}") for name in ("a", "b"))
    for i in range(DISCOVERY_SAMPLES):
        assert history.order([a, b], lambda _: "crw", i) == [a, b]
        history.record("a", "crw", i, .7, True)
    assert history.order([a, b], lambda _: "crw", 10) == [b, a]
    history.start("b", "crw", 10)
    assert history.order([a, b], lambda _: "crw", 10) == [a, b]
    history.record("b", "crw", 10.1, .1, True)
    assert history.order([a, b], lambda _: "crw", 11) == [b, a]
