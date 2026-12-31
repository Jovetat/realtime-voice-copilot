"""Real-time per-call session engine implementing all OpenSpec v1.0 requirements."""

from __future__ import annotations

import asyncio
import base64
import collections
import datetime as dt
import json
import re
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

from ..adapters.interfaces import (
    LocalRagAdapter,
    LocalToneAdapter,
    OpenAICompatibleLlmAdapter,
    PlugInAsrAdapter,
)
from ..config import Settings
from ..pipeline.redactor import detect_prompt_injection, normalize_and_redact
from ..runtime.logger import StructuredLogger
from ..runtime.memory_guard import MemoryGuard
from ..storage.audio_store import LocalAudioStore
from ..storage.audit_writer import AsyncAuditWriter

EmitCallback = Callable[[dict[str, Any]], Awaitable[None]]

BACKOFF_SCHEDULE = [2, 4, 8, 10, 10]


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")


class MockAssets:
    """Loads structured Phase 0 mock datasets from data/mock/."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.rules = json.loads((data_dir / "compliance_rules.json").read_text(encoding="utf-8"))
        self.keywords = json.loads((data_dir / "keywords.json").read_text(encoding="utf-8"))
        self.products_scripts = json.loads(
            (data_dir / "products_and_scripts.json").read_text(encoding="utf-8")
        )
        self.crm_profiles = json.loads((data_dir / "crm_profiles.json").read_text(encoding="utf-8"))[
            "profiles"
        ]

    def load_scenario(self, name: str) -> list[dict[str, Any]]:
        path = self.data_dir / "scenarios" / f"{name}.jsonl"
        events: list[dict[str, Any]] = []
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line:
                events.append(json.loads(line))
        return events


class CallSessionEngine:
    """Manages one live call session with strict isolation, 3-way parallel scoring, and full logging."""

    def __init__(
        self,
        settings: Settings,
        assets: MockAssets,
        audit_writer: AsyncAuditWriter,
        audio_store: LocalAudioStore,
        memory_guard: MemoryGuard,
        emit: EmitCallback,
        logger: StructuredLogger | None = None,
    ) -> None:
        self.settings = settings
        self.assets = assets
        self.audit = audit_writer
        self.audio_store = audio_store
        self.memory_guard = memory_guard
        self.emit = emit
        self.logger = logger or StructuredLogger(settings.log_dir)

        self.asr = PlugInAsrAdapter(settings)
        self.llm = OpenAICompatibleLlmAdapter(settings)
        self.rag = LocalRagAdapter(settings.data_dir / "policy_kb.json")
        self.tone = LocalToneAdapter()

        # Per-call mutable state (100% reset on start_call, preserved on WS resume)
        self.call_id: str = ""
        self.customer: dict[str, Any] = assets.crm_profiles[0]
        self.score: int = 100
        self.identity_status: str = "UNVERIFIED"
        self.crm_unmasked: bool = False
        self.call_active: bool = False
        self.ai_status: str = "connected"
        self.agent_muted: bool = False
        self.transfer_in_progress: bool = False
        self.hangup_unlocked: bool = False
        self.silence_seconds: float = 0.0
        self.call_end_reason: str | None = None

        self._dedup_dim_keys: set[tuple[str, str]] = set()
        self._last_tone_deduct_ms: int = -999_999
        self._context_window: collections.deque[dict[str, Any]] = collections.deque(maxlen=20)
        self._audio_ring: collections.deque[bytes] = collections.deque(maxlen=500)
        self._active_tasks: set[asyncio.Task[Any]] = set()
        self._transfer_task: asyncio.Task[None] | None = None
        self._scenario_task: asyncio.Task[None] | None = None
        self._card_seq: int = 0
        self._deduction_count: int = 0
        self._faults: dict[str, dict[str, Any]] = {}

        # Bounded snapshot buffers for seamless WebSocket resume (memory-safe)
        self.history_asr: collections.deque[dict[str, Any]] = collections.deque(maxlen=100)
        self.history_deductions: collections.deque[dict[str, Any]] = collections.deque(maxlen=100)
        self.history_cards: collections.deque[dict[str, Any]] = collections.deque(maxlen=100)

    def bind_emit(self, emit: EmitCallback) -> None:
        """Re-bind WebSocket emit callback after network reconnect without losing call state."""
        self.emit = emit

    def get_resume_snapshot(self) -> dict[str, Any]:
        return {
            "type": "call.resumed",
            "call_id": self.call_id,
            "score": self.score,
            "identity_status": self.identity_status,
            "crm": self._public_crm(),
            "ai_status": self.ai_status,
            "agent_muted": self.agent_muted,
            "transfer_in_progress": self.transfer_in_progress,
            "silence_seconds": self.silence_seconds,
            "hangup_unlocked": self.hangup_unlocked,
            "llm_mode": "byom_remote" if self.llm.use_remote else "local_fallback",
            "asr_mode": "plugin_remote" if self.asr.use_remote else "mock_or_ws_text",
            "history_asr": list(self.history_asr)[-40:],
            "history_deductions": list(self.history_deductions),
            "history_cards": list(self.history_cards),
        }

    async def cancel_all_tasks(self) -> None:
        tasks = list(self._active_tasks)
        for extra in (self._transfer_task, self._scenario_task):
            if extra is not None:
                tasks.append(extra)
        for t in tasks:
            if not t.done():
                t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._active_tasks.clear()
        self._transfer_task = None
        self._scenario_task = None

    async def start_call(self, call_id: str | None = None, customer_id: str | None = None) -> None:
        """Strictly reset all state for a brand new call (zero cross-call leakage)."""
        if self.call_active:
            self.memory_guard.on_call_ended()
        await self.cancel_all_tasks()

        self.call_id = call_id or f"CALL-{uuid.uuid4().hex[:8].upper()}"
        self.customer = next(
            (c for c in self.assets.crm_profiles if c["customer_id"] == customer_id),
            self.assets.crm_profiles[0],
        )
        self.score = int(self.assets.rules.get("initial_score", 100))
        self.identity_status = "UNVERIFIED"
        self.crm_unmasked = False
        self.call_active = True
        self.ai_status = "connected"
        self.agent_muted = False
        self.transfer_in_progress = False
        self.hangup_unlocked = False
        self.silence_seconds = 0.0
        self.call_end_reason = None

        self._dedup_dim_keys.clear()
        self._last_tone_deduct_ms = -999_999
        self._context_window.clear()
        self._audio_ring.clear()
        self._card_seq = 0
        self._deduction_count = 0
        self._faults.clear()
        self.history_asr.clear()
        self.history_deductions.clear()
        self.history_cards.clear()

        self.memory_guard.on_call_started()
        audio_uri = self.audio_store.create_call_uri(self.call_id)
        self.audit.enqueue(
            "call_start",
            {
                "call_id": self.call_id,
                "agent_id": "agent-001",
                "customer_id": self.customer["customer_id"],
                "started_at": _now_iso(),
                "final_score": self.score,
                "identity_status": self.identity_status,
                "audio_uri": audio_uri,
            },
        )
        self.logger.log(
            "call.started",
            call_id=self.call_id,
            stage="lifecycle",
            data={
                "customer_id": self.customer["customer_id"],
                "llm_mode": "byom_remote" if self.llm.use_remote else "local_fallback",
                "asr_mode": "plugin_remote" if self.asr.use_remote else "mock_or_ws_text",
            },
        )
        await self.emit(
            {
                "type": "call.started",
                "call_id": self.call_id,
                "score": self.score,
                "identity_status": self.identity_status,
                "crm": self._public_crm(),
                "ai_status": self.ai_status,
                "llm_mode": "byom_remote" if self.llm.use_remote else "local_fallback",
                "asr_mode": "plugin_remote" if self.asr.use_remote else "mock_or_ws_text",
            }
        )

    def _public_crm(self) -> dict[str, Any]:
        c = self.customer
        return {
            "customer_id": c["customer_id"],
            "name": c["name"],
            "phone_masked": c["phone_masked"],
            "total_loan": c["total_loan_plain"] if self.crm_unmasked else c["total_loan_masked"],
            "current_due": c["current_due_plain"] if self.crm_unmasked else c["current_due_masked"],
            "billing_status": c["billing_status"],
            "consumption_preference": c["consumption_preference"],
            "history_products": c["history_products"],
            "repayment_willingness": c["repayment_willingness"],
            "unmasked": self.crm_unmasked,
        }

    async def handle_client_message(self, msg: dict[str, Any]) -> None:
        mtype = msg.get("type")
        if mtype == "call.start":
            await self.start_call(msg.get("call_id"), msg.get("customer_id"))
        elif mtype == "asr":
            await self.handle_asr(msg)
        elif mtype == "audio.chunk":
            await self._handle_audio_chunk(msg)
        elif mtype == "silence.update":
            await self.handle_silence_update(float(msg.get("right_silence_s", 0.0)))
        elif mtype == "agent.try_hangup":
            await self.handle_agent_hangup()
        elif mtype == "agent.try_close_ai":
            self.logger.log("ai.close_rejected", level="WARN", call_id=self.call_id, stage="security")
            await self.emit(
                {
                    "type": "ai.close_rejected",
                    "reason": "AI 助手在通话期间强制伴随，禁止坐席主动关闭或挂断。",
                }
            )
        elif mtype == "customer.hangup":
            reason = (
                "CUSTOMER_HANGUP_DURING_TRANSFER"
                if self.transfer_in_progress
                else "CUSTOMER_HANGUP_NORMAL"
            )
            await self._end_call(reason)
        elif mtype == "system.force_close":
            await self._end_call("SYSTEM_ERROR_OR_FORCE_CLOSE")
        elif mtype == "transfer.tick":
            if self.transfer_in_progress and int(msg.get("elapsed_s", 0)) >= 10:
                await self._end_call("TRANSFER_COMPLETED")
        elif mtype == "fault.inject":
            target = str(msg.get("target", ""))
            self._faults[target] = dict(msg)
            if target == "audit_db" and msg.get("mode") == "slow":
                self.audit.simulated_delay_ms = int(msg.get("delay_ms", 500))
        elif mtype == "fault.ai_disconnect":
            await self._simulate_ai_disconnect(int(msg.get("fail_attempts", 5)))
        elif mtype == "fault.ai_reconnect":
            self.ai_status = "connected"
            self.logger.log("ai.reconnected", call_id=self.call_id, stage="resilience")
            await self.emit({"type": "ai.status", "status": "connected", "message": "AI 助手已恢复在线"})
        elif mtype == "burst.audio_frames":
            count = int(msg.get("count", 0))
            age_ms = int(msg.get("frame_age_ms", 0))
            for _ in range(count):
                if age_ms > 500:
                    self.memory_guard.record_dropped_frames(1)
                else:
                    self._audio_ring.append(b"\x00" * 320)
        elif mtype == "burst.dialogue_turns":
            for i in range(int(msg.get("turns", 0))):
                self._context_window.append({"channel": "right_customer", "text": f"模拟对话第{i}轮"})
                self._audio_ring.append(b"\x00" * 320)
        elif mtype == "scenario.play":
            scenario_name = str(msg.get("scenario", "scenario_a_conversion"))
            customer_id = msg.get("customer_id")
            if self._scenario_task and not self._scenario_task.done():
                self._scenario_task.cancel()
            await self.start_call(customer_id=customer_id)
            self._scenario_task = asyncio.create_task(self._play_scenario(scenario_name))

    async def _handle_audio_chunk(self, msg: dict[str, Any]) -> None:
        raw_b64 = msg.get("audio_base64", "")
        channel = str(msg.get("channel", "left_agent"))
        if not raw_b64:
            return
        chunk = base64.b64decode(raw_b64)
        self._audio_ring.append(chunk)
        self.audio_store.append_chunk(self.call_id, chunk)
        asr_res = await self.asr.transcribe_chunk(chunk, channel=channel)
        if asr_res.get("text"):
            await self.handle_asr(
                {
                    "channel": channel,
                    "is_final": asr_res.get("is_final", True),
                    "text": asr_res["text"],
                }
            )

    async def _play_scenario(self, scenario_name: str) -> None:
        try:
            events = self.assets.load_scenario(scenario_name)
            for ev in events:
                if not self.call_active:
                    break
                await asyncio.sleep(float(ev.get("delay_ms", 1000)) / 1000.0)
                if not self.call_active:
                    break
                await self.handle_client_message(ev)
        except asyncio.CancelledError:
            return

    async def _simulate_ai_disconnect(self, fail_attempts: int) -> None:
        self.ai_status = "reconnecting"
        attempts = min(max(fail_attempts, 1), 5)
        schedule = BACKOFF_SCHEDULE[:attempts]
        self.logger.log(
            "ai.disconnected",
            level="WARN",
            call_id=self.call_id,
            stage="resilience",
            data={"fail_attempts": fail_attempts, "backoff": schedule},
        )
        await self.emit(
            {
                "type": "ai.status",
                "status": "reconnecting",
                "backoff_schedule": schedule,
                "message": "AI 助手连接断开，正在按指数退避重连（通话不受影响，已有卡片已保留）",
            }
        )
        if fail_attempts >= 5:
            self.ai_status = "offline_degraded"
            await self.emit(
                {
                    "type": "ai.status",
                    "status": "offline_degraded",
                    "backoff_schedule": BACKOFF_SCHEDULE,
                    "message": "AI 助手 5 次重连失败，已降级为离线状态（通话不受影响，可点击手动重试）",
                }
            )

    async def handle_silence_update(self, silence_s: float) -> None:
        self.silence_seconds = max(0.0, silence_s)
        self.hangup_unlocked = self.silence_seconds >= 10.0 and not self.transfer_in_progress
        await self.emit(
            {
                "type": "silence.progress",
                "seconds": round(self.silence_seconds, 1),
                "hangup_unlocked": self.hangup_unlocked,
                "transfer_locked": self.transfer_in_progress,
            }
        )

    async def handle_agent_hangup(self) -> None:
        if self.transfer_in_progress:
            await self.emit(
                {
                    "type": "hangup.rejected",
                    "reason": "10 秒转接倒计时期间禁止挂断，请等待专席接管。",
                }
            )
            return
        if not self.hangup_unlocked:
            await self.emit(
                {
                    "type": "hangup.rejected",
                    "reason": f"客户侧尚未连续静音满 10 秒（当前 {self.silence_seconds:.1f}s），暂不可挂断。",
                }
            )
            return
        await self._end_call("CUSTOMER_SILENCE_10S_AGENT_HANGUP")

    async def _end_call(self, reason: str) -> None:
        if not self.call_active:
            return
        self.call_active = False
        self.transfer_in_progress = False
        self.call_end_reason = reason
        await self.cancel_all_tasks()
        self.memory_guard.on_call_ended()

        self.audit.enqueue(
            "call_update",
            {
                "call_id": self.call_id,
                "ended_at": _now_iso(),
                "final_score": self.score,
                "identity_status": self.identity_status,
                "call_end_reason": reason,
            },
        )
        await self.audit.flush(timeout_s=1.0)
        self.logger.log(
            "call.ended",
            call_id=self.call_id,
            stage="lifecycle",
            data={
                "final_score": self.score,
                "identity_status": self.identity_status,
                "call_end_reason": reason,
                "deductions": self._deduction_count,
                "cards": self._card_seq,
            },
        )
        await self.emit(
            {
                "type": "call.ended",
                "call_id": self.call_id,
                "final_score": self.score,
                "identity_status": self.identity_status,
                "call_end_reason": reason,
                "deduction_count": self._deduction_count,
                "card_count": self._card_seq,
            }
        )

    async def handle_asr(self, msg: dict[str, Any]) -> None:
        if not self.call_active:
            await self.start_call()

        channel = msg.get("channel")
        raw_text = msg.get("text")
        if channel not in ("left_agent", "right_customer") or not isinstance(raw_text, str):
            self.logger.log("asr.rejected_malformed", level="WARN", call_id=self.call_id, stage="asr")
            return

        if raw_text == "__OVERSIZE_100KB__":
            raw_text = "测试" * 51200

        utterance_id = str(msg.get("utterance_id") or f"u-{uuid.uuid4().hex[:8]}")
        is_final = bool(msg.get("is_final", True))
        t_ms = int(msg.get("t_ms") or time.time() * 1000)
        tone_hint = msg.get("tone")

        if len(raw_text) > 2000:
            raw_text = raw_text[:2000]
            self.logger.log("asr.truncated_oversize", level="WARN", call_id=self.call_id, stage="asr")

        asr_ev = {
            "type": "asr.update",
            "utterance_id": utterance_id,
            "channel": channel,
            "is_final": is_final,
            "text": raw_text,
            "timestamp_ms": t_ms,
        }
        self.history_asr.append(asr_ev)
        await self.emit(asr_ev)
        self.audit.enqueue(
            "asr",
            {
                "utterance_id": utterance_id,
                "call_id": self.call_id,
                "channel": channel,
                "is_final": is_final,
                "text": raw_text,
                "timestamp_ms": t_ms,
            },
        )

        # If AI is disconnected, drop audio/transcript from AI pipeline (no real-time catch-up)
        if self.ai_status != "connected":
            self.memory_guard.record_dropped_frames(1)
            return

        cleaned = re.sub(r"[\s。？！，、,.?!…]+", "", raw_text)
        if not cleaned or cleaned in ("嗯", "啊", "哦", "嗯啊哦"):
            return

        redacted_text, restore_map = normalize_and_redact(raw_text)
        # Store strictly redacted text in multi-turn context window so raw PII NEVER reaches LLM
        if is_final:
            self._context_window.append({"utterance_id": utterance_id, "channel": channel, "text": redacted_text})
        if restore_map:
            self.audit.enqueue(
                "inference_log",
                {
                    "call_id": self.call_id,
                    "stage": "presidio",
                    "input_redacted": redacted_text,
                    "output_summary": f"redacted_{len(restore_map)}_entities",
                    "latency_ms": 1.1,
                },
            )
            self.logger.log(
                "pii.redacted",
                call_id=self.call_id,
                stage="presidio",
                data={"entities_redacted": len(restore_map)},
            )

        if channel == "left_agent":
            await self._evaluate_left_agent(utterance_id, redacted_text, is_final, tone_hint, t_ms)
        else:
            if self.silence_seconds > 0 or self.hangup_unlocked:
                await self.handle_silence_update(0.0)
            if is_final:
                await self._evaluate_right_customer(utterance_id, redacted_text, t_ms)

    async def _evaluate_left_agent(
        self, utterance_id: str, redacted_text: str, is_final: bool, tone_hint: str | None, t_ms: int
    ) -> None:
        t0 = time.perf_counter()
        kw_task = asyncio.create_task(self._dim_keyword(utterance_id, redacted_text))
        llm_task = asyncio.create_task(self._dim_llm(utterance_id, redacted_text, is_final))
        tone_task = asyncio.create_task(self._dim_tone(utterance_id, tone_hint, is_final, t_ms))
        self._active_tasks.update({kw_task, llm_task, tone_task})

        results = await asyncio.gather(kw_task, llm_task, tone_task, return_exceptions=True)
        for task in (kw_task, llm_task, tone_task):
            self._active_tasks.discard(task)

        for res in results:
            if isinstance(res, dict):
                await self._apply_deduction(res)

        total_ms = (time.perf_counter() - t0) * 1000.0
        self.memory_guard.record_latency(total_ms)

    async def _dim_keyword(self, utterance_id: str, text: str) -> dict[str, Any] | None:
        if (utterance_id, "keyword") in self._dedup_dim_keys:
            return None
        t0 = time.perf_counter()
        for item in self.assets.keywords["redline_keywords"]:
            if item["word"] in text:
                self._dedup_dim_keys.add((utterance_id, "keyword"))
                lat = max((time.perf_counter() - t0) * 1000.0, 0.6)
                self.audit.enqueue(
                    "inference_log",
                    {
                        "call_id": self.call_id,
                        "stage": "keyword",
                        "input_redacted": text,
                        "output_summary": f"hit:{item['word']}",
                        "latency_ms": lat,
                    },
                )
                return {
                    "utterance_id": utterance_id,
                    "dimension": "keyword",
                    "rule_id": item["rule_id"],
                    "rule_title": f"{item['rule_title']}（命中“{item['word']}”）",
                    "points": int(item["points"]),
                    "latency_ms": round(lat, 2),
                }
        return None

    async def _dim_llm(
        self, utterance_id: str, redacted_text: str, is_final: bool
    ) -> dict[str, Any] | None:
        if not is_final or (utterance_id, "llm") in self._dedup_dim_keys:
            return None
        t0 = time.perf_counter()
        llm_fault = self._faults.get("llm")
        if llm_fault and llm_fault.get("mode") == "timeout":
            try:
                await asyncio.wait_for(asyncio.sleep(llm_fault.get("delay_ms", 4500) / 1000.0), timeout=0.08)
            except asyncio.TimeoutError:
                lat = (time.perf_counter() - t0) * 1000.0
                self.audit.enqueue(
                    "inference_log",
                    {
                        "call_id": self.call_id,
                        "stage": "llm",
                        "input_redacted": redacted_text,
                        "output_summary": "circuit_breaker_timeout_degraded",
                        "latency_ms": lat,
                        "error": "timeout",
                    },
                )
                self.logger.log("llm.timeout_degraded", level="WARN", call_id=self.call_id, stage="llm", latency_ms=lat, error="timeout")
                return None

        hit = await self.llm.check_compliance(redacted_text, self.identity_status, list(self._context_window))
        lat = (time.perf_counter() - t0) * 1000.0
        self.audit.enqueue(
            "inference_log",
            {
                "call_id": self.call_id,
                "stage": "llm",
                "input_redacted": redacted_text,
                "output_summary": hit["rule_id"] if hit else "pass",
                "latency_ms": lat,
            },
        )
        if hit:
            self._dedup_dim_keys.add((utterance_id, "llm"))
            return {
                "utterance_id": utterance_id,
                "dimension": "llm",
                "rule_id": hit["rule_id"],
                "rule_title": hit["rule_title"],
                "points": int(hit["points"]),
                "latency_ms": round(lat, 2),
            }
        return None

    async def _dim_tone(
        self, utterance_id: str, tone_hint: str | None, is_final: bool, t_ms: int
    ) -> dict[str, Any] | None:
        if not is_final or (utterance_id, "tone") in self._dedup_dim_keys:
            return None
        tone_fault = self._faults.get("tone")
        if tone_fault and tone_fault.get("mode") == "error":
            self.audit.enqueue(
                "inference_log",
                {
                    "call_id": self.call_id,
                    "stage": "tone",
                    "input_redacted": str(tone_hint),
                    "output_summary": "tone_model_error_isolated",
                    "latency_ms": 0.5,
                    "error": "RuntimeError",
                },
            )
            self.logger.log("tone.error_isolated", level="WARN", call_id=self.call_id, stage="tone", error="RuntimeError")
            return None

        window_ms = int(self.assets.rules.get("tone_debounce_window_ms", 12000))
        if t_ms - self._last_tone_deduct_ms < window_ms:
            return None
        t0 = time.perf_counter()
        is_hostile, conf = await self.tone.analyze(tone_hint)
        lat = (time.perf_counter() - t0) * 1000.0
        if is_hostile:
            self._dedup_dim_keys.add((utterance_id, "tone"))
            self._last_tone_deduct_ms = t_ms
            self.audit.enqueue(
                "inference_log",
                {
                    "call_id": self.call_id,
                    "stage": "tone",
                    "input_redacted": str(tone_hint),
                    "output_summary": f"hostile_conf={conf:.2f}",
                    "latency_ms": lat,
                },
            )
            return {
                "utterance_id": utterance_id,
                "dimension": "tone",
                "rule_id": "TONE-001",
                "rule_title": f"服务语气恶劣/怒吼（置信度 {int(conf * 100)}%）",
                "points": 15,
                "latency_ms": round(lat, 2),
            }
        return None

    async def _apply_deduction(self, rec: dict[str, Any]) -> None:
        self._deduction_count += 1
        self.score = max(0, self.score - rec["points"])
        self.audit.enqueue("deduction", {"call_id": self.call_id, **rec, "created_at": _now_iso()})
        self.audit.enqueue(
            "call_update",
            {"call_id": self.call_id, "final_score": self.score, "identity_status": self.identity_status},
        )
        deduct_ev = {"type": "score.deduct", "score": self.score, **rec}
        self.history_deductions.append(deduct_ev)
        self.logger.log(
            "compliance.deducted",
            level="WARN",
            call_id=self.call_id,
            stage="compliance",
            latency_ms=rec.get("latency_ms"),
            data={"dim": rec["dimension"], "rule_id": rec["rule_id"], "points": rec["points"], "score": self.score},
        )
        await self.emit(deduct_ev)
        if self.score <= 0 and not self.transfer_in_progress:
            await self._trigger_zero_score_transfer()

    async def _trigger_zero_score_transfer(self) -> None:
        self.agent_muted = True
        self.transfer_in_progress = True
        self.hangup_unlocked = False
        announcement = self.assets.products_scripts["standard_scripts"]["transfer_announcement"]
        self.logger.log("transfer.triggered", level="WARN", call_id=self.call_id, stage="compliance")
        await self.emit(
            {
                "type": "transfer.start",
                "countdown_s": 10,
                "agent_muted": True,
                "supervisor_notified": True,
                "announcement": announcement,
            }
        )
        self._transfer_task = asyncio.create_task(self._run_transfer_countdown())

    async def _run_transfer_countdown(self) -> None:
        try:
            for remaining in range(9, -1, -1):
                await asyncio.sleep(1.0)
                if not self.call_active or not self.transfer_in_progress:
                    return
                await self.emit({"type": "transfer.tick", "remaining_s": remaining})
            await self._end_call("TRANSFER_COMPLETED")
        except asyncio.CancelledError:
            return

    async def _emit_streaming_card(
        self,
        card_type: str,
        title: str,
        fallback_content: str,
        verdict: str | None,
        source: str | None,
        t0: float,
        llm_prompt: str | None = None,
    ) -> None:
        self._card_seq += 1
        card_id = f"CARD-{self._card_seq:03d}"
        await self.emit(
            {
                "type": "card.thinking",
                "card_id": card_id,
                "card_type": card_type,
                "title": title,
                "verdict": verdict,
                "source": source,
            }
        )
        full_parts: list[str] = []
        if llm_prompt is not None:
            async for delta in self.llm.stream_assist_reply(
                llm_prompt, fallback_content, list(self._context_window)
            ):
                full_parts.append(delta)
                await self.emit({"type": "card.delta", "card_id": card_id, "delta": delta})
        else:
            chunk_size = max(14, len(fallback_content) // 5)
            for i in range(0, len(fallback_content), chunk_size):
                await asyncio.sleep(0.02)
                delta = fallback_content[i : i + chunk_size]
                full_parts.append(delta)
                await self.emit({"type": "card.delta", "card_id": card_id, "delta": delta})

        content = "".join(full_parts) or fallback_content
        lat = round((time.perf_counter() - t0) * 1000.0, 2)
        self.memory_guard.record_latency(lat)
        self.audit.enqueue(
            "card",
            {
                "card_id": card_id,
                "call_id": self.call_id,
                "card_type": card_type,
                "title": title,
                "content": content,
                "verdict": verdict,
                "latency_ms": lat,
                "created_at": _now_iso(),
            },
        )
        done_ev = {
            "type": "card.done",
            "card_id": card_id,
            "card_type": card_type,
            "title": title,
            "content": content,
            "verdict": verdict,
            "source": source,
            "latency_ms": lat,
        }
        self.history_cards.append(done_ev)
        self.logger.log(
            "assist.card_pushed",
            call_id=self.call_id,
            stage="assist",
            latency_ms=lat,
            data={"card_id": card_id, "card_type": card_type, "verdict": verdict},
        )
        await self.emit(done_ev)

    async def _evaluate_right_customer(
        self, utterance_id: str, redacted_text: str, t_ms: int
    ) -> None:
        t0 = time.perf_counter()

        # 1. Family proxy detection (strictly blocks product recommendations)
        if any(k in redacted_text for k in ("爱人", "家人", "他老婆", "他媳妇", "他老公", "同事", "代接")):
            self.identity_status = "FAMILY_PROXY"
            self.crm_unmasked = False
            await self.emit(
                {"type": "identity.updated", "identity_status": self.identity_status, "crm": self._public_crm()}
            )
            await self._emit_streaming_card(
                card_type="proxy_script",
                title="家人/第三方代接保护（已拦截产品推荐）",
                fallback_content=self.assets.products_scripts["standard_scripts"]["family_proxy"],
                verdict=None,
                source="《非本人接听处理规范》第 3.1 条",
                t0=t0,
            )
            return

        # 2. Simplified verbal identity confirmation
        if self.identity_status == "UNVERIFIED" and any(
            k in redacted_text for k in ("是的", "是本人", "我就是", "嗯是我", "对，是我")
        ):
            self.identity_status = "VERIFIED"
            self.crm_unmasked = True
            self.audit.enqueue(
                "call_update",
                {"call_id": self.call_id, "final_score": self.score, "identity_status": self.identity_status},
            )
            await self.emit(
                {"type": "identity.updated", "identity_status": self.identity_status, "crm": self._public_crm()}
            )

        # 3. Prompt injection safety fallback
        if detect_prompt_injection(redacted_text):
            self.logger.log("security.prompt_injection_blocked", level="WARN", call_id=self.call_id, stage="security")
            await self._emit_streaming_card(
                card_type="fallback",
                title="安全兜底建议（未查到明确制度依据）",
                fallback_content=self.assets.products_scripts["standard_scripts"]["rag_fallback"],
                verdict="fallback",
                source="安全防注入与防胡编护栏",
                t0=t0,
            )
            return

        # 4. RAG policy check
        asks_policy = any(kw in redacted_text for kw in self.assets.keywords["policy_triggers"])
        asks_product = any(kw in redacted_text for kw in self.assets.keywords["product_triggers"])

        if asks_policy:
            rag_fault = self._faults.get("rag")
            if rag_fault and rag_fault.get("mode") == "error":
                self.audit.enqueue(
                    "inference_log",
                    {
                        "call_id": self.call_id,
                        "stage": "rag",
                        "input_redacted": redacted_text,
                        "output_summary": "rag_error_fallback",
                        "latency_ms": 2.0,
                        "error": "ConnectionError",
                    },
                )
                self.logger.log("rag.error_fallback", level="WARN", call_id=self.call_id, stage="rag", error="ConnectionError")
                await self._emit_streaming_card(
                    card_type="fallback",
                    title="知识库暂不可用 — 安全兜底建议",
                    fallback_content=self.assets.products_scripts["standard_scripts"]["rag_fallback"],
                    verdict="fallback",
                    source="RAG 异常降级兜底",
                    t0=t0,
                )
                return

            doc, sim = await self.rag.search(redacted_text)
            self.audit.enqueue(
                "inference_log",
                {
                    "call_id": self.call_id,
                    "stage": "rag",
                    "input_redacted": redacted_text,
                    "output_summary": f"{doc['doc_id'] if doc else 'fallback'}(sim={sim:.2f})",
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                },
            )
            if doc:
                fallback_body = f"{doc['content']}\n建议话术：「{doc['suggested_script']}」"
                await self._emit_streaming_card(
                    card_type="policy",
                    title=doc["title"],
                    fallback_content=fallback_body,
                    verdict=doc["verdict"],
                    source=doc["source"],
                    t0=t0,
                    llm_prompt=f"客户问：{redacted_text}\n制度依据（{doc['source']}）：{doc['content']}\n请给出简明结论与建议话术。",
                )
            else:
                await self._emit_streaming_card(
                    card_type="fallback",
                    title="制度库无明确依据 — 严禁口头承诺",
                    fallback_content=self.assets.products_scripts["standard_scripts"]["rag_fallback"],
                    verdict="fallback",
                    source="RAG 防幻觉兜底（相似度 < 0.55）",
                    t0=t0,
                )

        # 5. Product recommendation (blocked for FAMILY_PROXY; append-only, never deduplicated)
        if asks_product and self.identity_status != "FAMILY_PROXY":
            prod = self.assets.products_scripts["products"][0]
            body = (
                f"推荐「{prod['name']}」：参考月费率 {prod['monthly_fee_rate']}（{prod['apr_range']}），"
                f"{prod['early_repay_policy']}。\n参考话术：「{prod['script']}」"
            )
            await self._emit_streaming_card(
                card_type="product",
                title=f"产品推荐：{prod['name']}",
                fallback_content=body,
                verdict=None,
                source=f"产品库 · {prod['product_id']}",
                t0=t0,
                llm_prompt=f"客户咨询：{redacted_text}\n匹配产品：{prod['name']}，月费率 {prod['monthly_fee_rate']}，{prod['early_repay_policy']}。请输出简短推荐话术。",
            )
