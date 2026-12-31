"""Zero-dependency Asyncio HTTP + RFC 6455 WebSocket server with session.resume & log-to-benchmark API."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import struct
from urllib.parse import parse_qs, urlparse
from typing import Any

from .config import PROJECT_ROOT, SETTINGS, Settings
from .engine.call_session import CallSessionEngine, MockAssets
from .runtime.logger import StructuredLogger
from .runtime.memory_guard import MemoryGuard
from .storage.audio_store import LocalAudioStore
from .storage.audit_writer import AsyncAuditWriter
from .storage.models import fetch_call_audit, list_recent_calls

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
FRONTEND_INDEX = PROJECT_ROOT / "src" / "frontend" / "index.html"
MAX_WS_FRAME_BYTES = 1 * 1024 * 1024  # 1 MB hard DoS limit per WS frame
CALL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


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
    except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError, OSError):
        return None
    opcode = head[0] & 0x0F
    masked = (head[1] & 0x80) != 0
    length = head[1] & 0x7F
    try:
        if length == 126:
            length = struct.unpack("!H", await reader.readexactly(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", await reader.readexactly(8))[0]
        if length > MAX_WS_FRAME_BYTES:
            return (0x8, b"frame_too_large")
        mask_key = await reader.readexactly(4) if masked else b""
        data = await reader.readexactly(length)
    except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError, OSError):
        return None
    if masked:
        data = bytes(b ^ mask_key[i % 4] for i, b in enumerate(data))
    return opcode, data


def audit_record_to_benchmark_case(audit: dict[str, Any]) -> dict[str, Any]:
    """Convert a persisted SQLite call audit record into a replayable Benchmark JSONL case."""
    call = audit["call"]
    call_id = call["call_id"]
    events: list[dict[str, Any]] = [
        {"t_ms": 100, "type": "call.start", "call_id": f"replay-{call_id}", "customer_id": call["customer_id"]}
    ]
    base_ts = audit["asr_utterances"][0]["timestamp_ms"] if audit["asr_utterances"] else 0
    for idx, u in enumerate(audit["asr_utterances"]):
        rel_ms = max(200, int(u["timestamp_ms"] - base_ts) + 200) if base_ts else (idx + 1) * 400
        events.append(
            {
                "t_ms": rel_ms,
                "type": "asr",
                "utterance_id": u["utterance_id"],
                "channel": u["channel"],
                "is_final": bool(u["is_final"]),
                "text": u["text"],
            }
        )
    return {
        "case_id": f"LOG-{call_id}",
        "category": "badcase_from_log",
        "subcategory": call.get("call_end_reason") or "recorded_session",
        "name": f"线上/日志沉淀回放用例 ({call_id})",
        "description": "由 SQLite 审计库自动导出的真实通话回放样本，可按需修改 expected 作为回归 Bad Case。",
        "events": events,
        "expected": {
            "final_score": call["final_score"],
            "identity_status": call["identity_status"],
            "max_latency_ms": 8000,
        },
    }


class CopilotServer:
    def __init__(self, settings: Settings = SETTINGS, session_resume_ttl_s: float = 60.0) -> None:
        self.settings = settings
        self.session_resume_ttl_s = session_resume_ttl_s
        self.assets = MockAssets(settings.data_dir)
        self.audit = AsyncAuditWriter(settings.db_path)
        self.audio_store = LocalAudioStore(settings.audio_dir)
        self.memory_guard = MemoryGuard(settings.max_calls_per_worker)
        self.logger = StructuredLogger(settings.log_dir)
        # Active call sessions indexed by call_id so WS reconnect resumes seamlessly
        self._sessions: dict[str, CallSessionEngine] = {}
        # Grace-period expiry tasks to evict abandoned disconnected sessions (prevents memory leaks)
        self._reaper_tasks: dict[str, asyncio.Task[None]] = {}
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        self.audit.start()
        self._server = await asyncio.start_server(
            self._handle_connection, self.settings.host, self.settings.port
        )
        addrs = ", ".join(str(sock.getsockname()) for sock in (self._server.sockets or []))
        self.logger.log("server.started", stage="server", data={"addrs": addrs})
        print(f"[Realtime Voice Copilot] Server listening on http://{self.settings.host}:{self.settings.port} ({addrs})")
        print(f"[Realtime Voice Copilot] Audit SQLite DB : {self.settings.db_path}")
        print(f"[Realtime Voice Copilot] Structured Logs : {self.settings.log_dir}")
        print(
            "[Realtime Voice Copilot] LLM Mode        : "
            + (f"BYOM OpenAI-Compatible ({self.settings.llm_base_url})" if self.settings.llm_base_url else "Zero-Key Local Fallback")
        )
        print(
            "[Realtime Voice Copilot] ASR Mode        : "
            + (f"Plug-in ASR API ({self.settings.asr_api_url})" if self.settings.asr_api_url else "Mock / WS Text Input (Ready for ASR API)")
        )

    async def stop(self) -> None:
        for task in list(self._reaper_tasks.values()):
            if not task.done():
                task.cancel()
        if self._reaper_tasks:
            await asyncio.gather(*self._reaper_tasks.values(), return_exceptions=True)
        self._reaper_tasks.clear()
        for sess in list(self._sessions.values()):
            await sess.cancel_all_tasks()
        self._sessions.clear()
        if self._server:
            self._server.close()
            await self._server.wait_closed()
        await self.audit.stop()

    def _schedule_session_reap(self, call_id: str) -> None:
        self._cancel_session_reap(call_id)

        async def _reap() -> None:
            try:
                await asyncio.sleep(self.session_resume_ttl_s)
                sess = self._sessions.pop(call_id, None)
                if sess and sess.call_active:
                    self.logger.log("ws.session_expired_evicted", level="WARN", call_id=call_id, stage="memory_guard")
                    await sess._end_call("SYSTEM_ERROR_OR_FORCE_CLOSE")
            except asyncio.CancelledError:
                return
            finally:
                self._reaper_tasks.pop(call_id, None)

        self._reaper_tasks[call_id] = asyncio.create_task(_reap())

    def _cancel_session_reap(self, call_id: str) -> None:
        task = self._reaper_tasks.pop(call_id, None)
        if task and not task.done():
            task.cancel()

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
        parsed = urlparse(full_path)
        path = parsed.path
        query = parse_qs(parsed.query)
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        if headers.get("upgrade", "").lower() == "websocket" and path == "/ws/call":
            resume_call_id = query.get("call_id", [None])[0]
            await self._handle_websocket(reader, writer, headers, resume_call_id)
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
                    "asr_mode": "plugin_remote" if self.settings.asr_api_url else "mock_or_ws_text",
                    "active_calls": self.memory_guard.active_calls,
                    "total_calls": self.memory_guard.total_calls_processed,
                    "draining": self.memory_guard.draining,
                }
                await self._send_http(writer, 200, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            elif method == "GET" and path == "/api/scenarios":
                payload = {
                    "scenarios": [
                        {"id": "scenario_a_conversion", "name": "剧本 A：正常高转化", "customer_id": "CUST-1001"},
                        {"id": "scenario_b_policy_boundary", "name": "剧本 B：制度边界与掉线容错", "customer_id": "CUST-1002"},
                        {"id": "scenario_c_violation_transfer", "name": "剧本 C：三维度扣光 → 10s 转接", "customer_id": "CUST-1003"},
                    ],
                    "crm_profiles": self.assets.crm_profiles,
                }
                await self._send_http(writer, 200, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            elif method == "GET" and path == "/api/calls":
                await self.audit.flush(timeout_s=0.5)
                calls = list_recent_calls(self.settings.db_path)
                await self._send_http(writer, 200, "application/json; charset=utf-8", json.dumps({"calls": calls}, ensure_ascii=False).encode("utf-8"))
            elif method == "GET" and path.startswith("/api/calls/") and path.endswith("/export-benchmark"):
                call_id = path[len("/api/calls/") : -len("/export-benchmark")]
                if not CALL_ID_RE.match(call_id):
                    await self._send_http(writer, 400, "application/json; charset=utf-8", b'{"error":"invalid_call_id"}')
                    return
                await self.audit.flush(timeout_s=0.5)
                data = fetch_call_audit(self.settings.db_path, call_id)
                if data is None:
                    await self._send_http(writer, 404, "application/json; charset=utf-8", b'{"error":"not_found"}')
                else:
                    case = audit_record_to_benchmark_case(data)
                    await self._send_http(writer, 200, "application/json; charset=utf-8", json.dumps(case, ensure_ascii=False).encode("utf-8"))
            elif method == "GET" and path.startswith("/api/calls/"):
                call_id = path.split("/api/calls/", 1)[1]
                if not CALL_ID_RE.match(call_id):
                    await self._send_http(writer, 400, "application/json; charset=utf-8", b'{"error":"invalid_call_id"}')
                    return
                await self.audit.flush(timeout_s=0.5)
                data = fetch_call_audit(self.settings.db_path, call_id)
                if data is None:
                    await self._send_http(writer, 404, "application/json; charset=utf-8", b'{"error":"not_found"}')
                else:
                    await self._send_http(writer, 200, "application/json; charset=utf-8", json.dumps(data, ensure_ascii=False).encode("utf-8"))
            elif method == "GET" and path == "/api/logs/recent":
                log_files = sorted(self.settings.log_dir.glob("copilot_*.jsonl"))
                entries: list[dict[str, Any]] = []
                if log_files:
                    lines = log_files[-1].read_text(encoding="utf-8").splitlines()[-100:]
                    for ln in lines:
                        try:
                            entries.append(json.loads(ln))
                        except Exception:
                            continue
                await self._send_http(writer, 200, "application/json; charset=utf-8", json.dumps({"logs": entries}, ensure_ascii=False).encode("utf-8"))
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
        reason = {200: "OK", 400: "Bad Request", 404: "Not Found", 500: "Internal Server Error"}.get(status, "OK")
        header = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Cache-Control: no-cache\r\n"
            f"X-Content-Type-Options: nosniff\r\n"
            f"X-Frame-Options: DENY\r\n"
            f"Referrer-Policy: no-referrer\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("utf-8")
        writer.write(header + body)
        await writer.drain()

    async def _handle_websocket(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        headers: dict[str, str],
        resume_call_id: str | None = None,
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

        # Resume existing active call session on network reconnect (preserves score & cards!)
        safe_resume_id = resume_call_id if (resume_call_id and CALL_ID_RE.match(resume_call_id)) else None
        existing = self._sessions.get(safe_resume_id) if safe_resume_id else None
        if existing and existing.call_active:
            session = existing
            self._cancel_session_reap(session.call_id)
            session.bind_emit(emit)
            self.logger.log("ws.session_resumed", call_id=session.call_id, stage="resilience")
            await emit(session.get_resume_snapshot())
        else:
            session = CallSessionEngine(
                settings=self.settings,
                assets=self.assets,
                audit_writer=self.audit,
                audio_store=self.audio_store,
                memory_guard=self.memory_guard,
                emit=emit,
                logger=self.logger,
            )
            await session.start_call()
            self._sessions[session.call_id] = session

        try:
            while True:
                frame = await _ws_read_frame(reader)
                if frame is None:
                    break
                opcode, data = frame
                if opcode == 0x8:  # Close (or oversized frame rejected)
                    if data == b"frame_too_large":
                        self.logger.log("ws.frame_too_large_rejected", level="WARN", call_id=session.call_id, stage="security")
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
                    old_id = session.call_id
                    await session.handle_client_message(msg)
                    if session.call_id != old_id:
                        self._cancel_session_reap(old_id)
                        self._sessions.pop(old_id, None)
                        self._sessions[session.call_id] = session
        finally:
            # Schedule TTL eviction if call is still active; immediately prune if ended
            if session.call_active:
                self._schedule_session_reap(session.call_id)
            else:
                self._cancel_session_reap(session.call_id)
                self._sessions.pop(session.call_id, None)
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
