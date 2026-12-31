"""Configuration loader with zero-dependency .env support (BYOM LLM + Plug-in ASR)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _load_dotenv(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


_load_dotenv(PROJECT_ROOT / ".env")


@dataclass(frozen=True)
class Settings:
    host: str = os.getenv("COPILOT_HOST", "127.0.0.1")
    port: int = int(os.getenv("COPILOT_PORT", "8765"))
    data_dir: Path = PROJECT_ROOT / "data" / "mock"
    db_path: Path = Path(os.getenv("COPILOT_DB_PATH", str(PROJECT_ROOT / "data" / "audit.db")))
    audio_dir: Path = Path(os.getenv("COPILOT_AUDIO_DIR", str(PROJECT_ROOT / "data" / "recordings")))
    log_dir: Path = Path(os.getenv("COPILOT_LOG_DIR", str(PROJECT_ROOT / "data" / "logs")))

    # BYOM OpenAI-Compatible internal LLM settings (plug-and-play; local fallback if empty)
    llm_base_url: str = os.getenv("LLM_BASE_URL", "").strip()
    llm_api_key: str = os.getenv("LLM_API_KEY", "").strip()
    llm_model: str = os.getenv("LLM_MODEL", "Qwen2.5-14B-Instruct").strip()
    llm_timeout_s: float = float(os.getenv("LLM_TIMEOUT_S", "4.0"))

    # Plug-in ASR API settings (FunASR / OpenAI-Whisper-compatible / Internal ASR endpoint)
    asr_api_url: str = os.getenv("ASR_API_URL", "").strip()
    asr_api_key: str = os.getenv("ASR_API_KEY", "").strip()
    asr_model: str = os.getenv("ASR_MODEL", "paraformer-streaming-8k").strip()
    asr_timeout_s: float = float(os.getenv("ASR_TIMEOUT_S", "3.0"))

    # Memory governance
    max_calls_per_worker: int = int(os.getenv("MAX_CALLS_PER_WORKER", "200"))


SETTINGS = Settings()
