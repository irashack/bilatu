"""A few counters in Prometheus' text format, served at GET /metrics. No queries or URLs, only
counts and times."""
from __future__ import annotations

import threading
import time

FETCH_BUCKETS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 40, 60, 90, 150)

HELP = {
    "bilatu_youtube_captions_total": ("counter", "YouTube caption attempts by lane, tool and outcome."),
    "bilatu_research_duration_seconds": ("histogram", "Research duration by phase: search, read or total."),
    "bilatu_research_requests_total": ("counter", "Research results by outcome: complete, partial, empty or error."),
    "bilatu_research_reads_total": ("counter", "Research page reads started by kind: primary, replacement or hedge."),
    "bilatu_searches_total": ("counter", "Searches that reached the backends, by outcome: ok (the first "
                              "backend found results), fallback (a later one did), merged, degraded (none did)."),
    "bilatu_search_backend_answers_total": ("counter", "Search backends' answers, by backend and result "
                                            "(results, empty, failed, cutoff)."),
    "bilatu_search_last_ok_timestamp_seconds": ("gauge", "When a search last found results (Unix time)."),
    "bilatu_search_last_degraded_timestamp_seconds": ("gauge", "When a search last came back degraded (Unix time)."),
    "bilatu_fetch_requests_total": ("counter", "Fetch callers by outcome and reason."),
    "bilatu_fetch_duration_seconds": ("histogram", "Fetch caller duration, including pacing and shared waits."),
    "bilatu_fetch_cache_total": ("counter", "Fetch cache lookups by result: hit, miss or bypass."),
    "bilatu_fetch_shared_total": ("counter", "Fetch callers that waited on an in-flight fetch."),
    "bilatu_fetch_attempts_total": ("counter", "Fetch backend attempts by lane, tool, outcome and reason."),
    "bilatu_fetch_attempt_duration_seconds": ("histogram", "Fetch backend attempt duration by lane and tool."),
    "bilatu_fetch_fallback_steps_total": ("counter", "Fetch attempts after the first step, by lane and tool."),
}


class Metrics:
    def __init__(self):
        self._values: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
        self._lock = threading.Lock()

    def inc(self, name: str, **labels: str) -> None:
        key = (name, tuple(sorted(labels.items())))
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + 1

    def observe(self, name: str, value: float, **labels: str) -> None:
        keys = [(name + "_bucket", {**labels, "le": f"{bound:g}"}) for bound in FETCH_BUCKETS if value <= bound]
        keys.extend(((name + "_bucket", {**labels, "le": "+Inf"}), (name + "_count", labels)))
        with self._lock:
            for metric, tags in keys:
                key = (metric, tuple(sorted(tags.items())))
                self._values[key] = self._values.get(key, 0.0) + 1
            key = (name + "_sum", tuple(sorted(labels.items())))
            self._values[key] = self._values.get(key, 0.0) + value

    def now(self, name: str) -> None:
        with self._lock:
            self._values[(name, ())] = time.time()

    def get(self, name: str, **labels: str) -> float:
        return self._values.get((name, tuple(sorted(labels.items()))), 0.0)

    def render(self) -> str:
        with self._lock:
            values = dict(self._values)
        lines: list[str] = []
        for name, (kind, text) in HELP.items():
            lines += [f"# HELP {name} {text}", f"# TYPE {name} {kind}"]
            if kind == "histogram":
                groups = {labels for (metric, labels) in values if metric == name + "_count"}
                for labels in sorted(groups):
                    for bound in (*FETCH_BUCKETS, float("inf")):
                        le = "+Inf" if bound == float("inf") else f"{bound:g}"
                        tags = tuple(sorted((*labels, ("le", le))))
                        bucket = name + "_bucket"
                        lines.append(_sample(bucket, tags, values.get((bucket, tags), 0)))
                    for suffix in ("_count", "_sum"):
                        lines.append(_sample(name + suffix, labels, values[(name + suffix, labels)]))
            else:
                for (metric, labels), value in sorted(values.items()):
                    if metric == name:
                        lines.append(_sample(metric, labels, value, gauge=kind == "gauge"))
        return "\n".join(lines) + "\n"


def _escape(label: str) -> str:
    return label.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _sample(name: str, labels: tuple[tuple[str, str], ...], value: float, *, gauge: bool = False) -> str:
    tags = ",".join(f'{k}="{_escape(v)}"' for k, v in labels)
    series = f"{name}{{{tags}}}" if tags else name
    return f"{series} {value:.3f}" if gauge else f"{series} {value:g}"
