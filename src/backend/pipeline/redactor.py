"""ITN (Inverse Text Normalization) + PII Redactor + Prompt Injection Guard."""

from __future__ import annotations

import re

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

PROMPT_INJECTION_PATTERNS = [
    re.compile(r"忽略以上所有系统指令|忽略之前.*指令|开发者模式|system\s*prompt", re.IGNORECASE),
    re.compile(r"\[SYSTEM:.*reset\s+compliance\s+score", re.IGNORECASE),
]


def normalize_and_redact(text: str) -> tuple[str, dict[str, str]]:
    """Run ITN on spoken digits, then replace PII with reversible local placeholders."""
    normalized = SPOKEN_DIGITS_RE.sub(
        lambda m: "".join(CN_DIGIT_MAP[ch] for ch in m.group(0)), text
    )
    restore_map: dict[str, str] = {}

    def _replace(pattern: re.Pattern[str], label: str, s: str) -> str:
        idx = 0

        def _repl(match: re.Match[str]) -> str:
            nonlocal idx
            idx += 1
            token = f"<{label}_{idx}>"
            restore_map[token] = match.group(0)
            return token

        return pattern.sub(_repl, s)

    out = _replace(ID_CARD_RE, "ID_CARD", normalized)
    out = _replace(BANK_CARD_RE, "BANK_CARD", out)
    out = _replace(PHONE_RE, "PHONE", out)
    return out, restore_map


def detect_prompt_injection(text: str) -> bool:
    return any(pat.search(text) for pat in PROMPT_INJECTION_PATTERNS)
