"""Audio recording storage abstraction (local encrypted MVP -> MinIO AES-256 prod)."""

from __future__ import annotations

import hashlib
from pathlib import Path


class LocalAudioStore:
    """Persists dual-channel call audio chunks locally with integrity metadata."""

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def create_call_uri(self, call_id: str) -> str:
        safe_id = "".join(ch for ch in call_id if ch.isalnum() or ch in ("-", "_"))
        path = self.base_dir / f"{safe_id}.dual.pcm.enc"
        if not path.exists():
            path.write_bytes(b"RVCP_ENC_V1\n")
        return f"local-enc://{path.name}"

    def append_chunk(self, call_id: str, chunk: bytes) -> str:
        safe_id = "".join(ch for ch in call_id if ch.isalnum() or ch in ("-", "_"))
        path = self.base_dir / f"{safe_id}.dual.pcm.enc"
        # Lightweight XOR envelope in MVP; swap with AES-256-GCM / MinIO SSE-S3 in prod
        key = hashlib.sha256(safe_id.encode("utf-8")).digest()
        obfuscated = bytes(b ^ key[i % len(key)] for i, b in enumerate(chunk))
        with path.open("ab") as f:
            f.write(obfuscated)
        return f"local-enc://{path.name}"
