"""Non-blocking asynchronous audit writer backed by a bounded asyncio.Queue."""

from __future__ import annotations

import asyncio
import datetime as dt
from contextlib import closing
import sqlite3
from pathlib import Path
from typing import Any

from .models import VALID_END_REASONS, init_db


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")


class AsyncAuditWriter:
    """Decouples DB writes from the real-time voice/card hot path."""

    def __init__(self, db_path: Path, max_queue_size: int = 512) -> None:
        self.db_path = db_path
        init_db(db_path)
        self._queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(maxsize=max_queue_size)
        self._worker_task: asyncio.Task[None] | None = None
        self.dropped_records = 0
        self.written_records = 0
        self.simulated_delay_ms = 0

    def start(self) -> None:
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._run_loop())

    def enqueue(self, kind: str, payload: dict[str, Any]) -> None:
        """Never blocks the caller; drops gracefully if queue overflows."""
        try:
            self._queue.put_nowait((kind, payload))
        except asyncio.QueueFull:
            self.dropped_records += 1

    async def flush(self, timeout_s: float = 2.0) -> None:
        try:
            await asyncio.wait_for(self._queue.join(), timeout=timeout_s)
        except asyncio.TimeoutError:
            pass

    async def stop(self) -> None:
        await self.flush(timeout_s=1.0)
        if self._worker_task and not self._worker_task.done():
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass

    async def _run_loop(self) -> None:
        try:
            while True:
                kind, payload = await self._queue.get()
                try:
                    if self.simulated_delay_ms > 0:
                        await asyncio.sleep(self.simulated_delay_ms / 1000.0)
                    await asyncio.to_thread(self._write_sync, kind, payload)
                    self.written_records += 1
                except Exception:
                    # Audit failure must never crash the real-time worker
                    pass
                finally:
                    self._queue.task_done()
        except asyncio.CancelledError:
            return

    def _write_sync(self, kind: str, p: dict[str, Any]) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            if kind == "call_start":
                conn.execute(
                    """
                    INSERT OR REPLACE INTO calls
                    (call_id, agent_id, customer_id, started_at, final_score, identity_status, audio_uri)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        p["call_id"],
                        p.get("agent_id", "agent-001"),
                        p.get("customer_id", "CUST-1001"),
                        p.get("started_at", _now_iso()),
                        p.get("final_score", 100),
                        p.get("identity_status", "UNVERIFIED"),
                        p.get("audio_uri", ""),
                    ),
                )
            elif kind == "call_update":
                end_reason = p.get("call_end_reason")
                if end_reason is not None and end_reason not in VALID_END_REASONS:
                    end_reason = "SYSTEM_ERROR_OR_FORCE_CLOSE"
                conn.execute(
                    """
                    UPDATE calls
                    SET ended_at = COALESCE(?, ended_at),
                        final_score = ?,
                        identity_status = ?,
                        call_end_reason = COALESCE(?, call_end_reason)
                    WHERE call_id = ?
                    """,
                    (
                        p.get("ended_at"),
                        p.get("final_score", 100),
                        p.get("identity_status", "UNVERIFIED"),
                        end_reason,
                        p["call_id"],
                    ),
                )
            elif kind == "asr":
                conn.execute(
                    """
                    INSERT INTO asr_utterances (utterance_id, call_id, channel, is_final, text, timestamp_ms)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        p["utterance_id"],
                        p["call_id"],
                        p["channel"],
                        1 if p.get("is_final", True) else 0,
                        p["text"],
                        int(p.get("timestamp_ms", 0)),
                    ),
                )
            elif kind == "deduction":
                conn.execute(
                    """
                    INSERT INTO compliance_deductions
                    (call_id, utterance_id, dimension, rule_id, rule_title, points, latency_ms, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        p["call_id"],
                        p["utterance_id"],
                        p["dimension"],
                        p["rule_id"],
                        p["rule_title"],
                        int(p["points"]),
                        float(p.get("latency_ms", 0.0)),
                        p.get("created_at", _now_iso()),
                    ),
                )
            elif kind == "card":
                conn.execute(
                    """
                    INSERT OR REPLACE INTO assist_cards
                    (card_id, call_id, card_type, title, content, verdict, latency_ms, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        p["card_id"],
                        p["call_id"],
                        p["card_type"],
                        p["title"],
                        p["content"],
                        p.get("verdict"),
                        float(p.get("latency_ms", 0.0)),
                        p.get("created_at", _now_iso()),
                    ),
                )
            elif kind == "inference_log":
                conn.execute(
                    """
                    INSERT INTO ai_inference_logs
                    (call_id, stage, input_redacted, output_summary, latency_ms, error, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        p["call_id"],
                        p["stage"],
                        p.get("input_redacted", ""),
                        p.get("output_summary", ""),
                        float(p.get("latency_ms", 0.0)),
                        p.get("error"),
                        p.get("created_at", _now_iso()),
                    ),
                )
            conn.commit()
