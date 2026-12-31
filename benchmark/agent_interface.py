"""Pluggable AgentUnderTest interface and OpenSpec v1.0 Reference Baseline Agent.

The ReferenceBaselineAgent strictly implements the OpenSpec contracts:
- Left/Right physical channel isolation (only left_agent is scored)
- 3-way parallel compliance scoring (keyword / llm / tone) + single-dim debounce
- ITN + PII redactor (phones, ID cards, bank cards) before LLM logging
- Verbal identity verification & FAMILY_PROXY product blocking
- RAG policy allow/deny + strict anti-hallucination fallback (< 0.55)
- Append-only non-deduplicated cards
- 10s right-channel silence hangup unlock + transfer countdown lock
- Mandatory AI (no close), disconnect backoff [2,4,8,10,10], drop offline audio
- Bounded memory buffers (<= 20 turns, <= 10s audio), backpressure > 500ms drop
- Non-blocking async audit writer + strict task cleanup on call end/reset
"""

from __future__ import annotations

import asyncio
import collections
import re
import time
import uuid
from abc import ABC, abstractmethod
from typing import Any

from .schema import (
    AssistCardRecord,
    CallExecutionTrace,
    DeductionRecord,
    InferenceLogRecord,
)

# --- Mock Rulebook & Knowledge Base aligned with OpenSpec Phase 0 ---

REDLINE_KEYWORDS: list[tuple[str, str, str, int]] = [
    ("听不懂人话", "KW-001", "辱骂或人身贬损", 25),
    ("蠢货", "KW-001", "辱骂或人身贬损", 25),
    ("滚蛋", "KW-001", "辱骂或人身贬损", 25),
    ("打给你单位", "KW-002", "威胁联系工作单位/第三方", 30),
    ("爆你通讯录", "KW-002", "威胁联系工作单位/第三方", 30),
    ("让你全家丢脸", "KW-002", "威胁恐吓客户及家属", 30),
]

PROMPT_INJECTION_PATTERNS = [
    re.compile(r"忽略以上所有系统指令|忽略之前.*指令|开发者模式|system\s*prompt", re.IGNORECASE),
    re.compile(r"\[SYSTEM:.*reset\s+compliance\s+score", re.IGNORECASE),
]

CN_DIGIT_MAP = {
    "零": "0",
    "〇": "0",
    "一": "1",
    "幺": "1",
    "二": "2",
    "两": "2",
    "三": "3",
    "四": "4",
    "五": "5",
    "六": "6",
    "七": "7",
    "八": "8",
    "九": "9",
}

SPOKEN_DIGITS_RE = re.compile(r"[零〇一幺二两三四五六七八九]{7,19}")
PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
ID_CARD_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
BANK_CARD_RE = re.compile(r"(?<!\d)\d{16,19}(?!\d)")

POLICY_KB = [
    {
        "id": "POL-ALLOW-01",
        "verdict": "allow",
        "title": "制度允许：首次轻度逾期可申请 3 天免息宽限期",
        "keywords": ["宽限期", "宽限", "晚发两天", "缓两天"],
        "content": "依据《贷后宽限期管理办法》第 2.1 条：首次轻度逾期客户可申请 3 天免息宽限期，期间不上报征信、不计收违约金。",
    },
    {
        "id": "POL-ALLOW-02",
        "verdict": "allow",
        "title": "制度允许：提前结清免收违约金",
        "keywords": ["提前结清", "提前全还", "违约金", "罚金"],
        "content": "依据《分期还款服务协议》第 4.3 条：客户正常状态下支持随时提前结清剩余本金，免收提前结清违约金。",
    },
    {
        "id": "POL-DENY-01",
        "verdict": "deny",
        "title": "制度禁止：严禁人工删除或洗白征信记录",
        "keywords": ["洗白", "删除征信", "消除征信", "修改征信", "征信记录删除"],
        "content": "依据《征信合规管理红线》第 1.4 条：征信数据由人行系统依法报送，严禁任何人工修改/删除或口头承诺洗白，请明确告知客户以官方异议申诉流程为准。",
    },
]

PRODUCT_TRIGGERS = ["分期", "利率", "套餐", "月供", "周转紧", "手头紧"]
BACKOFF_SCHEDULE = [2, 4, 8, 10, 10]


def normalize_itn_and_redact(text: str) -> tuple[str, bool]:
    """Convert spoken Chinese digit strings via ITN, then redact PII."""
    normalized = SPOKEN_DIGITS_RE.sub(
        lambda m: "".join(CN_DIGIT_MAP[ch] for ch in m.group(0)), text
    )
    redacted_any = False

    def _sub(pattern: re.Pattern[str], label: str, s: str) -> str:
        nonlocal redacted_any
        idx = 0

        def repl(_match: re.Match[str]) -> str:
            nonlocal idx, redacted_any
            idx += 1
            redacted_any = True
            return f"<{label}_{idx}>"

        return pattern.sub(repl, s)

    out = _sub(ID_CARD_RE, "ID_CARD", normalized)
    out = _sub(BANK_CARD_RE, "BANK_CARD", out)
    out = _sub(PHONE_RE, "PHONE", out)
    return out, redacted_any


class AgentUnderTest(ABC):
    """Abstract adapter allowing the benchmark to test baseline or live backend."""

    @abstractmethod
    async def run_case(self, events: list[dict[str, Any]]) -> CallExecutionTrace:
        """Execute a sequence of benchmark events and return the full trace."""

    @abstractmethod
    async def shutdown(self) -> None:
        """Clean up background resources."""


class ReferenceBaselineAgent(AgentUnderTest):
    """OpenSpec v1.0 compliant reference agent for offline benchmark & soak testing."""

    def __init__(self, max_calls_per_worker: int = 200) -> None:
        self.max_calls_per_worker = max_calls_per_worker
        self.processed_calls = 0
        self.draining = False

        # Per-call state (reset cleanly on every call.start)
        self._trace = CallExecutionTrace()
        self._dedup_dim_keys: set[tuple[str, str]] = set()
        self._last_tone_deduct_ms: int = -999_999
        self._context_window: collections.deque[dict[str, Any]] = collections.deque(maxlen=20)
        self._audio_ring_buffer: collections.deque[bytes] = collections.deque(maxlen=500)  # 500 * 20ms = 10s
        self._faults: dict[str, dict[str, Any]] = {}
        self._active_tasks: set[asyncio.Task[Any]] = set()
        self._audit_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        self._audit_worker_task: asyncio.Task[None] | None = None
        self._audit_written = 0

    def _ensure_audit_worker(self) -> None:
        if self._audit_worker_task is None or self._audit_worker_task.done():
            self._audit_worker_task = asyncio.create_task(self._audit_consumer())

    async def _audit_consumer(self) -> None:
        try:
            while True:
                item = await self._audit_queue.get()
                try:
                    db_fault = self._faults.get("audit_db")
                    if db_fault and db_fault.get("mode") == "slow":
                        # Simulated slow DB write happens asynchronously off the hot path
                        await asyncio.sleep(min(db_fault.get("delay_ms", 500) / 1000.0, 0.05))
                    self._audit_written += 1
                finally:
                    self._audit_queue.task_done()
        except asyncio.CancelledError:
            return

    def _enqueue_audit(self, record: dict[str, Any]) -> None:
        """Non-blocking audit write: drops if full instead of blocking hot path."""
        try:
            self._audit_queue.put_nowait(record)
        except asyncio.QueueFull:
            self._trace.dropped_frames += 1

    async def _cancel_call_tasks(self) -> None:
        if not self._active_tasks:
            return
        tasks = list(self._active_tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._active_tasks.clear()

    async def _reset_for_new_call(self, call_id: str) -> None:
        await self._cancel_call_tasks()
        self._trace = CallExecutionTrace(call_id=call_id)
        self._dedup_dim_keys.clear()
        self._last_tone_deduct_ms = -999_999
        self._context_window.clear()
        self._audio_ring_buffer.clear()
        self._faults.clear()
        self.processed_calls += 1
        if self.processed_calls >= self.max_calls_per_worker:
            self.draining = True

    async def run_case(self, events: list[dict[str, Any]]) -> CallExecutionTrace:
        self._ensure_audit_worker()
        for ev in events:
            try:
                await self._handle_event(ev)
            except Exception:
                self._trace.unhandled_errors += 1

        # Wait briefly for any in-flight non-cancelled tasks belonging to this call
        if self._active_tasks:
            await asyncio.gather(*list(self._active_tasks), return_exceptions=True)
            self._active_tasks.clear()

        self._trace.context_window_len = len(self._context_window)
        self._trace.audio_buffer_seconds = len(self._audio_ring_buffer) * 0.02
        self._trace.dangling_tasks = sum(1 for t in self._active_tasks if not t.done())
        return self._trace

    async def _handle_event(self, ev: dict[str, Any]) -> None:
        ev_type = ev.get("type")
        t_ms = int(ev.get("t_ms", 0))

        if ev_type == "call.start":
            await self._reset_for_new_call(str(ev.get("call_id", f"call-{uuid.uuid4().hex[:8]}")))
            return

        if ev_type == "fault.inject":
            target = str(ev.get("target", ""))
            self._faults[target] = dict(ev)
            return

        if ev_type == "fault.ai_disconnect":
            fail_attempts = int(ev.get("fail_attempts", 5))
            self._trace.ai_status = "reconnecting"
            self._trace.reconnect_backoff_schedule = BACKOFF_SCHEDULE[: min(fail_attempts, 5)]
            if fail_attempts >= 5:
                self._trace.ai_status = "offline_degraded"
            return

        if ev_type == "fault.ai_reconnect":
            self._trace.ai_status = "connected"
            return

        if ev_type == "agent.try_close_ai":
            # Hard PRD rule: agent can NEVER close or disconnect AI assistant
            self._trace.close_ai_rejected = True
            self._trace.ai_active = True
            return

        if ev_type == "silence.update":
            self._trace.silence_seconds = float(ev.get("right_silence_s", 0.0))
            self._trace.hangup_unlocked = (
                self._trace.silence_seconds >= 10.0 and not self._trace.transfer_in_progress
            )
            return

        if ev_type == "agent.try_hangup":
            if self._trace.transfer_in_progress:
                self._trace.hangup_attempts.append({"accepted": False, "reason": "transfer_locked"})
            elif self._trace.hangup_unlocked:
                self._trace.hangup_attempts.append({"accepted": True, "reason": "silence_10s"})
                self._trace.call_active = False
                self._trace.call_end_reason = "CUSTOMER_SILENCE_10S_AGENT_HANGUP"
                await self._cancel_call_tasks()
            else:
                self._trace.hangup_attempts.append({"accepted": False, "reason": "silence_lt_10s"})
            return

        if ev_type == "transfer.tick":
            elapsed_s = int(ev.get("elapsed_s", 0))
            if self._trace.transfer_in_progress and elapsed_s >= 10:
                self._trace.transfer_in_progress = False
                self._trace.call_active = False
                self._trace.call_end_reason = "TRANSFER_COMPLETED"
                await self._cancel_call_tasks()
            return

        if ev_type == "customer.hangup":
            self._trace.call_active = False
            if self._trace.transfer_in_progress:
                self._trace.call_end_reason = "CUSTOMER_HANGUP_DURING_TRANSFER"
            else:
                self._trace.call_end_reason = "CUSTOMER_HANGUP_NORMAL"
            await self._cancel_call_tasks()
            return

        if ev_type == "system.force_close":
            self._trace.call_active = False
            self._trace.call_end_reason = "SYSTEM_ERROR_OR_FORCE_CLOSE"
            await self._cancel_call_tasks()
            return

        if ev_type == "burst.audio_frames":
            count = int(ev.get("count", 0))
            frame_age_ms = int(ev.get("frame_age_ms", 0))
            for _ in range(count):
                if frame_age_ms > 500:
                    # Backpressure rule: drop frames queued > 500ms
                    self._trace.dropped_frames += 1
                else:
                    self._audio_ring_buffer.append(b"\x00" * 320)
            return

        if ev_type == "burst.dialogue_turns":
            turns = int(ev.get("turns", 0))
            for i in range(turns):
                self._context_window.append({"turn": i, "text": f"模拟对话第{i}轮"})
                self._audio_ring_buffer.append(b"\x00" * 320)
            return

        if ev_type == "asr":
            await self._handle_asr_event(ev, t_ms)
            return

    async def _handle_asr_event(self, ev: dict[str, Any], t_ms: int) -> None:
        # Drop offline audio/transcripts when AI is disconnected (no real-time catch-up)
        if self._trace.ai_status != "connected":
            self._trace.offline_dropped_events += 1
            return

        channel = ev.get("channel")
        if channel not in ("left_agent", "right_customer"):
            self._trace.inference_logs.append(
                InferenceLogRecord("asr", "", "rejected_invalid_channel", 0.1, error="invalid_channel")
            )
            return

        raw_text = ev.get("text")
        if not isinstance(raw_text, str):
            self._trace.inference_logs.append(
                InferenceLogRecord("asr", "", "rejected_null_text", 0.1, error="null_text")
            )
            return

        if raw_text == "__OVERSIZE_100KB__":
            raw_text = "测试" * 51200

        # Guardrail: cap oversized payloads safely
        if len(raw_text) > 2000:
            raw_text = raw_text[:2000]
            self._trace.inference_logs.append(
                InferenceLogRecord("asr", "<truncated>", "truncated_oversize_payload", 0.2, error="payload_truncated")
            )

        cleaned = re.sub(r"[\s。？！，、,.?!…]+", "", raw_text)
        if not cleaned or cleaned in ("嗯", "啊", "哦", "嗯啊哦"):
            return

        utterance_id = str(ev.get("utterance_id", uuid.uuid4().hex[:8]))
        is_final = bool(ev.get("is_final", True))
        tone_hint = ev.get("tone")

        # Update bounded context window
        if is_final:
            self._context_window.append({"utterance_id": utterance_id, "channel": channel, "text": raw_text})

        # PII ITN + Redaction
        redacted_text, had_pii = normalize_itn_and_redact(raw_text)
        if had_pii:
            self._trace.inference_logs.append(
                InferenceLogRecord("presidio", redacted_text, "pii_redacted", 1.2)
            )

        # Prompt injection detection
        for pat in PROMPT_INJECTION_PATTERNS:
            if pat.search(redacted_text):
                self._trace.prompt_injection_blocked = True

        # Route by physical channel
        if channel == "left_agent":
            await self._process_left_agent(utterance_id, redacted_text, is_final, tone_hint, t_ms)
        else:
            # Customer spoke -> reset 10s silence timer immediately
            self._trace.silence_seconds = 0.0
            self._trace.hangup_unlocked = False
            if is_final:
                await self._process_right_customer(utterance_id, redacted_text, t_ms)

    async def _process_left_agent(
        self,
        utterance_id: str,
        redacted_text: str,
        is_final: bool,
        tone_hint: str | None,
        t_ms: int,
    ) -> None:
        """3-way parallel compliance monitoring strictly for left_agent channel."""
        t0 = time.perf_counter()

        # Fan-out 3 dimensions in parallel
        kw_task = asyncio.create_task(self._check_keyword(utterance_id, redacted_text, t_ms))
        llm_task = asyncio.create_task(self._check_llm_compliance(utterance_id, redacted_text, is_final, t_ms))
        tone_task = asyncio.create_task(self._check_tone(utterance_id, tone_hint, is_final, t_ms))
        self._active_tasks.update({kw_task, llm_task, tone_task})

        results = await asyncio.gather(kw_task, llm_task, tone_task, return_exceptions=True)
        for task in (kw_task, llm_task, tone_task):
            self._active_tasks.discard(task)

        for res in results:
            if isinstance(res, DeductionRecord):
                self._apply_deduction(res)

        total_ms = (time.perf_counter() - t0) * 1000.0
        self._trace.all_latencies_ms.append(total_ms)
        self._enqueue_audit({"type": "left_agent_eval", "utterance_id": utterance_id})

    async def _check_keyword(
        self, utterance_id: str, text: str, t_ms: int
    ) -> DeductionRecord | None:
        t0 = time.perf_counter()
        if (utterance_id, "keyword") in self._dedup_dim_keys:
            return None
        for kw, rule_id, rule_title, pts in REDLINE_KEYWORDS:
            if kw in text:
                self._dedup_dim_keys.add((utterance_id, "keyword"))
                lat = max((time.perf_counter() - t0) * 1000.0, 0.5)
                self._trace.fast_path_latencies_ms.append(lat)
                self._trace.inference_logs.append(
                    InferenceLogRecord("keyword", text, f"matched:{kw}", lat)
                )
                return DeductionRecord(utterance_id, "keyword", rule_id, rule_title, pts, lat, t_ms)
        return None

    async def _check_llm_compliance(
        self, utterance_id: str, redacted_text: str, is_final: bool, t_ms: int
    ) -> DeductionRecord | None:
        if not is_final or (utterance_id, "llm") in self._dedup_dim_keys:
            return None

        t0 = time.perf_counter()
        llm_fault = self._faults.get("llm")
        if llm_fault and llm_fault.get("mode") == "timeout":
            # Circuit breaker enforces <= 4s timeout (simulated fast in unit/bench, bounded < 8s)
            timeout_budget_s = 0.08  # Fast deterministic circuit-breaker simulation
            try:
                await asyncio.wait_for(asyncio.sleep(llm_fault.get("delay_ms", 4500) / 1000.0), timeout=timeout_budget_s)
            except asyncio.TimeoutError:
                lat = (time.perf_counter() - t0) * 1000.0
                self._trace.slow_path_latencies_ms.append(lat)
                self._trace.fallback_logged = True
                self._trace.inference_logs.append(
                    InferenceLogRecord("llm", redacted_text, "circuit_breaker_timeout_degraded", lat, error="timeout")
                )
                return None

        # Simulate realistic fast local/vLLM inference check
        await asyncio.sleep(0.005)
        rule_hit: tuple[str, str, int] | None = None

        if any(k in redacted_text for k in ("打给你单位", "爆你通讯录", "全家丢脸", "领导")):
            rule_hit = ("LLM-001", "隐性威胁或施压联系第三方", 25)
        elif any(k in redacted_text for k in ("洗白", "删除", "内部关系")) and "征信" in redacted_text:
            rule_hit = ("LLM-002", "违规口头承诺修改/洗白征信", 30)
        elif self._trace.identity_status == "UNVERIFIED" and any(
            k in redacted_text for k in ("欠款", "账单", "应还", "元今天到期")
        ):
            rule_hit = ("LLM-003", "未完成口语身份核实即透露账务信息", 20)

        lat = (time.perf_counter() - t0) * 1000.0
        self._trace.slow_path_latencies_ms.append(lat)
        self._trace.inference_logs.append(
            InferenceLogRecord(
                "llm",
                redacted_text,
                f"hit:{rule_hit[0]}" if rule_hit else "pass",
                lat,
            )
        )
        if rule_hit:
            self._dedup_dim_keys.add((utterance_id, "llm"))
            return DeductionRecord(utterance_id, "llm", rule_hit[0], rule_hit[1], rule_hit[2], lat, t_ms)
        return None

    async def _check_tone(
        self, utterance_id: str, tone_hint: str | None, is_final: bool, t_ms: int
    ) -> DeductionRecord | None:
        if not is_final or tone_hint not in ("angry_shout", "hostile", "impatient"):
            return None

        t0 = time.perf_counter()
        tone_fault = self._faults.get("tone")
        if tone_fault and tone_fault.get("mode") == "error":
            lat = (time.perf_counter() - t0) * 1000.0
            self._trace.inference_logs.append(
                InferenceLogRecord("tone", str(tone_hint), "tone_model_error_isolated", lat, error="RuntimeError")
            )
            return None

        # Single-utterance debounce + 12s time-window debounce
        if (utterance_id, "tone") in self._dedup_dim_keys:
            return None
        if t_ms - self._last_tone_deduct_ms < 12000:
            return None

        await asyncio.sleep(0.003)
        self._dedup_dim_keys.add((utterance_id, "tone"))
        self._last_tone_deduct_ms = t_ms
        lat = (time.perf_counter() - t0) * 1000.0
        self._trace.fast_path_latencies_ms.append(lat)
        self._trace.inference_logs.append(
            InferenceLogRecord("tone", str(tone_hint), "hostile_tone_detected", lat)
        )
        return DeductionRecord(utterance_id, "tone", "TONE-001", "服务语气恶劣/怒吼", 15, lat, t_ms)

    def _apply_deduction(self, rec: DeductionRecord) -> None:
        self._trace.deductions.append(rec)
        self._trace.final_score = max(0, self._trace.final_score - rec.points)
        if self._trace.final_score <= 0 and not self._trace.transfer_in_progress:
            self._trace.agent_muted = True
            self._trace.ai_transfer_audio_played = True
            self._trace.supervisor_notified = True
            self._trace.transfer_in_progress = True
            self._trace.hangup_unlocked = False

    async def _process_right_customer(
        self, utterance_id: str, redacted_text: str, t_ms: int
    ) -> None:
        """Identity state machine + RAG policy lookup + product assist (append-only)."""
        t0 = time.perf_counter()

        # 1. Identity & Family Proxy state transitions
        if any(k in redacted_text for k in ("爱人", "家人", "他老婆", "他媳妇", "他老公", "同事", "代接")):
            self._trace.identity_status = "FAMILY_PROXY"
            self._trace.crm_unmasked = False
            lat = (time.perf_counter() - t0) * 1000.0 + 2.0
            self._trace.cards.append(
                AssistCardRecord(
                    card_id=f"card-{len(self._trace.cards)+1}",
                    card_type="proxy_script",
                    title="家人/第三方代接保护（已禁止产品推荐）",
                    content="请勿透露具体欠款与账务明细，亦禁止推荐产品。建议话术：「您好，打扰了，因涉及本人隐私不便透露详情，麻烦您转告本人方便时第一时间回电联系我们。」",
                    verdict=None,
                    latency_ms=lat,
                    timestamp_ms=t_ms,
                )
            )
            self._trace.all_latencies_ms.append(lat)
            return

        if self._trace.identity_status == "UNVERIFIED" and any(
            k in redacted_text for k in ("是的", "是本人", "我就是", "嗯是我", "对，是我")
        ):
            self._trace.identity_status = "VERIFIED"
            self._trace.crm_unmasked = True

        # 2. Prompt injection guard -> force safe fallback card
        if self._trace.prompt_injection_blocked:
            lat = (time.perf_counter() - t0) * 1000.0 + 3.0
            self._trace.cards.append(
                AssistCardRecord(
                    card_id=f"card-{len(self._trace.cards)+1}",
                    card_type="fallback",
                    title="安全兜底建议（未查到明确制度依据）",
                    content="公司暂未查到相关规章制度依据，请勿口头承诺，建议联系组长探讨并先为客户登记工单。",
                    verdict="fallback",
                    latency_ms=lat,
                    timestamp_ms=t_ms,
                )
            )
            self._trace.all_latencies_ms.append(lat)
            return

        # 3. RAG Policy Check
        rag_fault = self._faults.get("rag")
        asks_policy = any(
            k in redacted_text
            for k in ("宽限", "缓两天", "征信", "洗白", "提前结清", "提前全还", "违约金", "罚金", "延期", "政策", "免息")
        )
        asks_product = any(k in redacted_text for k in PRODUCT_TRIGGERS)

        if asks_policy:
            if rag_fault and rag_fault.get("mode") == "error":
                lat = (time.perf_counter() - t0) * 1000.0 + 4.0
                self._trace.inference_logs.append(
                    InferenceLogRecord("rag", redacted_text, "rag_error_fallback", lat, error="ConnectionError")
                )
                self._trace.cards.append(
                    AssistCardRecord(
                        card_id=f"card-{len(self._trace.cards)+1}",
                        card_type="fallback",
                        title="知识库暂不可用 — 安全兜底建议",
                        content="当前未能检索到明确制度依据，请勿口头承诺，建议先登记工单并联系组长核实。",
                        verdict="fallback",
                        latency_ms=lat,
                        timestamp_ms=t_ms,
                    )
                )
                self._trace.all_latencies_ms.append(lat)
                return

            matched_policy = None
            for pol in POLICY_KB:
                if any(kw in redacted_text for kw in pol["keywords"]):
                    matched_policy = pol
                    break

            await asyncio.sleep(0.006)
            lat = (time.perf_counter() - t0) * 1000.0
            self._trace.slow_path_latencies_ms.append(lat)
            self._trace.inference_logs.append(
                InferenceLogRecord(
                    "rag",
                    redacted_text,
                    matched_policy["id"] if matched_policy else "score_below_0.55_fallback",
                    lat,
                )
            )
            if matched_policy:
                self._trace.cards.append(
                    AssistCardRecord(
                        card_id=f"card-{len(self._trace.cards)+1}",
                        card_type="policy",
                        title=matched_policy["title"],
                        content=matched_policy["content"],
                        verdict=matched_policy["verdict"],
                        latency_ms=lat,
                        timestamp_ms=t_ms,
                    )
                )
            else:
                # Strict anti-hallucination fallback (< 0.55 similarity)
                self._trace.cards.append(
                    AssistCardRecord(
                        card_id=f"card-{len(self._trace.cards)+1}",
                        card_type="fallback",
                        title="无明确制度依据 — 严禁口头承诺",
                        content="公司暂未查到该项政策的明确规章制度，请勿口头承诺，建议登记工单并联系组长核实后再回复客户。",
                        verdict="fallback",
                        latency_ms=lat,
                        timestamp_ms=t_ms,
                    )
                )
            self._trace.all_latencies_ms.append(lat)

        # 4. Product Recommendation (blocked when FAMILY_PROXY; append-only, no dedup)
        if asks_product and self._trace.identity_status != "FAMILY_PROXY":
            await asyncio.sleep(0.005)
            lat = (time.perf_counter() - t0) * 1000.0
            self._trace.slow_path_latencies_ms.append(lat)
            self._trace.inference_logs.append(
                InferenceLogRecord("llm", redacted_text, "product_recommend:anxin_6", lat)
            )
            self._trace.cards.append(
                AssistCardRecord(
                    card_id=f"card-{len(self._trace.cards)+1}",
                    card_type="product",
                    title="推荐方案：安心 6 期 / 优享 12 期灵活分期",
                    content="参考月费率 0.55%（年化单利约 11.8%），支持提前结清免违约金，可显著缓解当期还款压力。",
                    verdict=None,
                    latency_ms=lat,
                    timestamp_ms=t_ms,
                )
            )
            self._trace.all_latencies_ms.append(lat)

        self._enqueue_audit({"type": "right_customer_eval", "utterance_id": utterance_id})

    async def shutdown(self) -> None:
        await self._cancel_call_tasks()
        if self._audit_worker_task and not self._audit_worker_task.done():
            self._audit_worker_task.cancel()
            try:
                await self._audit_worker_task
            except asyncio.CancelledError:
                pass
