"""A few counters in Prometheus' text format, served at GET /metrics. No queries or URLs, only
counts and times."""
from __future__ import annotations

import threading
import time

HELP = {
    "bilatu_searches_total": ("counter", "Searches that reached the backends, by outcome: ok (the first "
                              "backend found results), fallback (a later one did), degraded (none did)."),
    "bilatu_search_backend_answers_total": ("counter", "Search backends' answers, by backend and result "
                                            "(results, empty, failed)."),
    "bilatu_search_last_ok_timestamp_seconds": ("gauge", "When a search last found results (Unix time)."),
    "bilatu_search_last_degraded_timestamp_seconds": ("gauge", "When a search last came back degraded (Unix time)."),
}


class Metrics:
    def __init__(self):
        self._values: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
        self._lock = threading.Lock()

    def inc(self, name: str, **labels: str) -> None:
        key = (name, tuple(sorted(labels.items())))
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + 1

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
            for (n, labels), value in sorted(values.items()):
                if n != name:
                    continue
                tags = ",".join(f'{k}="{v}"' for k, v in labels)
                lines.append(f"{name}{{{tags}}} {value:g}" if tags else f"{name} {value:.3f}" if kind == "gauge"
                             else f"{name} {value:g}")
        return "\n".join(lines) + "\n"
