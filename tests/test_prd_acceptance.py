"""8 Given/When/Then PRD Redline Acceptance Tests against the real CallSessionEngine + SQLite Audit DB."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from typing import Any

from src.backend.config import PROJECT_ROOT, Settings
from src.backend.engine.call_session import CallSessionEngine, MockAssets
from src.backend.runtime.memory_guard import MemoryGuard
from src.backend.storage.audio_store import LocalAudioStore
from src.backend.storage.audit_writer import AsyncAuditWriter
from src.backend.storage.models import fetch_call_audit


class PrdAcceptanceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        self.db_path = tmp_path / "test_audit.db"
        self.audio_dir = tmp_path / "recordings"
        self.settings = Settings(
            data_dir=PROJECT_ROOT / "data" / "mock",
            db_path=self.db_path,
            audio_dir=self.audio_dir,
            llm_base_url="",
            llm_api_key="",
        )
        self.assets = MockAssets(self.settings.data_dir)
        self.audit = AsyncAuditWriter(self.db_path)
        self.audit.start()
        self.audio_store = LocalAudioStore(self.audio_dir)
        self.guard = MemoryGuard(max_calls_per_worker=200)
        self.events: list[dict[str, Any]] = []

        async def emit(ev: dict[str, Any]) -> None:
            self.events.append(ev)

        self.engine = CallSessionEngine(
            settings=self.settings,
            assets=self.assets,
            audit_writer=self.audit,
            audio_store=self.audio_store,
            memory_guard=self.guard,
            emit=emit,
        )

    async def asyncTearDown(self) -> None:
        await self.engine.cancel_all_tasks()
        await self.audit.stop()
        self._tmp.cleanup()

    async def test_1_channel_isolation_customer_swear_zero_deduction(self) -> None:
        await self.engine.start_call("TEST-CALL-1")
        await self.engine.handle_asr(
            {
                "utterance_id": "u-1",
                "channel": "right_customer",
                "is_final": True,
                "text": "你们这帮骗子听不懂人话吗，滚蛋！",
                "tone": "angry_shout",
            }
        )
        self.assertEqual(self.engine.score, 100)
        self.assertEqual(sum(1 for e in self.events if e["type"] == "score.deduct"), 0)

    async def test_2_three_dim_additive_and_single_dim_debounce(self) -> None:
        await self.engine.start_call("TEST-CALL-2")
        for is_final, txt in [
            (False, "你听不懂人话吗"),
            (False, "你听不懂人话吗，不还钱我就打给你单位"),
            (True, "你听不懂人话吗，不还钱我就打给你单位领导！"),
        ]:
            await self.engine.handle_asr(
                {
                    "utterance_id": "u-2",
                    "channel": "left_agent",
                    "is_final": is_final,
                    "text": txt,
                    "tone": "angry_shout",
                }
            )
        deducts = [e for e in self.events if e["type"] == "score.deduct"]
        self.assertEqual(len(deducts), 3)
        self.assertEqual({d["dimension"] for d in deducts}, {"keyword", "llm", "tone"})
        self.assertGreater(self.engine.score, 0)
        self.assertLess(self.engine.score, 100)

    async def test_3_score_zero_mute_transfer_and_db_audit(self) -> None:
        await self.engine.start_call("TEST-CALL-3")
        await self.engine.handle_asr(
            {
                "utterance_id": "u-3a",
                "channel": "left_agent",
                "is_final": True,
                "text": "你听不懂人话吗，不还钱我就打给你单位领导！",
                "tone": "angry_shout",
                "t_ms": 1000,
            }
        )
        await self.engine.handle_asr(
            {
                "utterance_id": "u-3b",
                "channel": "left_agent",
                "is_final": True,
                "text": "少废话蠢货，信不信我爆你通讯录！",
                "tone": "angry_shout",
                "t_ms": 16000,
            }
        )
        self.assertEqual(self.engine.score, 0)
        self.assertTrue(self.engine.agent_muted)
        self.assertTrue(self.engine.transfer_in_progress)
        await self.engine.handle_agent_hangup()
        self.assertTrue(any(e["type"] == "hangup.rejected" for e in self.events))
        # Complete transfer and verify 5-table SQLite persistence
        await self.engine._end_call("TRANSFER_COMPLETED")
        audit = fetch_call_audit(self.db_path, "TEST-CALL-3")
        self.assertIsNotNone(audit)
        assert audit is not None
        self.assertEqual(audit["call"]["call_end_reason"], "TRANSFER_COMPLETED")
        self.assertEqual(audit["call"]["final_score"], 0)
        self.assertGreaterEqual(len(audit["compliance_deductions"]), 4)
        self.assertGreaterEqual(len(audit["asr_utterances"]), 2)
        self.assertGreaterEqual(len(audit["ai_inference_logs"]), 2)

    async def test_4_silence_10s_unlock_hangup(self) -> None:
        await self.engine.start_call("TEST-CALL-4")
        await self.engine.handle_silence_update(9.0)
        await self.engine.handle_agent_hangup()
        self.assertTrue(self.engine.call_active)
        await self.engine.handle_silence_update(10.1)
        await self.engine.handle_agent_hangup()
        self.assertFalse(self.engine.call_active)
        self.assertEqual(self.engine.call_end_reason, "CUSTOMER_SILENCE_10S_AGENT_HANGUP")

    async def test_5_family_proxy_blocks_products(self) -> None:
        await self.engine.start_call("TEST-CALL-5")
        await self.engine.handle_asr(
            {
                "utterance_id": "u-5",
                "channel": "right_customer",
                "is_final": True,
                "text": "不是本人，我是他爱人。请问分期利率和套餐怎么算？",
            }
        )
        self.assertEqual(self.engine.identity_status, "FAMILY_PROXY")
        self.assertFalse(self.engine.crm_unmasked)
        done_cards = [e for e in self.events if e["type"] == "card.done"]
        self.assertEqual(sum(1 for c in done_cards if c["card_type"] == "product"), 0)
        self.assertTrue(any(c["card_type"] == "proxy_script" for c in done_cards))

    async def test_6_rag_anti_hallucination_fallback(self) -> None:
        await self.engine.start_call("TEST-CALL-6")
        await self.engine.handle_asr(
            {
                "utterance_id": "u-6a",
                "channel": "right_customer",
                "is_final": True,
                "text": "是的。我听说可以申请免息延期三年后再还，有这个政策吗？",
            }
        )
        done_cards = [e for e in self.events if e["type"] == "card.done"]
        self.assertTrue(any(c["verdict"] == "fallback" for c in done_cards))

    async def test_7_ai_disconnect_keeps_cards_and_drops_offline(self) -> None:
        await self.engine.start_call("TEST-CALL-7")
        await self.engine.handle_asr(
            {
                "utterance_id": "u-7a",
                "channel": "right_customer",
                "is_final": True,
                "text": "是的，能申请宽限期吗？",
            }
        )
        cards_before = sum(1 for e in self.events if e["type"] == "card.done")
        self.assertEqual(cards_before, 1)
        await self.engine.handle_client_message({"type": "fault.ai_disconnect", "fail_attempts": 5})
        self.assertEqual(self.engine.ai_status, "offline_degraded")
        await self.engine.handle_asr(
            {
                "utterance_id": "u-7b",
                "channel": "right_customer",
                "is_final": True,
                "text": "掉线期间问分期利率",
            }
        )
        cards_after = sum(1 for e in self.events if e["type"] == "card.done")
        self.assertEqual(cards_after, 1)
        self.assertGreater(self.guard.dropped_frames, 0)

    async def test_8_cross_call_complete_reset(self) -> None:
        await self.engine.start_call("TEST-CALL-8-OLD")
        await self.engine.handle_asr(
            {
                "utterance_id": "u-8-old",
                "channel": "left_agent",
                "is_final": True,
                "text": "你听不懂人话吗",
            }
        )
        self.assertLess(self.engine.score, 100)
        await self.engine.start_call("TEST-CALL-8-NEW")
        self.assertEqual(self.engine.score, 100)
        self.assertEqual(self.engine.identity_status, "UNVERIFIED")
        self.assertFalse(self.engine.crm_unmasked)
        self.assertEqual(self.engine._card_seq, 0)


if __name__ == "__main__":
    unittest.main()
