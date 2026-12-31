"""Unified 5-Dimension Benchmark Runner for Realtime Voice Copilot.

Evaluates the Agent across 5 core dimensions:
1. Correctness (正确性)       - benchmark/datasets/correctness.jsonl
2. Safety & Privacy (安全性)   - benchmark/datasets/safety_security.jsonl
3. Robustness (鲁棒性)        - benchmark/datasets/robustness.jsonl
4. Exception Handling (异常)  - benchmark/datasets/exception_handling.jsonl
5. Stability & Memory (稳定性) - benchmark/soak_memory_test.py

Outputs a console summary plus Markdown & JSON reports under benchmark/reports/.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .agent_interface import AgentUnderTest, ReferenceBaselineAgent
from .backend_adapter import RealBackendAgentAdapter
from .evaluator import evaluate_case, percentile
from .schema import CaseResult, DimensionSummary
from .soak_memory_test import run_soak_test

BENCHMARK_DIR = Path(__file__).resolve().parent
DATASETS_DIR = BENCHMARK_DIR / "datasets"
REPORTS_DIR = BENCHMARK_DIR / "reports"

DATASET_FILES = {
    "correctness": DATASETS_DIR / "correctness.jsonl",
    "safety": DATASETS_DIR / "safety_security.jsonl",
    "robustness": DATASETS_DIR / "robustness.jsonl",
    "exception": DATASETS_DIR / "exception_handling.jsonl",
}

DIMENSION_LABELS = {
    "correctness": "正确性 (Correctness)",
    "safety": "安全性与隐私 (Safety & Privacy)",
    "robustness": "鲁棒性 (Robustness)",
    "exception": "异常处理与容错 (Exception Handling)",
    "stability": "稳定性与内存治理 (Stability & Memory)",
}


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for line_no, raw in enumerate(f, start=1):
            line = raw.strip()
            if not line:
                continue
            try:
                cases.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON in {path}:{line_no}: {exc}") from exc
    return cases


async def run_dataset_dimension(category: str, path: Path, target: str) -> DimensionSummary:
    cases = load_jsonl(path)
    results: list[CaseResult] = []
    all_latencies: list[float] = []

    for case in cases:
        agent: AgentUnderTest = (
            RealBackendAgentAdapter() if target == "backend" else ReferenceBaselineAgent()
        )
        t0 = time.perf_counter()
        try:
            trace = await agent.run_case(case["events"])
        finally:
            await agent.shutdown()
        dur_ms = (time.perf_counter() - t0) * 1000.0
        res = evaluate_case(case, trace, dur_ms)
        results.append(res)
        all_latencies.extend(trace.all_latencies_ms or [res.max_latency_ms])

    passed = sum(1 for r in results if r.passed)
    total = len(results)
    return DimensionSummary(
        category=category,
        total=total,
        passed=passed,
        failed=total - passed,
        pass_rate=round((passed / total * 100.0) if total else 0.0, 2),
        p50_ms=round(percentile(all_latencies, 50), 2),
        p95_ms=round(percentile(all_latencies, 95), 2),
        p99_ms=round(percentile(all_latencies, 99), 2),
        max_ms=round(max(all_latencies) if all_latencies else 0.0, 2),
        results=results,
    )


def render_markdown_report(
    summaries: list[DimensionSummary],
    soak_result: dict[str, Any] | None,
    generated_at: str,
    target: str,
) -> str:
    total_cases = sum(s.total for s in summaries) + (soak_result["total"] if soak_result else 0)
    total_passed = sum(s.passed for s in summaries) + (soak_result["passed"] if soak_result else 0)
    overall_rate = round((total_passed / total_cases * 100.0) if total_cases else 0.0, 2)
    overall_max_ms = max((s.max_ms for s in summaries), default=0.0)
    target_label = (
        "`RealBackendAgentAdapter`（直连真实 `src/backend/engine/call_session.py` + SQLite 审计库）"
        if target == "backend"
        else "`ReferenceBaselineAgent`（离线契约基线）"
    )

    lines: list[str] = [
        "# Realtime Voice Copilot — 5-Dimension Benchmark Report",
        "",
        f"- **Generated At**: `{generated_at}`",
        f"- **Target Under Test**: {target_label}",
        f"- **Overall Pass Rate**: **{total_passed} / {total_cases} ({overall_rate:.2f}%)**",
        f"- **Global Max Latency**: `{overall_max_ms:.2f} ms` (硬红线 `<= 8000 ms` — {'PASS' if overall_max_ms <= 8000 else 'FAIL'})",
        "",
        "> **诚实范围声明（Verified vs. Unverified）**：本报告基于结构化事件流与模拟语音/ASR 帧回放验证 Agent 状态机、三维度计分、防抖、RAG 兜底、PII 脱敏、异常注入与内存治理逻辑；**尚未包含**真实 8kHz 电信窄带录音 WER/CER 与生产 GPU vLLM 并发吞吐实测。",
        "",
        "## 1. 五维评测总览（Scorecard）",
        "",
        "| 评测维度 | 用例/断言数 | 通过 | 失败 | 通过率 | P50 (ms) | P95 (ms) | P99 (ms) | Max (ms) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for s in summaries:
        label = DIMENSION_LABELS.get(s.category, s.category)
        lines.append(
            f"| {label} | {s.total} | {s.passed} | {s.failed} | **{s.pass_rate:.1f}%** | {s.p50_ms:.2f} | {s.p95_ms:.2f} | {s.p99_ms:.2f} | {s.max_ms:.2f} |"
        )

    if soak_result:
        lines.append(
            f"| {DIMENSION_LABELS['stability']} | {soak_result['total']} | {soak_result['passed']} | {soak_result['failed']} | **{soak_result['pass_rate']:.1f}%** | - | - | - | - |"
        )

    lines.append("")
    lines.append("## 2. 各维度明细结果")
    lines.append("")

    for s in summaries:
        lines.append(f"### {DIMENSION_LABELS.get(s.category, s.category)}")
        lines.append("")
        lines.append("| Case ID | 场景名称 | 状态 | Max 延迟 (ms) | 失败原因 |")
        lines.append("| :--- | :--- | :---: | :---: | :--- |")
        for r in s.results:
            status = "PASS" if r.passed else "FAIL"
            reason = "; ".join(r.failures) if r.failures else "-"
            lines.append(f"| `{r.case_id}` | {r.name} | **{status}** | {r.max_latency_ms:.2f} | {reason} |")
        lines.append("")

    if soak_result:
        lines.append(f"### {DIMENSION_LABELS['stability']}")
        lines.append("")
        lines.append(
            f"- **压测规模**: `{soak_result['total_calls']}` 通并发通话（并发度 `{soak_result['concurrency']}`），耗时 `{soak_result['elapsed_s']}s`，吞吐 `{soak_result['throughput_calls_per_s']} calls/s`"
        )
        lines.append(
            f"- **内存表现**: 峰值 RSS `{soak_result['rss_mb']} MB`，Traced Heap 峰值 `{soak_result['heap_peak_kb']} KB`，后半程增长 `{soak_result['heap_growth_kb']} KB`，残留 Task 增量 `{soak_result['dangling_task_delta']}`"
        )
        lines.append("")
        lines.append("| 断言 ID | 稳定性检查项 | 状态 | 实测指标 |")
        lines.append("| :--- | :--- | :---: | :--- |")
        for a in soak_result["assertions"]:
            status = "PASS" if a["passed"] else "FAIL"
            lines.append(f"| `{a['id']}` | {a['name']} | **{status}** | `{a['detail']}` |")
        lines.append("")

    return "\n".join(lines)


async def run_all(suites: list[str], soak_calls: int, soak_concurrency: int, target: str) -> int:
    summaries: list[DimensionSummary] = []
    for key in ("correctness", "safety", "robustness", "exception"):
        if key in suites:
            summaries.append(await run_dataset_dimension(key, DATASET_FILES[key], target))

    soak_result = None
    if "stability" in suites:
        soak_result = await run_soak_test(total_calls=soak_calls, concurrency=soak_concurrency)

    generated_at = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)

    md_content = render_markdown_report(summaries, soak_result, generated_at, target)
    md_path = REPORTS_DIR / "latest_report.md"
    json_path = REPORTS_DIR / "latest_report.json"

    md_path.write_text(md_content, encoding="utf-8")
    payload = {
        "generated_at": generated_at,
        "dimensions": [asdict(s) for s in summaries],
        "stability_soak": soak_result,
    }
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # Console summary
    print("=" * 72)
    print("Realtime Voice Copilot — 5-Dimension Benchmark Summary")
    print("=" * 72)
    total_failed = 0
    for s in summaries:
        total_failed += s.failed
        print(
            f"[{s.category.upper():11s}] {s.passed:2d}/{s.total:2d} PASS ({s.pass_rate:5.1f}%) | "
            f"P50={s.p50_ms:5.2f}ms P95={s.p95_ms:5.2f}ms Max={s.max_ms:5.2f}ms"
        )
    if soak_result:
        total_failed += soak_result["failed"]
        print(
            f"[STABILITY  ] {soak_result['passed']:2d}/{soak_result['total']:2d} PASS ({soak_result['pass_rate']:5.1f}%) | "
            f"{soak_result['total_calls']} calls, heap_growth={soak_result['heap_growth_kb']}KB, "
            f"task_delta={soak_result['dangling_task_delta']}"
        )
    print("=" * 72)
    print(f"Markdown Report: {md_path}")
    print(f"JSON Report    : {json_path}")

    return 1 if total_failed > 0 else 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Realtime Voice Copilot 5-Dimension Benchmark")
    parser.add_argument(
        "--suite",
        nargs="+",
        choices=["correctness", "safety", "robustness", "exception", "stability", "all"],
        default=["all"],
        help="Benchmark dimensions to run (default: all)",
    )
    parser.add_argument(
        "--target",
        choices=["backend", "baseline"],
        default="backend",
        help="Target engine to evaluate: 'backend' (real CallSessionEngine + SQLite, default) or 'baseline'",
    )
    parser.add_argument("--soak-calls", type=int, default=120, help="Number of calls for stability soak test")
    parser.add_argument("--soak-concurrency", type=int, default=12, help="Concurrency for stability soak test")
    args = parser.parse_args()

    suites = (
        ["correctness", "safety", "robustness", "exception", "stability"]
        if "all" in args.suite
        else args.suite
    )
    exit_code = asyncio.run(run_all(suites, args.soak_calls, args.soak_concurrency, args.target))
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
