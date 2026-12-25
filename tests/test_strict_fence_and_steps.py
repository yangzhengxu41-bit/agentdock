"""Offline unit tests for strict boundary fencing, pre-flight foreground guard, and foreground_steps."""

from __future__ import annotations

import unittest
from typing import Any

from pgo.lock_manager import GlobalLeaseManager
from pgo.models import CriticalTxRequest, DisplayBounds
from pgo.router import TieredInputRouter
from pgo.slot_pool import VirtualDisplaySlotPool
from pgo.window_fence import WindowFence


class FakeStrictFenceCua:
    def __init__(self, *, refuse_moves: bool = False) -> None:
        self.displays = [{"display_id": 318, "x": 1920.0, "y": 0.0, "width": 1920.0, "height": 1080.0}]
        self.windows: list[dict[str, Any]] = [
            {
                "window_id": 50159,
                "pid": 53892,
                "layer": 0,
                "is_on_screen": True,
                "app_name": "CloudDrive",
                "title": "CloudDrive",
                "bounds": {"x": 1950.0, "y": 30.0, "width": 1860.0, "height": 1020.0},
            },
            {
                "window_id": 63535,
                "pid": 53892,
                "layer": 0,
                "is_on_screen": True,
                "app_name": "CloudDrive",
                "title": "Open",
                "bounds": {"x": 2000.0, "y": 80.0, "width": 880.0, "height": 448.0},
            },
        ]
        self.refuse_moves = refuse_moves
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        self.calls.append((name, dict(args)))
        if name in ("start_session", "end_session", "set_agent_cursor_enabled", "bring_to_front"):
            return {"ok": True, "text": "ok", "structured": {}}
        if name == "agent_display":
            if args.get("action") == "create":
                return {"ok": True, "text": "ok", "structured": self.displays[0]}
            if args.get("action") == "list":
                return {"ok": True, "text": "ok", "structured": {"displays": list(self.displays)}}
            return {"ok": True, "text": "ok", "structured": {}}
        if name == "list_windows":
            pid = args.get("pid")
            wins = [w for w in self.windows if pid is None or w["pid"] == pid]
            return {"ok": True, "text": "ok", "structured": {"windows": wins}}
        if name == "set_window_frame":
            if self.refuse_moves:
                return {"ok": False, "text": "move refused", "structured": {}}
            wid = int(args["window_id"])
            for w in self.windows:
                if w["window_id"] == wid:
                    w["bounds"] = {
                        "x": float(args["x"]),
                        "y": float(args["y"]),
                        "width": float(args["width"]),
                        "height": float(args["height"]),
                    }
            return {"ok": True, "text": "ok", "structured": {}}
        return {"ok": True, "text": "ok", "structured": {}}


class TestStrictFenceAndSteps(unittest.IsolatedAsyncioTestCase):
    def test_contains_rect_rejects_partial_spill_onto_primary_or_bottom(self) -> None:
        slot_b = DisplayBounds(x=1920.0, y=0.0, width=1920.0, height=1080.0)
        # Properly contained
        self.assertTrue(slot_b.contains_rect(2000.0, 80.0, 880.0, 448.0))
        self.assertTrue(slot_b.contains_rect(1950.0, 30.0, 1860.0, 1020.0))
        # Exact incident #1: Open panel 63535 at (1731, 69) — left 189px on primary screen even though center=2171>=1920
        self.assertFalse(slot_b.contains_rect(1731.0, 69.0, 880.0, 448.0))
        # Even 1px left spill onto primary display MUST fail
        self.assertFalse(slot_b.contains_rect(1919.0, 80.0, 880.0, 448.0))
        # Exact incident #2: Main window 50159 at (1950, 323) — bottom 263px off-screen even though center=833<=1080
        self.assertFalse(slot_b.contains_rect(1950.0, 323.0, 1860.0, 1020.0))

    async def test_patrol_immediately_recalls_straddling_panel_and_drifted_main(self) -> None:
        fake = FakeStrictFenceCua()
        pool = VirtualDisplaySlotPool(
            fake,  # type: ignore[arg-type]
            slot_count=1,
            on_demand=True,
            align_right_of_main=False,
            display_op_spacing_s=0.0,
        )
        await pool.initialize()
        slot = await pool.allocate("t-straddle")
        fence = WindowFence(fake, pool)  # type: ignore[arg-type]
        try:
            await fence.bind_app(slot.slot_id, pid=53892)
            # Simulate exact incident positions
            fake.windows[0]["bounds"]["y"] = 323.0
            fake.windows[1]["bounds"]["x"] = 1731.0
            fake.windows[1]["bounds"]["y"] = 69.0

            res = await fence.patrol_once()
            self.assertEqual(len(res["recalls"]), 1)
            self.assertEqual(len(res["modals_fenced"]), 1)
            self.assertEqual(fake.windows[0]["bounds"]["y"], 30.0)
            self.assertEqual(fake.windows[1]["bounds"]["x"], 2000.0)
            self.assertEqual(fake.windows[1]["bounds"]["y"], 80.0)
        finally:
            await pool.shutdown()

    async def test_preflight_guard_pulls_panel_back_before_foreground_click(self) -> None:
        fake = FakeStrictFenceCua()
        pool = VirtualDisplaySlotPool(
            fake,  # type: ignore[arg-type]
            slot_count=1,
            on_demand=True,
            align_right_of_main=False,
            display_op_spacing_s=0.0,
        )
        await pool.initialize()
        slot = await pool.allocate("t-preflight-ok")
        fence = WindowFence(fake, pool)  # type: ignore[arg-type]
        lm = GlobalLeaseManager(fake, default_human_idle_threshold_ms=0.0, default_max_human_defer_ms=0.0)  # type: ignore[arg-type]
        router = TieredInputRouter(fake, pool, fence, lm)  # type: ignore[arg-type]
        try:
            await fence.bind_app(slot.slot_id, pid=53892)
            # Push panel 63535 across primary display boundary right before foreground_click
            fake.windows[1]["bounds"] = {"x": 1731.0, "y": 69.0, "width": 880.0, "height": 448.0}
            fake.calls.clear()

            out = await router.run_critical_tx(
                CriticalTxRequest(
                    slot_id=slot.slot_id,
                    tx_type="foreground_click",
                    pid=53892,
                    window_id=63535,
                    params={"x": 800, "y": 410},
                    human_idle_threshold_ms=0.0,
                    max_human_defer_ms=0.0,
                )
            )
            self.assertTrue(out["ok"])
            call_names = [n for n, _ in fake.calls]
            self.assertIn("set_window_frame", call_names)
            self.assertIn("click", call_names)
            # MUST have recalled window into slot BEFORE clicking!
            self.assertLess(call_names.index("set_window_frame"), call_names.index("click"))
            self.assertEqual(fake.windows[1]["bounds"]["x"], 2000.0)
        finally:
            await pool.shutdown()

    async def test_preflight_guard_refuses_foreground_click_if_panel_cannot_be_fenced(self) -> None:
        fake = FakeStrictFenceCua()
        pool = VirtualDisplaySlotPool(
            fake,  # type: ignore[arg-type]
            slot_count=1,
            on_demand=True,
            align_right_of_main=False,
            display_op_spacing_s=0.0,
        )
        await pool.initialize()
        slot = await pool.allocate("t-preflight-refuse")
        fence = WindowFence(fake, pool)  # type: ignore[arg-type]
        lm = GlobalLeaseManager(fake, default_human_idle_threshold_ms=0.0, default_max_human_defer_ms=0.0)  # type: ignore[arg-type]
        router = TieredInputRouter(fake, pool, fence, lm)  # type: ignore[arg-type]
        try:
            await fence.bind_app(slot.slot_id, pid=53892)
            fake.windows[1]["bounds"] = {"x": 1731.0, "y": 69.0, "width": 880.0, "height": 448.0}
            fake.refuse_moves = True
            fake.calls.clear()

            out = await router.run_critical_tx(
                CriticalTxRequest(
                    slot_id=slot.slot_id,
                    tx_type="foreground_click",
                    pid=53892,
                    window_id=63535,
                    params={"x": 800, "y": 410},
                    human_idle_threshold_ms=0.0,
                    max_human_defer_ms=0.0,
                )
            )
            self.assertFalse(out["ok"])
            self.assertEqual(out["result"]["reason"], "window_outside_slot_refused")
            # ZERO foreground clicks sent onto primary screen!
            self.assertFalse(any(n == "click" for n, _ in fake.calls))
        finally:
            await pool.shutdown()

    async def test_foreground_steps_batches_keys_under_single_bring_to_front(self) -> None:
        fake = FakeStrictFenceCua()
        pool = VirtualDisplaySlotPool(
            fake,  # type: ignore[arg-type]
            slot_count=1,
            on_demand=True,
            align_right_of_main=False,
            display_op_spacing_s=0.0,
        )
        await pool.initialize()
        slot = await pool.allocate("t-fg-steps")
        fence = WindowFence(fake, pool)  # type: ignore[arg-type]
        lm = GlobalLeaseManager(fake, default_human_idle_threshold_ms=0.0, default_max_human_defer_ms=0.0)  # type: ignore[arg-type]
        router = TieredInputRouter(fake, pool, fence, lm)  # type: ignore[arg-type]
        try:
            await fence.bind_app(slot.slot_id, pid=53892)
            fake.calls.clear()

            out = await router.run_critical_tx(
                CriticalTxRequest(
                    slot_id=slot.slot_id,
                    tx_type="foreground_steps",
                    pid=53892,
                    window_id=63535,
                    params={
                        "steps": [
                            {"op": "press_key", "key": "down", "repeat": 4, "delay_ms": 0},
                            {"op": "hotkey", "keys": ["shift", "down"], "repeat": 3, "delay_ms": 0},
                            {"op": "click", "x": 800, "y": 410},
                        ]
                    },
                    human_idle_threshold_ms=0.0,
                    max_human_defer_ms=0.0,
                )
            )
            self.assertTrue(out["ok"])
            self.assertEqual(out["result"]["completed_steps"], 3)
            # Only ONE bring_to_front for the target app across all 8 input events
            btf_target = [a for n, a in fake.calls if n == "bring_to_front" and a.get("pid") == 53892]
            self.assertEqual(len(btf_target), 1)
            self.assertEqual(sum(1 for n, _ in fake.calls if n == "press_key"), 4)
            self.assertEqual(sum(1 for n, _ in fake.calls if n == "hotkey"), 3)
            self.assertEqual(sum(1 for n, _ in fake.calls if n == "click"), 1)
        finally:
            await pool.shutdown()


if __name__ == "__main__":
    unittest.main()
