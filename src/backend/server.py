"""Zero-dependency Asyncio HTTP + RFC 6455 WebSocket server for Realtime Voice Copilot MVP."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import struct
from pathlib import Path
from typing import Any

from .config import PROJECT_ROOT, SETTINGS, Settings
from .engine.call_session import CallSessionEngine, MockAssets
from .runtime.memory_guard import MemoryGuard
from .storage.audio_store import LocalAudioStore
from .storage.audit_writer import AsyncAuditWriter
from .storage.models import fetch_call_audit, list_recent_calls

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
FRONTEND_INDEX = PROJECT_ROOT / "src" / "frontend" / "index.html"


def _ws_encode_frame(payload: bytes, opcode: int = 0x1) -> bytes:
    header = bytearray([0x80 | opcode])
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length < 65536:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    return bytes(header) + payload


async def _ws_read_frame(reader: asyncio.StreamReader) -> tuple[int, bytes] | None:
    try:
        head = await reader.readexactly(2)
    except asyncio.IncompleteReadError:
        return None
    opcode = head[0] & 0x0F
    masked = (head[1] & 0x80) != 0
    length = head[1] & 0x7F
    if length == 126:
        length = struct.unpack("!H", await reader.readexactly(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", await reader.readexactly(8))[0]
    mask_key = await reader.readexactly(4) if masked else b""
    data = await reader.readexactly(length)
    if masked:
        data = bytes(b ^ mask_key[i % 4] for i, b in enumerate(data))
    return opcode, data


class CopilotServer:
    def __init__(self, settings: Settings = SETTINGS) -> None:
        self.settings = settings
        self.assets = MockAssets(settings.data_dir)
        self.audit = AsyncAuditWriter(settings.db_path)
        self.audio_store = LocalAudioStore(settings.audio_dir)
        self.memory_guard = MemoryGuard(settings.max_calls_per_worker)
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        self.audit.start()
        self._server = await asyncio.start_server(
            self._handle_connection, self.settings.host, self.settings.port
        )
        addrs = ", ".join(str(sock.getsockname()) for sock in (self._server.sockets or []))
        print(f"[Realtime Voice Copilot] Server listening on http://{self.settings.host}:{self.settings.port} ({addrs})")
        print(f"[Realtime Voice Copilot] Audit SQLite DB: {self.settings.db_path}")
        print(
            "[Realtime Voice Copilot] LLM Mode: "
            + (f"BYOM OpenAI-Compatible ({self.settings.llm_base_url})" if self.settings.llm_base_url else "Zero-Key Local Fallback")
        )

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
        await self.audit.stop()

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
        except Exception:
            writer.close()
            return

        lines = raw_head.decode("utf-8", errors="replace").split("\r\n")
        if not lines or len(lines[0].split(" ")) < 2:
            writer.close()
            return
        method, full_path = lines[0].split(" ")[:2]
        path = full_path.split("?", 1)[0]
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        if headers.get("upgrade", "").lower() == "websocket" and path == "/ws/call":
            await self._handle_websocket(reader, writer, headers)
            return

        await self._handle_http(method, path, writer)

    async def _handle_http(
        self, method: str, path: str, writer: asyncio.StreamWriter
    ) -> None:
        try:
            if method == "GET" and path in ("/", "/index.html"):
                body = FRONTEND_INDEX.read_bytes()
                await self._send_http(writer, 200, "text/html; charset=utf-8", body)
            elif method == "GET" and path == "/api/health":
                payload = {
                    "status": "ok",
                    "llm_mode": "byom_remote" if self.settings.llm_base_url else "local_fallback",
                    "llm_model": self.settings.llm_model,
                    "active_calls": self.memory_guard.active_calls,
                    "total_calls": self.memory_guard.total_calls_processed,
                    "draining": self.memory_guard.draining,
                }
                await self._send_http(writer, 200, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            elif method == "GET" and path == "/api/scenarios":
                payload = {
                    "scenarios": [
                        {
                            "id": "scenario_a_conversion",
                            "name": "剧本 A：正常高转化（口语核实 → 宽限期允许 → 安心 6 期 → 10s 静音挂断）",
                            "customer_id": "CUST-1001",
                        },
                        {
                            "id": "scenario_b_policy_boundary",
                            "name": "剧本 B：制度边界与容错（洗白征信禁止 → 3年免息兜底 → AI掉线重连）",
                            "customer_id": "CUST-1002",
                        },
                        {
                            "id": "scenario_c_violation_transfer",
                            "name": "剧本 C：三维度叠加违规（分扣光 → 单向静音 + AI播报 + 10s 转接）",
                            "customer_id": "CUST-1003",
                        },
                    ],
                    "crm_profiles": self.assets.crm_profiles,
                }
                await self._send_http(writer, 200, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            elif method == "GET" and path == "/api/calls":
                await self.audit.flush(timeout_s=0.5)
                calls = list_recent_calls(self.settings.db_path)
                await self._send_http(writer, 200, "application/json; charset=utf-8", json.dumps({"calls": calls}, ensure_ascii=False).encode("utf-8"))
            elif method == "GET" and path.startswith("/api/calls/"):
                call_id = path.split("/api/calls/", 1)[1]
                await self.audit.flush(timeout_s=0.5)
                data = fetch_call_audit(self.settings.db_path, call_id)
                if data is None:
                    await self._send_http(writer, 404, "application/json; charset=utf-8", b'{"error":"not_found"}')
                else:
                    await self._send_http(writer, 200, "application/json; charset=utf-8", json.dumps(data, ensure_ascii=False).encode("utf-8"))
            elif method == "GET" and path == "/metrics":
                metrics = self.memory_guard.render_prometheus_metrics().encode("utf-8")
                await self._send_http(writer, 200, "text/plain; version=0.0.4; charset=utf-8", metrics)
            else:
                await self._send_http(writer, 404, "text/plain; charset=utf-8", b"Not Found")
        finally:
            writer.close()

    async def _send_http(
        self, writer: asyncio.StreamWriter, status: int, content_type: str, body: bytes
    ) -> None:
        reason = {200: "OK", 404: "Not Found", 500: "Internal Server Error"}.get(status, "OK")
        header = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Cache-Control: no-cache\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("utf-8")
        writer.write(header + body)
        await writer.drain()

    async def _handle_websocket(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        headers: dict[str, str],
    ) -> None:
        ws_key = headers.get("sec-websocket-key", "")
        accept = base64.b64encode(hashlib.sha1((ws_key + WS_GUID).encode("utf-8")).digest()).decode("utf-8")
        resp = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        ).encode("utf-8")
        writer.write(resp)
        await writer.drain()

        write_lock = asyncio.Lock()

        async def emit(event: dict[str, Any]) -> None:
            if writer.is_closing():
                return
            payload = json.dumps(event, ensure_ascii=False).encode("utf-8")
            async with write_lock:
                try:
                    writer.write(_ws_encode_frame(payload, opcode=0x1))
                    await writer.drain()
                except Exception:
                    pass

        session = CallSessionEngine(
            settings=self.settings,
            assets=self.assets,
            audit_writer=self.audit,
            audio_store=self.audio_store,
            memory_guard=self.memory_guard,
            emit=emit,
        )

        try:
            await session.start_call()
            while True:
                frame = await _ws_read_frame(reader)
                if frame is None:
                    break
                opcode, data = frame
                if opcode == 0x8:  # Close
                    break
                if opcode == 0x9:  # Ping -> Pong
                    async with write_lock:
                        writer.write(_ws_encode_frame(data, opcode=0xA))
                        await writer.drain()
                    continue
                if opcode == 0x1:  # Text JSON
                    try:
                        msg = json.loads(data.decode("utf-8"))
                    except json.JSONDecodeError:
                        continue
                    await session.handle_client_message(msg)
        finally:
            if session.call_active:
                await session._end_call("SYSTEM_ERROR_OR_FORCE_CLOSE")
            await session.cancel_all_tasks()
            writer.close()


async def serve_forever() -> None:
    srv = CopilotServer()
    await srv.start()
    try:
        while True:
            await asyncio.sleep(3600)
    except (asyncio.CancelledError, KeyboardInterrupt):
        await srv.stop()


if __name__ == "__main__":
    try:
        asyncio.run(serve_forever())
    except KeyboardInterrupt:
        pass
