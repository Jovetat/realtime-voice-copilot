"""End-to-End HTTP + RFC 6455 WebSocket Security, Resume & TTL Reaper Integration Tests.

Uses an in-memory full-duplex byte stream connected directly to CopilotServer._handle_connection,
exercising exact HTTP/1.1 parsing, security headers, RFC 6455 WebSocket handshakes & binary framing,
session.resume, multi-turn PII redaction, 1MB frame DoS protection, and zombie-session TTL eviction
with zero port conflicts in any CI or sandboxed environment.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import struct
import tempfile
import unittest
from pathlib import Path
from typing import Any

from src.backend.adapters.interfaces import _validate_http_url
from src.backend.config import PROJECT_ROOT, Settings
from src.backend.server import CopilotServer


class _PipeWriter:
    """Minimal StreamWriter feeding bytes into a paired asyncio.StreamReader."""

    def __init__(self, target_reader: asyncio.StreamReader) -> None:
        self._target = target_reader
        self._closed = False

    def write(self, data: bytes) -> None:
        if not self._closed:
            self._target.feed_data(data)

    async def drain(self) -> None:
        await asyncio.sleep(0)

    def is_closing(self) -> bool:
        return self._closed

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._target.feed_eof()

    async def wait_closed(self) -> None:
        await asyncio.sleep(0)


def _open_pipe(server: CopilotServer) -> tuple[asyncio.StreamReader, _PipeWriter, asyncio.Task[None]]:
    c2s_reader = asyncio.StreamReader()
    s2c_reader = asyncio.StreamReader()
    client_writer = _PipeWriter(c2s_reader)
    server_writer = _PipeWriter(s2c_reader)
    task = asyncio.create_task(server._handle_connection(c2s_reader, server_writer))  # type: ignore[arg-type]
    return s2c_reader, client_writer, task


def _build_masked_ws_frame(payload: bytes, opcode: int = 0x1) -> bytes:
    mask = os.urandom(4)
    header = bytearray([0x80 | opcode])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return bytes(header) + masked


async def _read_server_ws_frame(reader: asyncio.StreamReader) -> dict[str, Any]:
    head = await asyncio.wait_for(reader.readexactly(2), timeout=3.0)
    length = head[1] & 0x7F
    if length == 126:
        length = struct.unpack("!H", await reader.readexactly(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", await reader.readexactly(8))[0]
    data = await asyncio.wait_for(reader.readexactly(length), timeout=3.0)
    return json.loads(data.decode("utf-8"))


async def _http_get(server: CopilotServer, path: str) -> tuple[int, dict[str, str], bytes]:
    reader, writer, task = _open_pipe(server)
    req = f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode("utf-8")
    writer.write(req)
    await writer.drain()
    raw = await asyncio.wait_for(reader.read(), timeout=3.0)
    writer.close()
    await task

    head_bytes, _, body = raw.partition(b"\r\n\r\n")
    lines = head_bytes.decode("utf-8").split("\r\n")
    status = int(lines[0].split(" ")[1])
    headers: dict[str, str] = {}
    for ln in lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return status, headers, body


async def _ws_connect(
    server: CopilotServer, path: str = "/ws/call"
) -> tuple[asyncio.StreamReader, _PipeWriter, asyncio.Task[None]]:
    reader, writer, task = _open_pipe(server)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    req = (
        f"GET {path} HTTP/1.1\r\n"
        "Host: 127.0.0.1:8765\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    ).encode("utf-8")
    writer.write(req)
    await writer.drain()
    handshake = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=3.0)
    assert b"101 Switching Protocols" in handshake, f"WS handshake failed: {handshake!r}"
    return reader, writer, task


class ServerE2ETest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.settings = Settings(
            host="127.0.0.1",
            port=0,
            data_dir=PROJECT_ROOT / "data" / "mock",
            db_path=tmp / "e2e_audit.db",
            audio_dir=tmp / "recordings",
            log_dir=tmp / "logs",
            llm_base_url="",
            llm_api_key="",
            asr_api_url="",
        )
        self.server = CopilotServer(settings=self.settings, session_resume_ttl_s=0.2)
        self.server.audit.start()

    async def asyncTearDown(self) -> None:
        await self.server.stop()
        self._tmp.cleanup()

    async def test_1_http_endpoints_security_headers_and_validation(self) -> None:
        for path in ("/", "/api/health", "/api/scenarios", "/metrics", "/api/logs/recent"):
            status, headers, _body = await _http_get(self.server, path)
            self.assertEqual(status, 200, f"Expected 200 for {path}")
            self.assertEqual(headers.get("x-content-type-options"), "nosniff")
            self.assertEqual(headers.get("x-frame-options"), "DENY")
            self.assertEqual(headers.get("referrer-policy"), "no-referrer")

        # Invalid call_id must return 400
        bad_status, _, _ = await _http_get(self.server, "/api/calls/invalid$id!bad")
        self.assertEqual(bad_status, 400)

        # SSRF URL guard
        self.assertEqual(_validate_http_url("https://internal.corp/v1"), "https://internal.corp/v1")
        with self.assertRaises(ValueError):
            _validate_http_url("file:///etc/passwd")

    async def test_2_ws_live_call_resume_pii_context_and_benchmark_export(self) -> None:
        reader, writer, task1 = await _ws_connect(self.server, "/ws/call")
        started = await _read_server_ws_frame(reader)
        self.assertEqual(started["type"], "call.started")
        call_id = started["call_id"]

        # Send agent violation + customer PII + policy question
        msgs = [
            {"type": "asr", "utterance_id": "e2e-1", "channel": "left_agent", "is_final": True, "text": "你听不懂人话吗"},
            {"type": "asr", "utterance_id": "e2e-2", "channel": "right_customer", "is_final": True, "text": "是的，我手机13812345678，能申请宽限期吗？"},
        ]
        for m in msgs:
            writer.write(_build_masked_ws_frame(json.dumps(m, ensure_ascii=False).encode("utf-8")))
        await writer.drain()

        received_types: list[str] = []
        for _ in range(15):
            ev = await _read_server_ws_frame(reader)
            received_types.append(ev["type"])
            if ev["type"] == "card.done":
                break

        self.assertIn("score.deduct", received_types)
        self.assertIn("card.done", received_types)

        # Verify multi-turn context stores REDACTED text only (zero raw PII)
        sess = self.server._sessions[call_id]
        ctx_dump = json.dumps(list(sess._context_window), ensure_ascii=False)
        self.assertNotIn("13812345678", ctx_dump)
        self.assertIn("<PHONE_1>", ctx_dump)

        # Simulate sudden network drop and reconnect with ?call_id=
        writer.close()
        await task1

        r2, w2, task2 = await _ws_connect(self.server, f"/ws/call?call_id={call_id}")
        resumed = await _read_server_ws_frame(r2)
        self.assertEqual(resumed["type"], "call.resumed")
        self.assertEqual(resumed["call_id"], call_id)
        self.assertEqual(resumed["score"], 75)
        self.assertEqual(len(resumed["history_cards"]), 1)

        # End call gracefully and verify SQLite audit + export-benchmark API
        w2.write(_build_masked_ws_frame(json.dumps({"type": "customer.hangup"}).encode("utf-8")))
        await w2.drain()
        ended = await _read_server_ws_frame(r2)
        self.assertEqual(ended["type"], "call.ended")
        self.assertEqual(ended["call_end_reason"], "CUSTOMER_HANGUP_NORMAL")
        w2.close()
        await task2

        s_audit, _, b_audit = await _http_get(self.server, f"/api/calls/{call_id}")
        self.assertEqual(s_audit, 200)
        audit_obj = json.loads(b_audit.decode("utf-8"))
        self.assertEqual(audit_obj["call"]["final_score"], 75)

        s_exp, _, b_exp = await _http_get(self.server, f"/api/calls/{call_id}/export-benchmark")
        self.assertEqual(s_exp, 200)
        exp_obj = json.loads(b_exp.decode("utf-8"))
        self.assertEqual(exp_obj["case_id"], f"LOG-{call_id}")
        self.assertEqual(exp_obj["expected"]["final_score"], 75)

    async def test_3_oversized_ws_frame_rejected_and_zombie_ttl_evicted(self) -> None:
        reader, writer, task = await _ws_connect(self.server, "/ws/call")
        started = await _read_server_ws_frame(reader)
        call_id = started["call_id"]

        # Forge a 2 MB 64-bit WS frame length header (exceeds 1 MB DoS limit)
        bad_header = bytes([0x81, 0x80 | 127]) + struct.pack("!Q", 2 * 1024 * 1024) + b"\x00\x00\x00\x00"
        writer.write(bad_header)
        await writer.drain()
        eof = await asyncio.wait_for(reader.read(), timeout=2.0)
        self.assertEqual(eof, b"")
        writer.close()
        await task

        # Wait past 0.2s TTL -> zombie session must be evicted and active_calls back to 0
        await asyncio.sleep(0.32)
        self.assertNotIn(call_id, self.server._sessions)
        self.assertEqual(self.server.memory_guard.active_calls, 0)
        s_audit, _, b_audit = await _http_get(self.server, f"/api/calls/{call_id}")
        self.assertEqual(s_audit, 200)
        self.assertEqual(json.loads(b_audit.decode("utf-8"))["call"]["call_end_reason"], "SYSTEM_ERROR_OR_FORCE_CLOSE")


if __name__ == "__main__":
    unittest.main()
