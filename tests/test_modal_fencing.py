"""Offline unit tests for PGO WindowFence modal dialog fencing (same-PID & cross-PID XPC)."""

from __future__ import annotations

import time
import unittest
from typing import Any

from pgo.slot_pool import VirtualDisplaySlotPool
from pgo.window_fence import WindowFence


class FakeModalFenceCua:
    def __init__(self) -> None:
        self.displays = [{"display_id": 308, "x": 1920.0, "y": 0.0, "width": 1920.0, "height": 1080.0}]
        self.windows: list[dict[str, Any]] = [
            {
                "window_id": 50159,
                "pid": 53892,
                "layer": 0,
                "is_on_screen": True,
                "app_name": "SampleApp",
                "title": "SampleApp",
                "bounds": {"x": 1950.0, "y": 30.0, "width": 1024.0, "height": 670.0},
            },
            {
                "window_id": 61381,
                "pid": 53892,
                "layer": 0,
                "is_on_screen": True,
                "app_name": "SampleApp",
                "title": "Open",
                "bounds": {"x": 520.0, "y": 161.0, "width": 880.0, "height": 448.0},
            },
        ]
        self.moves: list[dict[str, Any]] = []

    async def call_tool(self, name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        if name in ("start_session", "end_session", "set_agent_cursor_enabled"):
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
            self.moves.append(dict(args))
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


class TestModalFencing(unittest.IsolatedAsyncioTestCase):
    async def test_bind_app_prefers_main_window_and_fences_open_dialog(self) -> None:
        fake = FakeModalFenceCua()
        # Put the Open dialog first in list_windows to verify bind_app still picks the main window
        fake.windows.reverse()
        pool = VirtualDisplaySlotPool(
            fake,  # type: ignore[arg-type]
            slot_count=1,
            on_demand=True,
            align_right_of_main=False,
            display_op_spacing_s=0.0,
        )
        await pool.initialize()
        slot = await pool.allocate("t-modal-bind")
        fence = WindowFence(fake, pool)  # type: ignore[arg-type]
        try:
            res = await fence.bind_app(slot.slot_id, pid=53892)
            self.assertEqual(res["window_id"], 50159)
            # Open dialog 61381 must have been pulled from main screen (520,161) into slot (x>=1920)
            dlg = next(w for w in fake.windows if w["window_id"] == 61381)
            self.assertGreaterEqual(dlg["bounds"]["x"], 1920.0)
            self.assertEqual(dlg["bounds"]["width"], 880.0)
            self.assertEqual(dlg["bounds"]["height"], 448.0)
            # Primary bound_windows remains pinned to main window 50159 (not polluted by transient dialog)
            s_now = pool.get_slot(slot.slot_id)
            self.assertEqual(s_now.bound_windows[53892], [50159])
            self.assertGreaterEqual(fence.stats()["modal_fences_count"], 1)
        finally:
            await pool.shutdown()

    async def test_patrol_fences_same_pid_and_recent_xpc_but_ignores_human_xpc(self) -> None:
        fake = FakeModalFenceCua()
        # Start with only main window open
        fake.windows = [fake.windows[0]]
        pool = VirtualDisplaySlotPool(
            fake,  # type: ignore[arg-type]
            slot_count=1,
            on_demand=True,
            align_right_of_main=False,
            display_op_spacing_s=0.0,
        )
        await pool.initialize()
        slot = await pool.allocate("t-modal-patrol")
        fence = WindowFence(fake, pool)  # type: ignore[arg-type]
        try:
            await fence.bind_app(slot.slot_id, pid=53892)

            # 1. App pops a Chinese "打开" dialog on main screen -> patrol pulls it into slot
            fake.windows.append(
                {
                    "window_id": 70001,
                    "pid": 53892,
                    "layer": 8,
                    "is_on_screen": True,
                    "app_name": "SampleApp",
                    "title": "打开",
                    "bounds": {"x": 520.0, "y": 161.0, "width": 880.0, "height": 448.0},
                }
            )
            p1 = await fence.patrol_once()
            self.assertTrue(any(m["window_id"] == 70001 and m["recalled_ok"] for m in p1["modals_fenced"]))
            w_cn = next(w for w in fake.windows if w["window_id"] == 70001)
            self.assertGreaterEqual(w_cn["bounds"]["x"], 1920.0)

            # 2. Cross-PID XPC Powerbox dialog appears alongside host-PID Open dialog -> fences host dialog cleanly
            fence.note_slot_activity(slot.slot_id)
            fake.windows.append(
                {
                    "window_id": 70002,
                    "pid": 99001,
                    "layer": 0,
                    "is_on_screen": True,
                    "app_name": "Open and Save Panel Service",
                    "title": "Open",
                    "bounds": {"x": 400.0, "y": 180.0, "width": 840.0, "height": 440.0},
                }
            )
            fake.windows.append(
                {
                    "window_id": 70004,
                    "pid": 53892,
                    "layer": 0,
                    "is_on_screen": True,
                    "app_name": "SampleApp",
                    "title": "Save As",
                    "bounds": {"x": 420.0, "y": 180.0, "width": 840.0, "height": 440.0},
                }
            )
            p2 = await fence.patrol_once()
            self.assertTrue(any(m["window_id"] == 70004 and m["recalled_ok"] for m in p2["modals_fenced"]))
            w_save = next(w for w in fake.windows if w["window_id"] == 70004)
            self.assertGreaterEqual(w_save["bounds"]["x"], 1920.0)
            # Never wastes set_window_frame on XPC helper pid 99001
            self.assertFalse(any(m["pid"] == 99001 for m in fake.moves))

            # 3. Cross-PID XPC dialog appears on main screen when slot has been idle (>6s) -> NOT touched!
            fence._slot_last_action_ts[slot.slot_id] = time.time() - 20.0
            fake.windows.append(
                {
                    "window_id": 70003,
                    "pid": 99002,
                    "layer": 0,
                    "is_on_screen": True,
                    "app_name": "Open and Save Panel Service",
                    "title": "Open",
                    "bounds": {"x": 400.0, "y": 180.0, "width": 840.0, "height": 440.0},
                }
            )
            await fence.patrol_once()
            w_human = next(w for w in fake.windows if w["window_id"] == 70003)
            self.assertEqual(w_human["bounds"]["x"], 400.0)
        finally:
            await pool.shutdown()

    async def test_non_axwindow_enters_cooldown_and_stops_retry_spam(self) -> None:
        fake = FakeModalFenceCua()
        orig_call_tool = fake.call_tool
        set_frame_attempts = 0

        async def flaky_call_tool(name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            nonlocal set_frame_attempts
            if name == "set_window_frame" and int(args["window_id"]) == 57944:
                set_frame_attempts += 1
                return {
                    "ok": False,
                    "text": "set_window_frame: window_id 57944 belongs to pid 53892 in WindowServer but has no matching AXWindow",
                    "structured": {},
                }
            return await orig_call_tool(name, args, **_kw)

        fake.call_tool = flaky_call_tool  # type: ignore[method-assign]
        pool = VirtualDisplaySlotPool(
            fake,  # type: ignore[arg-type]
            slot_count=1,
            on_demand=True,
            align_right_of_main=False,
            display_op_spacing_s=0.0,
            heartbeat_interval_s=60.0,
        )
        await pool.initialize()
        fence = WindowFence(fake, pool, unmovable_wid_cooldown_s=60.0)  # type: ignore[arg-type]
        try:
            slot = await pool.allocate("t-cooldown")
            await fence.bind_app(slot.slot_id, pid=53892)
            # Auxiliary floating window with no matching AXWindow
            fake.windows.append(
                {
                    "window_id": 57944,
                    "pid": 53892,
                    "layer": 3,
                    "is_on_screen": True,
                    "app_name": "WeChat",
                    "title": "",
                    "bounds": {"x": 100.0, "y": 100.0, "width": 300.0, "height": 200.0},
                }
            )
            await fence.patrol_once()
            first_pass_attempts = set_frame_attempts
            self.assertGreater(first_pass_attempts, 0)

            # Subsequent patrols must skip wid 57944 immediately during 60s cooldown
            await fence.patrol_once()
            await fence.patrol_once()
            self.assertEqual(set_frame_attempts, first_pass_attempts)
        finally:
            await pool.shutdown()


if __name__ == "__main__":
    unittest.main()
