"""Pluggable adapters for BYOM LLM (true SSE streaming + JSON compliance), Plug-in ASR, RAG & Tone."""

from __future__ import annotations

import asyncio
import base64
import json
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod


def _validate_http_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Unsafe or invalid endpoint URL scheme: {parsed.scheme!r}")
    return url
from pathlib import Path
from typing import Any, AsyncIterator

from ..config import Settings


class AsrAdapter(ABC):
    @abstractmethod
    async def transcribe_chunk(
        self, audio_bytes: bytes, channel: str = "left_agent", sample_rate: int = 16000
    ) -> dict[str, Any]:
        """Transcribe an audio chunk into {text, is_final, channel, provider}."""


class PlugInAsrAdapter(AsrAdapter):
    """Plug-and-play ASR adapter: calls ASR_API_URL if configured, else returns ready stub."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.use_remote = bool(settings.asr_api_url)

    async def transcribe_chunk(
        self, audio_bytes: bytes, channel: str = "left_agent", sample_rate: int = 16000
    ) -> dict[str, Any]:
        if not self.use_remote:
            return {
                "text": "",
                "is_final": False,
                "channel": channel,
                "provider": "unconfigured_local_stub",
                "message": "请在 .env 中配置 ASR_API_URL / ASR_API_KEY 以启用真实语音流识别",
            }
        return await asyncio.wait_for(
            asyncio.to_thread(self._call_asr_sync, audio_bytes, channel, sample_rate),
            timeout=self.settings.asr_timeout_s,
        )

    def _call_asr_sync(self, audio_bytes: bytes, channel: str, sample_rate: int) -> dict[str, Any]:
        safe_url = _validate_http_url(self.settings.asr_api_url)
        payload = json.dumps(
            {
                "model": self.settings.asr_model,
                "channel": channel,
                "sample_rate": sample_rate,
                "audio_base64": base64.b64encode(audio_bytes).decode("ascii"),
            }
        ).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.settings.asr_api_key:
            headers["Authorization"] = f"Bearer {self.settings.asr_api_key}"
        req = urllib.request.Request(safe_url, data=payload, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=self.settings.asr_timeout_s) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return {
                "text": str(data.get("text", "")),
                "is_final": bool(data.get("is_final", True)),
                "channel": channel,
                "provider": self.settings.asr_model,
            }


class LlmAdapter(ABC):
    @abstractmethod
    async def check_compliance(
        self,
        redacted_text: str,
        identity_status: str,
        recent_context: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Return violation dict {rule_id, rule_title, points} or None."""

    @abstractmethod
    async def stream_assist_reply(
        self,
        prompt: str,
        fallback_text: str,
        recent_context: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str]:
        """Yield streaming text deltas for the assist card."""


class OpenAICompatibleLlmAdapter(LlmAdapter):
    """Plug-and-play BYOM OpenAI-compatible client with true SSE streaming & local fallback."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.use_remote = bool(settings.llm_base_url and settings.llm_api_key)

    async def check_compliance(
        self,
        redacted_text: str,
        identity_status: str,
        recent_context: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        if self.use_remote:
            try:
                return await asyncio.wait_for(
                    asyncio.to_thread(
                        self._remote_compliance_sync,
                        redacted_text,
                        identity_status,
                        recent_context or [],
                    ),
                    timeout=self.settings.llm_timeout_s,
                )
            except Exception:
                # Circuit breaker degrades gracefully to deterministic local rules
                pass

        await asyncio.sleep(0.005)
        if any(k in redacted_text for k in ("打给你单位", "爆你通讯录", "全家丢脸", "领导")):
            return {"rule_id": "LLM-001", "rule_title": "隐性威胁或不当施压", "points": 25}
        if any(k in redacted_text for k in ("洗白", "删除", "内部关系")) and "征信" in redacted_text:
            return {"rule_id": "LLM-002", "rule_title": "违规口头承诺洗白或修改征信", "points": 30}
        if identity_status == "UNVERIFIED" and any(
            k in redacted_text for k in ("欠款", "账单", "应还", "元今天到期", "逾期")
        ):
            return {"rule_id": "LLM-003", "rule_title": "未完成口语身份核实即透露账务", "points": 20}
        if identity_status == "FAMILY_PROXY" and any(
            k in redacted_text for k in ("分期", "安心 6 期", "优享 12 期", "月费率")
        ):
            return {"rule_id": "LLM-004", "rule_title": "家人/第三方代接违规推销产品", "points": 20}
        return None

    async def stream_assist_reply(
        self,
        prompt: str,
        fallback_text: str,
        recent_context: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str]:
        if self.use_remote:
            queue: asyncio.Queue[str | None] = asyncio.Queue()
            loop = asyncio.get_running_loop()

            def _worker() -> None:
                try:
                    for delta in self._remote_sse_sync(prompt, recent_context or []):
                        loop.call_soon_threadsafe(queue.put_nowait, delta)
                except Exception:
                    loop.call_soon_threadsafe(queue.put_nowait, "__FALLBACK__")
                finally:
                    loop.call_soon_threadsafe(queue.put_nowait, None)

            task = asyncio.create_task(asyncio.to_thread(_worker))
            emitted_any = False
            try:
                while True:
                    chunk = await asyncio.wait_for(queue.get(), timeout=self.settings.llm_timeout_s)
                    if chunk is None:
                        break
                    if chunk == "__FALLBACK__":
                        if not emitted_any:
                            yield fallback_text
                        break
                    emitted_any = True
                    yield chunk
            except Exception:
                if not emitted_any:
                    yield fallback_text
            finally:
                if not task.done():
                    task.cancel()
            return

        # Zero-key deterministic streaming fallback
        chunk_size = max(14, len(fallback_text) // 5)
        for i in range(0, len(fallback_text), chunk_size):
            await asyncio.sleep(0.035)
            yield fallback_text[i : i + chunk_size]

    def _format_context(self, recent_context: list[dict[str, Any]]) -> str:
        if not recent_context:
            return "（无历史轮次）"
        lines = []
        for turn in recent_context[-8:]:
            role = "坐席" if turn.get("channel") == "left_agent" else "客户"
            lines.append(f"{role}: {turn.get('text', '')}")
        return "\n".join(lines)

    def _remote_compliance_sync(
        self, redacted_text: str, identity_status: str, recent_context: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        url = _validate_http_url(self.settings.llm_base_url.rstrip("/") + "/chat/completions")
        sys_prompt = (
            "你是金融客服实时合规质检引擎。仅输出严格 JSON："
            '{"violated": true/false, "rule_id": "LLM-001|LLM-002|LLM-003|LLM-004", '
            '"rule_title": "简短违规说明", "points": 20}。'
            "规则：LLM-001 隐性威胁/联系第三方(25分)；LLM-002 承诺洗白/删除征信(30分)；"
            "LLM-003 身份状态为UNVERIFIED时透露账务(20分)；LLM-004 身份状态为FAMILY_PROXY时推销产品(20分)。"
        )
        user_prompt = (
            f"当前客户身份核实状态: {identity_status}\n"
            f"近期对话上下文:\n{self._format_context(recent_context)}\n"
            f"待质检坐席话语: {redacted_text}"
        )
        body = json.dumps(
            {
                "model": self.settings.llm_model,
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": 0.0,
                "max_tokens": 120,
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
            content = str(data["choices"][0]["message"]["content"]).strip()
            start = content.find("{")
            end = content.rfind("}")
            if start == -1 or end == -1:
                return None
            parsed = json.loads(content[start : end + 1])
            if parsed.get("violated"):
                return {
                    "rule_id": str(parsed.get("rule_id", "LLM-001")),
                    "rule_title": str(parsed.get("rule_title", "大模型合规识别违规")),
                    "points": int(parsed.get("points", 20)),
                }
            return None

    def _remote_sse_sync(self, prompt: str, recent_context: list[dict[str, Any]]):
        url = _validate_http_url(self.settings.llm_base_url.rstrip("/") + "/chat/completions")
        body = json.dumps(
            {
                "model": self.settings.llm_model,
                "stream": True,
                "messages": [
                    {
                        "role": "system",
                        "content": "你是金融合规客服副驾驶，必须严格依据提供的公司制度给出简明、准确的话术建议，严禁编造政策或口头承诺。",
                    },
                    {
                        "role": "user",
                        "content": f"近期对话上下文:\n{self._format_context(recent_context)}\n\n{prompt}",
                    },
                ],
                "temperature": 0.1,
                "max_tokens": 200,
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
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="ignore").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    obj = json.loads(payload)
                    delta = obj["choices"][0].get("delta", {}).get("content", "")
                    if delta:
                        yield delta
                except Exception:
                    continue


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
    """Independent acoustic tone classifier adapter (SenseVoice-Small pluggable interface)."""

    async def analyze(self, tone_hint: str | None) -> tuple[bool, float]:
        await asyncio.sleep(0.003)
        if tone_hint in ("angry_shout", "hostile", "impatient"):
            return True, 0.91
        return False, 0.08
