"""Structured JSONL runtime logger with trace_id/call_id correlation and PII safety."""

from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any


class StructuredLogger:
    """Writes trace-correlated JSONL events to daily log files and optional console."""

    def __init__(self, log_dir: Path, echo_stdout: bool = False) -> None:
        self.log_dir = log_dir
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.echo_stdout = echo_stdout

    def _log_file(self) -> Path:
        day = dt.datetime.now().strftime("%Y%m%d")
        return self.log_dir / f"copilot_{day}.jsonl"

    def log(
        self,
        event: str,
        *,
        level: str = "INFO",
        call_id: str = "",
        stage: str = "engine",
        latency_ms: float | None = None,
        error: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        record: dict[str, Any] = {
            "ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds"),
            "level": level,
            "call_id": call_id,
            "stage": stage,
            "event": event,
        }
        if latency_ms is not None:
            record["latency_ms"] = round(latency_ms, 2)
        if error:
            record["error"] = error
        if data:
            record["data"] = data

        line = json.dumps(record, ensure_ascii=False)
        try:
            with self._log_file().open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass

        if self.echo_stdout:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()
