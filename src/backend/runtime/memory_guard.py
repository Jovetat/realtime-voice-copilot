"""Memory growth governance (5 rules) and Prometheus /metrics exporter."""

from __future__ import annotations

import asyncio
import collections
import resource
import sys
from typing import Any


def get_rss_mb() -> float:
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return usage / (1024 * 1024)
    return usage / 1024.0


class MemoryGuard:
    """Enforces bounded buffers, backpressure dropping, task tracking, and worker drain."""

    def __init__(self, max_calls_per_worker: int = 200) -> None:
        self.max_calls_per_worker = max_calls_per_worker
        self.total_calls_processed = 0
        self.active_calls = 0
        self.dropped_frames = 0
        self.draining = False
        self.latency_samples_ms: collections.deque[float] = collections.deque(maxlen=500)

    def on_call_started(self) -> None:
        self.active_calls += 1
        self.total_calls_processed += 1
        if self.total_calls_processed >= self.max_calls_per_worker:
            self.draining = True

    def on_call_ended(self) -> None:
        self.active_calls = max(0, self.active_calls - 1)

    def record_latency(self, ms: float) -> None:
        self.latency_samples_ms.append(ms)

    def record_dropped_frames(self, count: int = 1) -> None:
        self.dropped_frames += count

    def render_prometheus_metrics(self) -> str:
        rss_mb = get_rss_mb()
        active_tasks = len(asyncio.all_tasks())
        avg_lat = (
            sum(self.latency_samples_ms) / len(self.latency_samples_ms)
            if self.latency_samples_ms
            else 0.0
        )
        max_lat = max(self.latency_samples_ms) if self.latency_samples_ms else 0.0
        lines = [
            "# HELP copilot_active_calls Current active voice copilot sessions",
            "# TYPE copilot_active_calls gauge",
            f"copilot_active_calls {self.active_calls}",
            "# HELP copilot_total_calls Total processed calls by this worker",
            "# TYPE copilot_total_calls counter",
            f"copilot_total_calls {self.total_calls_processed}",
            "# HELP copilot_dropped_frames_total Frames dropped by >500ms backpressure or offline guard",
            "# TYPE copilot_dropped_frames_total counter",
            f"copilot_dropped_frames_total {self.dropped_frames}",
            "# HELP copilot_worker_draining Whether worker has reached graceful recycle threshold",
            "# TYPE copilot_worker_draining gauge",
            f"copilot_worker_draining {1 if self.draining else 0}",
            "# HELP copilot_process_rss_mb Process resident set size in MB",
            "# TYPE copilot_process_rss_mb gauge",
            f"copilot_process_rss_mb {rss_mb:.2f}",
            "# HELP copilot_active_asyncio_tasks Current active asyncio tasks",
            "# TYPE copilot_active_asyncio_tasks gauge",
            f"copilot_active_asyncio_tasks {active_tasks}",
            "# HELP copilot_latency_avg_ms Rolling average inference latency in ms",
            "# TYPE copilot_latency_avg_ms gauge",
            f"copilot_latency_avg_ms {avg_lat:.2f}",
            "# HELP copilot_latency_max_ms Rolling max inference latency in ms",
            "# TYPE copilot_latency_max_ms gauge",
            f"copilot_latency_max_ms {max_lat:.2f}",
        ]
        return "\n".join(lines) + "\n"
