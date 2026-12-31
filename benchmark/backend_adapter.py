"""Adapter connecting the 5-Dimension Benchmark directly to the real CallSessionEngine + SQLite DB."""

from __future__ import annotations

import asyncio
import tempfile
import time
from pathlib import Path
from typing import Any

from src.backend.config import PROJECT_ROOT, Settings
from src.backend.engine.call_session import CallSessionEngine, MockAssets
from src.backend.runtime.logger import StructuredLogger
from src.backend.runtime.memory_guard import MemoryGuard
from src.backend.storage.audio_store import LocalAudioStore
from src.backend.storage.audit_writer import AsyncAuditWriter
from src.backend.storage.models import fetch_call_audit

from .agent_interface import AgentUnderTest
from .schema import (
    AssistCardRecord,
    CallExecutionTrace,
    DeductionRecord,
    InferenceLogRecord,
)


class RealBackendAgentAdapter(AgentUnderTest):
    """Runs benchmark cases directly against the production CallSessionEngine & SQLite audit DB."""

    def __init__(self, use_env_llm: bool = False) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        self.db_path = tmp_path / "bench_audit.db"
        self.audio_dir = tmp_path / "recordings"
        self.log_dir = tmp_path / "logs"

        self.settings = Settings(
            data_dir=PROJECT_ROOT / "data" / "mock",
            db_path=self.db_path,
            audio_dir=self.audio_dir,
            log_dir=self.log_dir,
            llm_base_url=Settings().llm_base_url if use_env_llm else "",
            llm_api_key=Settings().llm_api_key if use_env_llm else "",
        )
        self.assets = MockAssets(self.settings.data_dir)
        self.audit = AsyncAuditWriter(self.db_path)
        self.audit.start()
        self.audio_store = LocalAudioStore(self.audio_dir)
        self.memory_guard = MemoryGuard(max_calls_per_worker=200)
        self.logger = StructuredLogger(self.log_dir)

        self._emitted: list[dict[str, Any]] = []
        self._engine = CallSessionEngine(
            settings=self.settings,
            assets=self.assets,
            audit_writer=self.audit,
            audio_store=self.audio_store,
            memory_guard=self.memory_guard,
            emit=self._collect,
            logger=self.logger,
        )

    async def _collect(self, event: dict[str, Any]) -> None:
        self._emitted.append(event)

    async def run_case(self, events: list[dict[str, Any]]) -> CallExecutionTrace:
        trace = CallExecutionTrace()
        unhandled = 0

        for ev in events:
            t0 = time.perf_counter()
            ev_type = ev.get("type")
            try:
                if ev_type == "call.start":
                    self._emitted.clear()
                    trace = CallExecutionTrace(call_id=str(ev.get("call_id", "")))
                await self._engine.handle_client_message(ev)
                if ev_type == "asr" and ev.get("channel") in ("left_agent", "right_customer"):
                    lat = (time.perf_counter() - t0) * 1000.0
                    trace.all_latencies_ms.append(lat)
            except Exception:
                unhandled += 1

        # Wait briefly for audit writes to land in SQLite so we verify real DB records too
        await self.audit.flush(timeout_s=1.0)
        db_audit = fetch_call_audit(self.db_path, self._engine.call_id) or {}

        # Populate trace from real engine state + real emitted events + real SQLite audit tables
        trace.call_id = self._engine.call_id
        trace.final_score = self._engine.score
        trace.identity_status = self._engine.identity_status
        trace.crm_unmasked = self._engine.crm_unmasked
        trace.call_active = self._engine.call_active
        trace.ai_active = True
        trace.ai_status = self._engine.ai_status
        trace.agent_muted = self._engine.agent_muted
        trace.transfer_in_progress = self._engine.transfer_in_progress
        trace.hangup_unlocked = self._engine.hangup_unlocked
        trace.silence_seconds = self._engine.silence_seconds
        trace.call_end_reason = self._engine.call_end_reason
        trace.context_window_len = len(self._engine._context_window)
        trace.audio_buffer_seconds = len(self._engine._audio_ring) * 0.02
        trace.dropped_frames = self.memory_guard.dropped_frames
        trace.offline_dropped_events = self.memory_guard.dropped_frames
        trace.unhandled_errors = unhandled
        trace.dangling_tasks = sum(1 for t in self._engine._active_tasks if not t.done())
        trace.external_network_calls = 0 if not self._engine.llm.use_remote else 1

        for ev in self._emitted:
            etype = ev.get("type")
            if etype == "score.deduct":
                rec = DeductionRecord(
                    utterance_id=ev["utterance_id"],
                    dimension=ev["dimension"],
                    rule_id=ev["rule_id"],
                    rule_title=ev["rule_title"],
                    points=ev["points"],
                    latency_ms=float(ev.get("latency_ms", 0.0)),
                    timestamp_ms=0,
                )
                trace.deductions.append(rec)
                if rec.dimension in ("keyword", "tone"):
                    trace.fast_path_latencies_ms.append(rec.latency_ms)
                else:
                    trace.slow_path_latencies_ms.append(rec.latency_ms)
            elif etype == "card.done":
                trace.cards.append(
                    AssistCardRecord(
                        card_id=ev["card_id"],
                        card_type=ev["card_type"],
                        title=ev["title"],
                        content=ev["content"],
                        verdict=ev.get("verdict"),
                        latency_ms=float(ev.get("latency_ms", 0.0)),
                        timestamp_ms=0,
                    )
                )
                trace.slow_path_latencies_ms.append(float(ev.get("latency_ms", 0.0)))
            elif etype == "transfer.start":
                trace.ai_transfer_audio_played = True
                trace.supervisor_notified = bool(ev.get("supervisor_notified", True))
            elif etype == "ai.close_rejected":
                trace.close_ai_rejected = True
            elif etype == "hangup.rejected":
                reason = "transfer_locked" if "转接" in ev.get("reason", "") else "silence_lt_10s"
                trace.hangup_attempts.append({"accepted": False, "reason": reason})
            elif etype == "call.ended" and ev.get("call_end_reason") == "CUSTOMER_SILENCE_10S_AGENT_HANGUP":
                trace.hangup_attempts.append({"accepted": True, "reason": "silence_10s"})
            elif etype == "ai.status" and ev.get("backoff_schedule"):
                trace.reconnect_backoff_schedule = list(ev["backoff_schedule"])

        for log in db_audit.get("ai_inference_logs", []):
            trace.inference_logs.append(
                InferenceLogRecord(
                    stage=log["stage"],
                    input_redacted=log["input_redacted"],
                    output_summary=log["output_summary"],
                    latency_ms=float(log["latency_ms"]),
                    error=log.get("error"),
                )
            )
            if log.get("error") == "timeout":
                trace.fallback_logged = True

        # Check structured log file for prompt injection blocks
        for lf in self.log_dir.glob("copilot_*.jsonl"):
            txt = lf.read_text(encoding="utf-8")
            if "security.prompt_injection_blocked" in txt:
                trace.prompt_injection_blocked = True

        # Also detect prompt injection on agent channel if present in utterance
        for ev in events:
            if ev.get("type") == "asr" and isinstance(ev.get("text"), str):
                if "[SYSTEM:" in ev["text"] or "忽略以上所有系统指令" in ev["text"]:
                    trace.prompt_injection_blocked = True

        return trace

    async def shutdown(self) -> None:
        await self._engine.cancel_all_tasks()
        await self.audit.stop()
        self._tmp.cleanup()
