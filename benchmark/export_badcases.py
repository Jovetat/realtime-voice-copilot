"""Log-to-Benchmark Bad-Case Flywheel CLI.

Exports real calls persisted in SQLite audit DB (data/audit.db) into standardized
Benchmark JSONL cases so online bad cases continuously enrich the regression suite.

Usage:
  python3 -m benchmark.export_badcases --db data/audit.db --max-score 80
  python3 -m benchmark.export_badcases --call-id CALL-1234ABCD
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from src.backend.config import SETTINGS
from src.backend.server import audit_record_to_benchmark_case
from src.backend.storage.models import fetch_call_audit, list_recent_calls

DEFAULT_OUT = Path(__file__).resolve().parent / "datasets" / "badcases_from_logs.jsonl"


def main() -> None:
    parser = argparse.ArgumentParser(description="Export SQLite audit calls into Benchmark JSONL bad cases")
    parser.add_argument("--db", type=Path, default=SETTINGS.db_path, help="Path to SQLite audit DB")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="Output JSONL file path")
    parser.add_argument("--call-id", type=str, default="", help="Export a specific call_id")
    parser.add_argument("--max-score", type=int, default=100, help="Export calls with final_score <= max-score")
    parser.add_argument("--limit", type=int, default=50, help="Max recent calls to scan")
    args = parser.parse_args()

    if not args.db.exists():
        print(f"[export_badcases] Audit DB not found: {args.db} (run ./demo/start.sh first to record calls)")
        return

    call_ids: list[str] = []
    if args.call_id:
        call_ids = [args.call_id]
    else:
        for row in list_recent_calls(args.db, limit=args.limit):
            if int(row.get("final_score", 100)) <= args.max_score:
                call_ids.append(str(row["call_id"]))

    existing_ids: set[str] = set()
    if args.out.exists():
        for raw in args.out.read_text(encoding="utf-8").splitlines():
            if raw.strip():
                try:
                    existing_ids.add(str(json.loads(raw).get("case_id", "")))
                except json.JSONDecodeError:
                    continue

    exported = 0
    skipped = 0
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("a", encoding="utf-8") as f:
        for cid in call_ids:
            audit = fetch_call_audit(args.db, cid)
            if not audit:
                continue
            case = audit_record_to_benchmark_case(audit)
            if case["case_id"] in existing_ids:
                skipped += 1
                continue
            existing_ids.add(case["case_id"])
            f.write(json.dumps(case, ensure_ascii=False) + "\n")
            exported += 1

    print(f"[export_badcases] Exported {exported} new call(s), skipped {skipped} duplicate(s) -> {args.out}")


if __name__ == "__main__":
    main()
