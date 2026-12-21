"""Recent backend health, keyed only by configured lane and tool."""
from __future__ import annotations

from collections import deque
from collections.abc import Callable
from itertools import groupby

from .config import Lane

WINDOW = 300.0
SAMPLES = 16
PROBE_INTERVAL = 60.0
DISCOVERY_SAMPLES = 4


class LaneHistory:
    def __init__(self):
        self._history: dict[tuple[str, str], deque[tuple[float, float, bool]]] = {}
        self._last_start: dict[tuple[str, str], float] = {}

    def start(self, lane: str, tool: str, now: float) -> None:
        self._last_start[lane, tool] = now

    def record(self, lane: str, tool: str, now: float, duration: float, success: bool) -> None:
        samples = self._history.setdefault((lane, tool), deque(maxlen=SAMPLES))
        if success and samples and now - samples[-1][0] >= PROBE_INTERVAL:
            samples.clear()
        samples.append((now, duration, success))

    def order(self, lanes: list[Lane], tool_for: Callable[[Lane], str], now: float) -> list[Lane]:
        ordered = []
        # Keep the location order and affinity boundaries from the existing site policy.
        for _, group in groupby(lanes, lambda lane: (lane.location, lane.session_per_site, tool_for(lane))):
            peers = list(group)
            if peers[0].session_per_site or len(peers) == 1:
                ordered.extend(peers)
                continue
            health = {lane.name: self._health(lane.name, tool_for(lane), now) for lane in peers}
            fastest = min((latency for rate, latency, _, _ in health.values()
                           if rate >= .75 and latency is not None), default=None)
            established = any(count >= DISCOVERY_SAMPLES for _, _, _, count in health.values())

            def priority(lane: Lane) -> int:
                success_rate, latency, age, samples = health[lane.name]
                if established and samples == 0 and age >= PROBE_INTERVAL:
                    # Sample an untouched peer after the existing order has had time to settle.
                    return -1
                slow = fastest is not None and latency is not None and latency > fastest * 1.5 + .02
                if success_rate < .75 or slow:
                    # An idle lane gets another turn, even if its previous sample was a failure.
                    return -1 if age >= PROBE_INTERVAL else 1
                return 0

            ordered.extend(sorted(peers, key=priority))
        return ordered

    def _health(self, lane: str, tool: str, now: float) -> tuple[float, float | None, float, int]:
        samples = self._history.get((lane, tool))
        last_start = self._last_start.get((lane, tool), float("-inf"))
        if samples:
            while samples and now - samples[0][0] >= WINDOW:
                samples.popleft()
        if not samples:
            return 1.0, None, now - last_start, 0
        successes = [duration for _, duration, ok in samples if ok]
        latency = sum(successes) / len(successes) if successes else None
        latest = max(samples[-1][0], last_start)
        return len(successes) / len(samples), latency, now - latest, len(samples)
