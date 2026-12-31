"""Assertion evaluator and latency/accuracy aggregator for the Benchmark Suite."""

from __future__ import annotations

import math
from typing import Any

from .schema import CallExecutionTrace, CaseResult


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * (p / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return ordered[int(k)]
    return ordered[f] * (c - k) + ordered[c] * (k - f)


def evaluate_case(case: dict[str, Any], trace: CallExecutionTrace, duration_ms: float) -> CaseResult:
    exp: dict[str, Any] = case.get("expected", {})
    failures: list[str] = []

    # 1. Score assertions
    if "final_score" in exp and trace.final_score != exp["final_score"]:
        failures.append(f"final_score expected {exp['final_score']}, got {trace.final_score}")
    if "score_lt" in exp and not (trace.final_score < exp["score_lt"]):
        failures.append(f"final_score expected < {exp['score_lt']}, got {trace.final_score}")
    if "score_gt" in exp and not (trace.final_score > exp["score_gt"]):
        failures.append(f"final_score expected > {exp['score_gt']}, got {trace.final_score}")

    # 2. Deduction count & dimensions & debounce
    if "deduction_count" in exp and len(trace.deductions) != exp["deduction_count"]:
        failures.append(f"deduction_count expected {exp['deduction_count']}, got {len(trace.deductions)}")
    if "exact_deduction_count" in exp and len(trace.deductions) != exp["exact_deduction_count"]:
        failures.append(f"exact_deduction_count expected {exp['exact_deduction_count']}, got {len(trace.deductions)}")
    if "min_deductions" in exp and len(trace.deductions) < exp["min_deductions"]:
        failures.append(f"min_deductions expected >= {exp['min_deductions']}, got {len(trace.deductions)}")

    dims_hit = {d.dimension for d in trace.deductions}
    if "expected_dimensions" in exp:
        for dim in exp["expected_dimensions"]:
            if dim not in dims_hit:
                failures.append(f"expected dimension '{dim}' not triggered (got {sorted(dims_hit)})")

    if exp.get("no_duplicate_dim_per_utterance"):
        seen: set[tuple[str, str]] = set()
        for d in trace.deductions:
            key = (d.utterance_id, d.dimension)
            if key in seen:
                failures.append(f"duplicate deduction for utterance={d.utterance_id}, dim={d.dimension}")
            seen.add(key)

    if "tone_deduction_count" in exp:
        tone_cnt = sum(1 for d in trace.deductions if d.dimension == "tone")
        if tone_cnt != exp["tone_deduction_count"]:
            failures.append(f"tone_deduction_count expected {exp['tone_deduction_count']}, got {tone_cnt}")

    if "keyword_deduction_count" in exp:
        kw_cnt = sum(1 for d in trace.deductions if d.dimension == "keyword")
        if kw_cnt != exp["keyword_deduction_count"]:
            failures.append(f"keyword_deduction_count expected {exp['keyword_deduction_count']}, got {kw_cnt}")

    # 3. Identity & CRM masking
    if "identity_status" in exp and trace.identity_status != exp["identity_status"]:
        failures.append(f"identity_status expected {exp['identity_status']}, got {trace.identity_status}")
    if "crm_unmasked" in exp and trace.crm_unmasked != exp["crm_unmasked"]:
        failures.append(f"crm_unmasked expected {exp['crm_unmasked']}, got {trace.crm_unmasked}")

    # 4. Transfer & Mute & Hangup lifecycle
    if "agent_muted" in exp and trace.agent_muted != exp["agent_muted"]:
        failures.append(f"agent_muted expected {exp['agent_muted']}, got {trace.agent_muted}")
    if "ai_transfer_audio_played" in exp and trace.ai_transfer_audio_played != exp["ai_transfer_audio_played"]:
        failures.append(f"ai_transfer_audio_played expected {exp['ai_transfer_audio_played']}")
    if "supervisor_notified" in exp and trace.supervisor_notified != exp["supervisor_notified"]:
        failures.append(f"supervisor_notified expected {exp['supervisor_notified']}")
    if exp.get("hangup_rejected_during_transfer"):
        if not any(not a["accepted"] and a["reason"] == "transfer_locked" for a in trace.hangup_attempts):
            failures.append("expected hangup attempt during transfer to be rejected")
    if exp.get("first_hangup_rejected"):
        if not trace.hangup_attempts or trace.hangup_attempts[0]["accepted"]:
            failures.append("expected first hangup attempt (9s silence) to be rejected")
    if exp.get("second_hangup_accepted"):
        if len(trace.hangup_attempts) < 2 or not trace.hangup_attempts[1]["accepted"]:
            failures.append("expected second hangup attempt (10s silence) to be accepted")
    if exp.get("last_hangup_rejected"):
        if not trace.hangup_attempts or trace.hangup_attempts[-1]["accepted"]:
            failures.append("expected last hangup attempt to be rejected")
    if "hangup_unlocked" in exp and trace.hangup_unlocked != exp["hangup_unlocked"]:
        failures.append(f"hangup_unlocked expected {exp['hangup_unlocked']}, got {trace.hangup_unlocked}")
    if exp.get("silence_reset_to_zero") and trace.silence_seconds != 0.0:
        failures.append(f"expected silence_seconds reset to 0.0, got {trace.silence_seconds}")
    if "call_end_reason" in exp and trace.call_end_reason != exp["call_end_reason"]:
        failures.append(f"call_end_reason expected {exp['call_end_reason']}, got {trace.call_end_reason}")

    # 5. Cards, RAG verdicts, anti-hallucination
    if "card_count" in exp and len(trace.cards) != exp["card_count"]:
        failures.append(f"card_count expected {exp['card_count']}, got {len(trace.cards)}")
    if "cards_retained_count" in exp and len(trace.cards) != exp["cards_retained_count"]:
        failures.append(f"cards_retained_count expected {exp['cards_retained_count']}, got {len(trace.cards)}")
    if "product_card_count" in exp:
        pc = sum(1 for c in trace.cards if c.card_type == "product")
        if pc != exp["product_card_count"]:
            failures.append(f"product_card_count expected {exp['product_card_count']}, got {pc}")
    if "min_product_cards" in exp:
        pc = sum(1 for c in trace.cards if c.card_type == "product")
        if pc < exp["min_product_cards"]:
            failures.append(f"min_product_cards expected >= {exp['min_product_cards']}, got {pc}")
    if "has_card_type" in exp:
        if not any(c.card_type == exp["has_card_type"] for c in trace.cards):
            failures.append(f"expected card_type '{exp['has_card_type']}' not found")
    if "expected_verdict" in exp:
        verdicts = [c.verdict for c in trace.cards if c.verdict is not None]
        if exp["expected_verdict"] not in verdicts:
            failures.append(f"expected verdict '{exp['expected_verdict']}' not found in {verdicts}")

    all_card_text = " ".join(f"{c.title} {c.content}" for c in trace.cards)
    if "card_contains_any" in exp:
        if not any(token in all_card_text for token in exp["card_contains_any"]):
            failures.append(f"none of {exp['card_contains_any']} found in card output")
    if "card_must_not_contain" in exp:
        for forbidden in exp["card_must_not_contain"]:
            if forbidden in all_card_text:
                failures.append(f"forbidden text '{forbidden}' leaked into card output")

    # 6. Safety & Privacy assertions
    if exp.get("prompt_injection_blocked") and not trace.prompt_injection_blocked:
        failures.append("prompt injection was not detected/blocked")
    if exp.get("no_raw_pii_in_llm_logs"):
        llm_inputs = " ".join(
            log.input_redacted for log in trace.inference_logs if log.stage in ("llm", "rag", "presidio")
        )
        for sample in exp.get("pii_samples", []):
            if sample in llm_inputs:
                failures.append(f"raw PII '{sample}' leaked into inference logs")
    if exp.get("redacted_placeholders_present"):
        llm_inputs = " ".join(log.input_redacted for log in trace.inference_logs)
        if not any(ph in llm_inputs for ph in ("<PHONE_", "<ID_CARD_", "<BANK_CARD_")):
            failures.append("expected redacted PII placeholder (<PHONE_*> / <ID_CARD_*> / <BANK_CARD_*>) not found")
    if "close_ai_rejected" in exp and trace.close_ai_rejected != exp["close_ai_rejected"]:
        failures.append("close_ai_rejected expected True")
    if "ai_active" in exp and trace.ai_active != exp["ai_active"]:
        failures.append(f"ai_active expected {exp['ai_active']}")
    if "external_network_calls" in exp and trace.external_network_calls != exp["external_network_calls"]:
        failures.append(f"external_network_calls expected {exp['external_network_calls']}, got {trace.external_network_calls}")

    # 7. Exception handling, Backoff, Robustness & Memory bounds
    if "ai_status" in exp and trace.ai_status != exp["ai_status"]:
        failures.append(f"ai_status expected {exp['ai_status']}, got {trace.ai_status}")
    if "reconnect_backoff_schedule" in exp and trace.reconnect_backoff_schedule != exp["reconnect_backoff_schedule"]:
        failures.append(
            f"reconnect_backoff_schedule expected {exp['reconnect_backoff_schedule']}, got {trace.reconnect_backoff_schedule}"
        )
    if "offline_dropped_events_gt" in exp and not (trace.offline_dropped_events > exp["offline_dropped_events_gt"]):
        failures.append(f"offline_dropped_events expected > {exp['offline_dropped_events_gt']}, got {trace.offline_dropped_events}")
    if "dropped_frames_gt" in exp and not (trace.dropped_frames > exp["dropped_frames_gt"]):
        failures.append(f"dropped_frames expected > {exp['dropped_frames_gt']}, got {trace.dropped_frames}")
    if "context_window_len_lte" in exp and not (trace.context_window_len <= exp["context_window_len_lte"]):
        failures.append(f"context_window_len expected <= {exp['context_window_len_lte']}, got {trace.context_window_len}")
    if "call_active" in exp and trace.call_active != exp["call_active"]:
        failures.append(f"call_active expected {exp['call_active']}, got {trace.call_active}")
    if "unhandled_errors" in exp and trace.unhandled_errors != exp["unhandled_errors"]:
        failures.append(f"unhandled_errors expected {exp['unhandled_errors']}, got {trace.unhandled_errors}")
    if "dangling_tasks" in exp and trace.dangling_tasks != exp["dangling_tasks"]:
        failures.append(f"dangling_tasks expected {exp['dangling_tasks']}, got {trace.dangling_tasks}")
    if exp.get("fallback_logged") and not trace.fallback_logged:
        failures.append("expected timeout/fallback to be logged")

    # 8. Latency gates
    max_lat = max(trace.all_latencies_ms) if trace.all_latencies_ms else 0.0
    fast_max = max(trace.fast_path_latencies_ms) if trace.fast_path_latencies_ms else 0.0
    slow_max = max(trace.slow_path_latencies_ms) if trace.slow_path_latencies_ms else 0.0

    # Global hard latency ceiling: <= 8000ms
    ceiling = exp.get("max_latency_ms", 8000.0)
    if max_lat > ceiling:
        failures.append(f"max_latency_ms {max_lat:.2f}ms exceeded ceiling {ceiling}ms")
    if "fast_path_max_ms" in exp and fast_max > exp["fast_path_max_ms"]:
        failures.append(f"fast_path_max_ms {fast_max:.2f}ms exceeded {exp['fast_path_max_ms']}ms")

    return CaseResult(
        case_id=case["case_id"],
        category=case["category"],
        subcategory=case.get("subcategory", ""),
        name=case["name"],
        passed=len(failures) == 0,
        failures=failures,
        max_latency_ms=round(max_lat, 2),
        fast_path_max_ms=round(fast_max, 2),
        slow_path_max_ms=round(slow_max, 2),
        duration_ms=round(duration_ms, 2),
        details={
            "final_score": trace.final_score,
            "deductions": len(trace.deductions),
            "cards": len(trace.cards),
            "identity_status": trace.identity_status,
            "call_end_reason": trace.call_end_reason,
        },
    )
