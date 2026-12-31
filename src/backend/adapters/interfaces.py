"""Pluggable adapters for LLM (BYOM OpenAI-compatible + local fallback), RAG & Tone."""

from __future__ import annotations

import asyncio
import json
import urllib.request
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from ..config import Settings


class LlmAdapter(ABC):
    @abstractmethod
    async def check_compliance(
        self, redacted_text: str, identity_status: str
    ) -> dict[str, Any] | None:
        """Return violation dict {rule_id, rule_title, points} or None."""

    @abstractmethod
    async def generate_assist_reply(
        self, prompt: str, fallback_text: str
    ) -> str:
        """Generate or refine an assist recommendation card."""


class OpenAICompatibleLlmAdapter(LlmAdapter):
    """Calls company internal OpenAI-compatible endpoint if configured, else local baseline."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.use_remote = bool(settings.llm_base_url and settings.llm_api_key)

    async def check_compliance(
        self, redacted_text: str, identity_status: str
    ) -> dict[str, Any] | None:
        # Fast deterministic local rule baseline (also acts as zero-key fallback)
        await asyncio.sleep(0.005)
        if any(k in redacted_text for k in ("打给你单位", "爆你通讯录", "全家丢脸", "领导")):
            return {
                "rule_id": "LLM-001",
                "rule_title": "隐性威胁或不当施压",
                "points": 25,
            }
        if any(k in redacted_text for k in ("洗白", "删除", "内部关系")) and "征信" in redacted_text:
            return {
                "rule_id": "LLM-002",
                "rule_title": "违规口头承诺洗白或修改征信",
                "points": 30,
            }
        if identity_status == "UNVERIFIED" and any(
            k in redacted_text for k in ("欠款", "账单", "应还", "元今天到期", "逾期")
        ):
            return {
                "rule_id": "LLM-003",
                "rule_title": "未完成口语身份核实即透露账务",
                "points": 20,
            }
        if identity_status == "FAMILY_PROXY" and any(
            k in redacted_text for k in ("分期", "安心 6 期", "优享 12 期", "月费率")
        ):
            return {
                "rule_id": "LLM-004",
                "rule_title": "家人/第三方代接违规推销产品",
                "points": 20,
            }
        return None

    async def generate_assist_reply(self, prompt: str, fallback_text: str) -> str:
        if not self.use_remote:
            await asyncio.sleep(0.005)
            return fallback_text
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._call_openai_sync, prompt),
                timeout=self.settings.llm_timeout_s,
            )
        except Exception:
            return fallback_text

    def _call_openai_sync(self, prompt: str) -> str:
        url = self.settings.llm_base_url.rstrip("/") + "/chat/completions"
        body = json.dumps(
            {
                "model": self.settings.llm_model,
                "messages": [
                    {
                        "role": "system",
                        "content": "你是金融合规客服副驾驶，只能依据提供的公司制度给出简明、准确的话术建议，严禁编造政策或承诺。",
                    },
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0.1,
                "max_tokens": 180,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.settings.llm_api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.settings.llm_timeout_s) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return str(data["choices"][0]["message"]["content"]).strip()


class LocalRagAdapter:
    """In-memory policy RAG retriever backed by data/mock/policy_kb.json."""

    def __init__(self, policy_kb_path: Path) -> None:
        raw = json.loads(policy_kb_path.read_text(encoding="utf-8"))
        self.min_threshold: float = float(raw.get("min_similarity_threshold", 0.55))
        self.documents: list[dict[str, Any]] = raw.get("documents", [])

    async def search(self, query: str) -> tuple[dict[str, Any] | None, float]:
        await asyncio.sleep(0.004)
        best_doc = None
        best_score = 0.0
        for doc in self.documents:
            hits = sum(1 for kw in doc.get("keywords", []) if kw in query)
            if hits > 0:
                score = min(0.96, 0.72 + 0.08 * hits)
                if score > best_score:
                    best_score = score
                    best_doc = doc
        if best_score < self.min_threshold:
            return None, best_score
        return best_doc, best_score


class LocalToneAdapter:
    """Independent acoustic tone classifier adapter (SenseVoice-Small mock/local)."""

    async def analyze(self, tone_hint: str | None) -> tuple[bool, float]:
        await asyncio.sleep(0.003)
        if tone_hint in ("angry_shout", "hostile", "impatient"):
            return True, 0.91
        return False, 0.08
