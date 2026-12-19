"""Thread-safe Prometheus text-format metrics registry (zero external metrics dependency)."""

from __future__ import annotations

import threading
from collections import defaultdict


class MetricsRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = defaultdict(float)
        self._latencies_ms: list[float] = []

    def inc(self, name: str, value: float = 1.0, **labels: str) -> None:
        key = (name, tuple(sorted(labels.items())))
        with self._lock:
            self._counters[key] += value

    def observe_latency_ms(self, ms: float) -> None:
        with self._lock:
            self._latencies_ms.append(ms)
            if len(self._latencies_ms) > 5000:
                self._latencies_ms = self._latencies_ms[-5000:]

    def get_counter(self, name: str, **labels: str) -> float:
        key = (name, tuple(sorted(labels.items())))
        with self._lock:
            return self._counters.get(key, 0.0)

    def render_prometheus(self) -> str:
        lines: list[str] = [
            "# HELP rellab_requests_total Total HTTP requests handled.",
            "# TYPE rellab_requests_total counter",
            "# HELP rellab_cache_events_total Redis cache hit/miss/fallback counters.",
            "# TYPE rellab_cache_events_total counter",
            "# HELP rellab_transfers_total Ledger transfer outcomes.",
            "# TYPE rellab_transfers_total counter",
        ]
        with self._lock:
            for (name, labels), val in sorted(self._counters.items()):
                if labels:
                    lbl_str = ",".join(f'{k}="{v}"' for k, v in labels)
                    lines.append(f"{name}{{{lbl_str}}} {val:.0f}")
                else:
                    lines.append(f"{name} {val:.0f}")
            lats = sorted(self._latencies_ms)
            count = len(lats)
            total_s = sum(lats) / 1000.0
            p95_s = (lats[int(0.95 * (count - 1))] / 1000.0) if count else 0.0
        lines.extend(
            [
                "# HELP rellab_request_duration_seconds_count Observed request latency count.",
                "# TYPE rellab_request_duration_seconds_count counter",
                f"rellab_request_duration_seconds_count {count}",
                "# HELP rellab_request_duration_seconds_sum Total observed request duration seconds.",
                "# TYPE rellab_request_duration_seconds_sum counter",
                f"rellab_request_duration_seconds_sum {total_s:.6f}",
                "# HELP rellab_request_duration_p95_seconds Rolling p95 request latency seconds.",
                "# TYPE rellab_request_duration_p95_seconds gauge",
                f"rellab_request_duration_p95_seconds {p95_s:.6f}",
                "",
            ]
        )
        return "\n".join(lines)
