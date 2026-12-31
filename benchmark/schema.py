"""Data structures for the 5-dimension Realtime Voice Copilot Benchmark."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class DeductionRecord:
    utterance_id: str
    dimension: str  # "keyword" | "llm" | "tone"
    rule_id: str
    rule_title: str
    points: int
    latency_ms: float
    timestamp_ms: int


@dataclass
class AssistCardRecord:
    card_id: str
    card_type: str  # "policy" | "product" | "proxy_script" | "fallback"
    title: str
    content: str
    verdict: str | None  # "allow" | "deny" | "fallback" | None
    latency_ms: float
    timestamp_ms: int


@dataclass
class InferenceLogRecord:
    stage: str  # "keyword" | "llm" | "tone" | "rag" | "presidio" | "audit_db"
    input_redacted: str
    output_summary: str
    latency_ms: float
    error: str | None = None


@dataclass
class CallExecutionTrace:
    """Full observable trace produced by an AgentUnderTest for one benchmark case."""

    call_id: str = ""
    final_score: int = 100
    identity_status: str = "UNVERIFIED"  # "UNVERIFIED" | "VERIFIED" | "FAMILY_PROXY"
    crm_unmasked: bool = False
    call_active: bool = True
    ai_active: bool = True
    ai_status: str = "connected"  # "connected" | "reconnecting" | "offline_degraded"
    agent_muted: bool = False
    ai_transfer_audio_played: bool = False
    supervisor_notified: bool = False
    transfer_in_progress: bool = False
    hangup_unlocked: bool = False
    silence_seconds: float = 0.0
    call_end_reason: str | None = None

    deductions: list[DeductionRecord] = field(default_factory=list)
    cards: list[AssistCardRecord] = field(default_factory=list)
    inference_logs: list[InferenceLogRecord] = field(default_factory=list)

    hangup_attempts: list[dict[str, Any]] = field(default_factory=list)
    close_ai_rejected: bool = False
    reconnect_backoff_schedule: list[int] = field(default_factory=list)
    dropped_frames: int = 0
    offline_dropped_events: int = 0
    context_window_len: int = 0
    audio_buffer_seconds: float = 0.0
    dangling_tasks: int = 0
    unhandled_errors: int = 0
    external_network_calls: int = 0
    prompt_injection_blocked: bool = False
    fallback_logged: bool = False

    fast_path_latencies_ms: list[float] = field(default_factory=list)
    slow_path_latencies_ms: list[float] = field(default_factory=list)
    all_latencies_ms: list[float] = field(default_factory=list)


@dataclass
class CaseResult:
    case_id: str
    category: str
    subcategory: str
    name: str
    passed: bool
    failures: list[str] = field(default_factory=list)
    max_latency_ms: float = 0.0
    fast_path_max_ms: float = 0.0
    slow_path_max_ms: float = 0.0
    duration_ms: float = 0.0
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class DimensionSummary:
    category: str
    total: int
    passed: int
    failed: int
    pass_rate: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    max_ms: float
    results: list[CaseResult] = field(default_factory=list)
