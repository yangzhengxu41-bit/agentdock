"""Offline unit tests for PGO click visual verification and stale window_not_found auto-rebind."""

from __future__ import annotations

import base64
import unittest
from typing import Any

from pgo.lock_manager import GlobalLeaseManager
from pgo.models import ActRequest, ObserveRequest
from pgo.router import TieredInputRouter
from pgo.slot_pool import VirtualDisplaySlotPool
from pgo.window_fence import WindowFence


class FakeRouterCua:
    def __init__(self) -> None:
        self.live_pid = 98309
        self.live_wid = 60505
        self.snap_seq = 0
        self.screen_state = b"CALC_0"
        self.change_on_click = True
        self.click_calls: list[dict[str, Any]] = []
        self.displays = [{"display_id": 200, "x": 1920.0, "y": 0.0, "width": 1920.0, "height": 1080.0}]

    async def call_tool(self, name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        if name in ("start_session", "end_session", "set_agent_cursor_enabled", "set_window_frame"):
            return {"ok": True, "text": "ok", "structured": {}}
        if name == "agent_display":
            act = args.get("action")
            if act == "create":
                return {"ok": True, "text": "ok", "structured": self.displays[0]}
            if act == "list":
                return {"ok": True, "text": "ok", "structured": {"displays": list(self.displays)}}
            return {"ok": True, "text": "ok", "structured": {}}
        if name == "list_windows":
            return {
                "ok": True,
                "text": "ok",
                "structured": {
                    "windows": [
                        {
                            "window_id": self.live_wid,
                            "pid": self.live_pid,
                            "layer": 0,
                            "is_on_screen": True,
                            "title": "Calculator",
                            "bounds": {"x": 1950, "y": 30, "width": 230, "height": 408},
                        }
                    ]
                },
            }
        if name == "get_window_state":
            wid = int(args.get("window_id", 0))
            if wid != self.live_wid:
                return {
                    "ok": False,
                    "text": f"window_not_found: WindowServer has no record of window {wid}",
                    "structured": {"code": "window_not_found", "window_id": wid},
                }
            if args.get("display_only"):
                return {
                    "ok": True,
                    "text": "ok",
                    "structured": {
                        "screenshot_base64": base64.b64encode(self.screen_state).decode("ascii"),
                    },
                }
            self.snap_seq += 1
            sid = f"s{self.snap_seq:08x}"
            return {
                "ok": True,
                "text": "ok",
                "structured": {
                    "snapshot_id": sid,
                    "elements": [
                        {
                            "element_token": f"{sid}:1",
                            "role": "AXButton",
                            "label": "1",
                            "screenshot_frame": {"x": 20, "y": 300, "w": 30, "h": 30},
                        },
                        {
                            "element_token": f"{sid}:5",
                            "role": "AXButton",
                            "label": "All Clear",
                            "screenshot_frame": {"x": 70, "y": 140, "w": 30, "h": 30},
                        },
                    ],
                },
            }
        if name == "click":
            self.click_calls.append(dict(args))
            target = args.get("target") or {}
            wid = int(target.get("window_id", 0))
            if wid != self.live_wid:
                return {
                    "ok": False,
                    "text": f"Background input refused (window_not_found): WindowServer has no record of window {wid}",
                    "structured": {"code": "window_not_found", "effect": "refused", "window_id": wid},
                }
            if self.change_on_click:
                self.screen_state = f"CALC_AFTER_{len(self.click_calls)}".encode("ascii")
            return {
                "ok": True,
                "text": "Sent, effect not verified: PX hit-test pressed the background element via AX.",
                "structured": {"effect": "unverifiable", "route": "accessibility"},
            }
        return {"ok": True, "text": "ok", "structured": {}}


class TestRouterResilience(unittest.IsolatedAsyncioTestCase):
    async def _make_stack(self) -> tuple[FakeRouterCua, VirtualDisplaySlotPool, WindowFence, TieredInputRouter, str]:
        fake = FakeRouterCua()
        pool = VirtualDisplaySlotPool(
            fake,  # type: ignore[arg-type]
            slot_count=1,
            on_demand=True,
            align_right_of_main=False,
            display_op_spacing_s=0.0,
        )
        await pool.initialize()
        slot = await pool.allocate("t-resilience")
        fence = WindowFence(fake, pool)  # type: ignore[arg-type]
        lease = GlobalLeaseManager(fake)  # type: ignore[arg-type]
        router = TieredInputRouter(fake, pool, fence, lease)  # type: ignore[arg-type]
        await fence.bind_app(slot.slot_id, pid=fake.live_pid)
        return fake, pool, fence, router, slot.slot_id

    async def test_background_pixel_click_visual_verification(self) -> None:
        fake, pool, _fence, router, sid = await self._make_stack()
        try:
            # 1. Screen changes -> upgraded from upstream `unverifiable` to `verified_visual`
            r1 = await router.dispatch_action(
                ActRequest(slot_id=sid, pid=fake.live_pid, window_id=60505, intent="click", x=34, y=319, verify_settle_ms=20)
            )
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["driver_effect"], "unverifiable")
            self.assertEqual(r1["effect"], "verified_visual")
            self.assertTrue(r1["verified"])
            self.assertTrue(r1["verification"]["changed"])

            # 2. Screen does not change -> honestly reports `no_visual_change`
            fake.change_on_click = False
            r2 = await router.dispatch_action(
                ActRequest(slot_id=sid, pid=fake.live_pid, window_id=60505, intent="click", x=34, y=319, verify_settle_ms=20)
            )
            self.assertTrue(r2["ok"])
            self.assertEqual(r2["driver_effect"], "unverifiable")
            self.assertEqual(r2["effect"], "no_visual_change")
            self.assertFalse(r2["verified"])

            # 3. Caller opts out via verify_effect=False -> skips capture & keeps raw effect
            r3 = await router.dispatch_action(
                ActRequest(slot_id=sid, pid=fake.live_pid, window_id=60505, intent="click", x=34, y=319, verify_effect=False)
            )
            self.assertTrue(r3["ok"])
            self.assertEqual(r3["effect"], "unverifiable")
            self.assertIsNone(r3["verification"])
        finally:
            await pool.shutdown()

    async def test_stale_window_id_auto_rebind_for_token_click_and_observe(self) -> None:
        fake, pool, fence, router, sid = await self._make_stack()
        try:
            obs1 = await router.observe(ObserveRequest(slot_id=sid, pid=fake.live_pid, window_id=60505))
            self.assertTrue(obs1["ok"])
            ac_tok = obs1["elements"][1]["element_token"]
            self.assertEqual(ac_tok, "s00000001:5")

            # Simulate macOS recreating the window with a brand-new CGWindowID mid-session
            fake.live_wid = 60588

            # Click using OLD window_id (60505) and OLD element_token (s00000001:5)
            # -> PGO auto-rebinds 60505->60588, re-observes, remaps All Clear to s00000002:5, and succeeds!
            act_res = await router.dispatch_action(
                ActRequest(
                    slot_id=sid,
                    pid=fake.live_pid,
                    window_id=60505,
                    intent="click",
                    element_token=ac_tok,
                    verify_settle_ms=20,
                )
            )
            self.assertTrue(act_res["ok"])
            self.assertEqual(act_res["window_id"], 60588)
            self.assertEqual(act_res["rebound_from_window_id"], 60505)
            self.assertEqual(act_res["effect"], "verified_visual")
            self.assertEqual(fake.click_calls[-1]["element_token"], "s00000002:5")
            self.assertEqual(fence.stats()["window_rebinds_count"], 1)

            # Subsequent observe STILL passing stale 60505 hits redirect table and succeeds immediately!
            obs2 = await router.observe(ObserveRequest(slot_id=sid, pid=fake.live_pid, window_id=60505))
            self.assertTrue(obs2["ok"])
            self.assertEqual(obs2["window_id"], 60588)
            self.assertEqual(obs2["rebound_from_window_id"], 60505)

            # Even if window_id goes stale AGAIN right before observe() -> observe() auto-rebinds too!
            fake.live_wid = 60699
            obs3 = await router.observe(ObserveRequest(slot_id=sid, pid=fake.live_pid, window_id=60588))
            self.assertTrue(obs3["ok"])
            self.assertEqual(obs3["window_id"], 60699)
            self.assertEqual(obs3["rebound_from_window_id"], 60588)
            self.assertEqual(fence.stats()["window_rebinds_count"], 2)
        finally:
            await pool.shutdown()


if __name__ == "__main__":
    unittest.main()
