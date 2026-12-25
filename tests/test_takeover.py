"""Offline unit tests for Tier 3 TakeoverManager & TelemetryCollector."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pgo.models import SlotState
from pgo.slot_pool import VirtualDisplaySlotPool
from pgo.takeover import TakeoverManager
from pgo.telemetry import TelemetryCollector
from tests.test_slot_pool import FakeCuaClient


class TestTakeoverAndTelemetry(unittest.IsolatedAsyncioTestCase):
    async def test_circuit_breaker_escalate_and_resume(self) -> None:
        fake = FakeCuaClient()
        pool = VirtualDisplaySlotPool(fake, slot_count=2, on_demand=True, display_op_spacing_s=0.0)  # type: ignore[arg-type]
        await pool.initialize()
        s1 = await pool.allocate("t-cb")

        hook_events: list[str] = []
        with tempfile.TemporaryDirectory() as td:
            tm = TakeoverManager(
                fake,  # type: ignore[arg-type]
                pool,
                artifacts_dir=Path(td),
                circuit_breaker_threshold=2,
                webhook_url="",
            )
            tm.register_hook(lambda tk: _append_async(hook_events, tk.ticket_id))

            # 1st failure does not trip breaker
            t1 = await tm.record_failure(s1.slot_id, reason="menu_missing")
            self.assertIsNone(t1)
            self.assertEqual(pool.get_slot(s1.slot_id).state, SlotState.BOUND)

            # 2nd consecutive failure trips breaker -> WAITING_HUMAN
            t2 = await tm.record_failure(s1.slot_id, reason="menu_missing")
            self.assertIsNotNone(t2)
            assert t2 is not None
            self.assertEqual(t2.status, "PENDING")
            self.assertEqual(pool.get_slot(s1.slot_id).state, SlotState.WAITING_HUMAN)
            self.assertEqual(hook_events, [t2.ticket_id])

            # Waiter unblocks immediately upon resume
            wait_task = asyncio.create_task(tm.wait_for_resolution(t2.ticket_id, timeout_s=2.0))
            await asyncio.sleep(0.05)
            await tm.resolve(t2.ticket_id, action="resume", note="human fixed it")
            resolved = await wait_task
            self.assertEqual(resolved.status, "RESUMED")
            self.assertEqual(pool.get_slot(s1.slot_id).state, SlotState.BOUND)

        await pool.shutdown()

    def test_telemetry_collector_percentiles(self) -> None:
        tc = TelemetryCollector()
        for ms in (100.0, 200.0, 300.0, 400.0, 500.0):
            tc.record(slot_id="slot-1", op="act:click", tier="T1", ok=True, latency_ms=ms)
        tc.record(slot_id="slot-2", op="tx:clipboard_paste", tier="T2", ok=True, latency_ms=450.0, hold_ms=380.0, lock_kind="clipboard")
        snap = tc.snapshot()
        self.assertEqual(snap["total_actions"], 6)
        self.assertEqual(snap["success_rate_pct"], 100.0)
        self.assertEqual(snap["latency_ms"]["fast_path_p50"], 300.0)
        self.assertEqual(snap["latency_ms"]["clipboard_hold_avg"], 380.0)


async def _append_async(buf: list[str], item: str) -> None:
    buf.append(item)


if __name__ == "__main__":
    unittest.main()
