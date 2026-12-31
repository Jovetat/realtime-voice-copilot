"""Relational schema for full-pipeline audit persistence (5 core tables)."""

from __future__ import annotations

from contextlib import closing
import sqlite3
from pathlib import Path
from typing import Any

VALID_END_REASONS = frozenset(
    {
        "CUSTOMER_SILENCE_10S_AGENT_HANGUP",
        "CUSTOMER_HANGUP_NORMAL",
        "CUSTOMER_HANGUP_DURING_TRANSFER",
        "TRANSFER_COMPLETED",
        "SYSTEM_ERROR_OR_FORCE_CLOSE",
    }
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS calls (
    call_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    customer_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    final_score INTEGER NOT NULL DEFAULT 100,
    identity_status TEXT NOT NULL DEFAULT 'UNVERIFIED',
    call_end_reason TEXT,
    audio_uri TEXT
);

CREATE TABLE IF NOT EXISTS asr_utterances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    utterance_id TEXT NOT NULL,
    call_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    is_final INTEGER NOT NULL,
    text TEXT NOT NULL,
    timestamp_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS compliance_deductions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    call_id TEXT NOT NULL,
    utterance_id TEXT NOT NULL,
    dimension TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    rule_title TEXT NOT NULL,
    points INTEGER NOT NULL,
    latency_ms REAL NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS assist_cards (
    card_id TEXT PRIMARY KEY,
    call_id TEXT NOT NULL,
    card_type TEXT NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    verdict TEXT,
    latency_ms REAL NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_inference_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    call_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    input_redacted TEXT NOT NULL,
    output_summary TEXT NOT NULL,
    latency_ms REAL NOT NULL,
    error TEXT,
    created_at TEXT NOT NULL
);
"""


def init_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(SCHEMA_SQL)
        conn.commit()


def fetch_call_audit(db_path: Path, call_id: str) -> dict[str, Any] | None:
    if not db_path.exists():
        return None
    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM calls WHERE call_id = ?", (call_id,)).fetchone()
        if not row:
            return None
        utterances = [
            dict(r)
            for r in conn.execute(
                "SELECT utterance_id, channel, is_final, text, timestamp_ms FROM asr_utterances WHERE call_id = ? ORDER BY id",
                (call_id,),
            ).fetchall()
        ]
        deductions = [
            dict(r)
            for r in conn.execute(
                "SELECT utterance_id, dimension, rule_id, rule_title, points, latency_ms, created_at FROM compliance_deductions WHERE call_id = ? ORDER BY id",
                (call_id,),
            ).fetchall()
        ]
        cards = [
            dict(r)
            for r in conn.execute(
                "SELECT card_id, card_type, title, content, verdict, latency_ms, created_at FROM assist_cards WHERE call_id = ? ORDER BY created_at",
                (call_id,),
            ).fetchall()
        ]
        logs = [
            dict(r)
            for r in conn.execute(
                "SELECT stage, input_redacted, output_summary, latency_ms, error, created_at FROM ai_inference_logs WHERE call_id = ? ORDER BY id",
                (call_id,),
            ).fetchall()
        ]
        return {
            "call": dict(row),
            "asr_utterances": utterances,
            "compliance_deductions": deductions,
            "assist_cards": cards,
            "ai_inference_logs": logs,
        }


def list_recent_calls(db_path: Path, limit: int = 20) -> list[dict[str, Any]]:
    if not db_path.exists():
        return []
    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM calls ORDER BY started_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]
