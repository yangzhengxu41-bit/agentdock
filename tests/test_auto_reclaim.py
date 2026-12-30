"""Offline unit tests for PGO auto-reclaim (dead-PID, empty-display, idle TTL, keep_alive)."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from pgo.models import (
    AllocateSlotRequest,
    BindAppRequest,
    ReleaseSlotRequest,
    SlotKeepAliveRequest,
    SlotState,
)
from pgo.orchestrator import ParallelGUIOrchestrator
from pgo.policy import LeasePolicyEngine


class FakeReclaimCua:
    def __init__(self) -> None:
        self._next_display = 400
        self.displays: dict[int, dict[str, Any]] = {}
        self.windows: list[dict[str, Any]] = []
        self.removed_displays: list[int] = []
        self.hotkeys: list[tuple[int, list[str]]] = []
        self.clicks: list[dict[str, Any]] = []
        self.brought_to_front: list[int] = []
        self.window_elements: dict[int, list[dict[str, Any]]] = {}

    async def start(self) -> dict[str, Any]:
        return {"status": "ok"}

    async def close(self) -> None:
        pass

    @property
    def is_running(self) -> bool:
        return True

    async def call_tool(self, name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        if name == "hotkey":
            self.hotkeys.append((int(args["pid"]), list(args["keys"])))
            return {"ok": True, "text": "ok", "structured": {}}
        if name == "bring_to_front":
            self.brought_to_front.append(int(args["pid"]))
            return {"ok": True, "text": "ok", "structured": {}}
        if name == "get_window_state":
            wid = int(args["window_id"])
            return {
                "ok": True,
                "text": "ok",
                "structured": {"elements": list(self.window_elements.get(wid, []))},
            }
        if name == "click":
            self.clicks.append(dict(args))
            return {"ok": True, "text": "ok", "structured": {}}
        if name in ("start_session", "end_session", "set_agent_cursor_enabled"):
            return {"ok": True, "text": "ok", "structured": {}}
        if name == "agent_display":
            act = args.get("action")
            if act == "create":
                did = self._next_display
                self._next_display += 1
                idx = len(self.displays) + 1
                d = {
                    "display_id": did,
                    "x": float(idx * 1920),
                    "y": 0.0,
                    "width": 1920.0,
                    "height": 1080.0,
                }
                self.displays[did] = d
                return {"ok": True, "text": "ok", "structured": d}
            if act == "remove":
                did = int(args["display_id"])
                self.displays.pop(did, None)
                self.removed_displays.append(did)
                return {"ok": True, "text": "ok", "structured": {}}
            if act == "list":
                return {"ok": True, "text": "ok", "structured": {"displays": list(self.displays.values())}}
        if name == "list_windows":
            pid = args.get("pid")
            wins = [w for w in self.windows if pid is None or w["pid"] == pid]
            return {"ok": True, "text": "ok", "structured": {"windows": wins}}
        if name == "set_window_frame":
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


class TestAutoReclaim(unittest.IsolatedAsyncioTestCase):
    def _make_orch(
        self,
        alive_pids: set[int],
        *,
        idle_s: float = 1800.0,
        unbound_s: float = 300.0,
        dead_grace_s: float = 120.0,
        empty_grace_s: float = 180.0,
        hide_app_fn: Any = None,
        is_app_hidden_fn: Any = None,
        unhide_app_fn: Any = None,
    ) -> tuple[ParallelGUIOrchestrator, FakeReclaimCua]:
        fake = FakeReclaimCua()
        orch = ParallelGUIOrchestrator(
            slot_count=4,
            on_demand=True,
            display_op_spacing_s=0.0,
            reaper_interval_s=0.0,  # driven deterministically in tests
            default_idle_timeout_s=idle_s,
            unbound_timeout_s=unbound_s,
            dead_pid_grace_s=dead_grace_s,
            empty_display_grace_s=empty_grace_s,
            pid_alive_fn=lambda p: p in alive_pids,
            hide_app_fn=hide_app_fn,
            is_app_hidden_fn=is_app_hidden_fn,
            unhide_app_fn=unhide_app_fn,
            main_display_bounds_fn=lambda: (0.0, 0.0, 1920.0, 1080.0),
            release_stow_settle_s=0.0,
        )
        orch.cua = fake  # type: ignore[assignment]
        orch.slot_pool.cua = fake  # type: ignore[assignment]
        orch.slot_pool.align_right_of_main = False
        orch.window_fence.cua = fake  # type: ignore[assignment]
        orch.lease_manager.cua = fake  # type: ignore[assignment]
        orch.router.cua = fake  # type: ignore[assignment]
        orch.takeover.cua = fake  # type: ignore[assignment]
        # Isolate policy file per test and allow keep_alive in legacy reclaim scenarios
        tmp_dir = Path(tempfile.mkdtemp(prefix="pgo-test-policy-"))
        orch.policy = LeasePolicyEngine(
            policy_path=tmp_dir / "policy.json",
            allow_agent_keep_alive=True,
        )
        return orch, fake

    async def test_dead_pid_reclaimed_after_grace_while_keep_alive_resident_survives(self) -> None:
        alive = {53892, 64478}
        orch, fake = self._make_orch(alive)
        await orch.slot_pool.initialize()
        try:
            # Slot 1: normal task (Tianyi)
            s_tianyi = await orch.allocate_slot(AllocateSlotRequest(task_id="tianyi-b02"))
            fake.windows.append(
                {
                    "window_id": 50159,
                    "pid": 53892,
                    "layer": 0,
                    "is_on_screen": True,
                    "title": "Tianyi",
                    "bounds": {"x": 100.0, "y": 100.0, "width": 1024.0, "height": 670.0},
                }
            )
            await orch.bind_app(BindAppRequest(slot_id=s_tianyi.slot_id, pid=53892))

            # Slot 2: resident keep_alive watcher (WeChat)
            s_wechat = await orch.allocate_slot(
                AllocateSlotRequest(task_id="wechat-watch-resident", keep_alive=True)
            )
            fake.windows.append(
                {
                    "window_id": 54228,
                    "pid": 64478,
                    "layer": 0,
                    "is_on_screen": True,
                    "title": "WeChat",
                    "bounds": {"x": 200.0, "y": 200.0, "width": 1000.0, "height": 700.0},
                }
            )
            await orch.bind_app(BindAppRequest(slot_id=s_wechat.slot_id, pid=64478))

            # Kill Tianyi pid 53892
            alive.discard(53892)
            t0 = time.time()

            # First pass records empty_since_ts and prunes dead pid, does NOT reap yet during grace
            r1 = await orch.reap_stale_slots_once(now=t0 + 10.0)
            self.assertEqual(r1, [])
            self.assertEqual(orch.slot_pool.get_slot(s_tianyi.slot_id).bound_pids, [])

            # After dead_pid_grace_s (120s), Tianyi slot is auto-reclaimed; WeChat stays BOUND forever (even +48h!)
            r2 = await orch.reap_stale_slots_once(now=t0 + 172800.0)
            self.assertEqual(len(r2), 1)
            self.assertEqual(r2[0]["slot_id"], s_tianyi.slot_id)
            self.assertEqual(r2[0]["reason"], "all_bound_pids_dead")
            self.assertEqual(orch.slot_pool.get_slot(s_tianyi.slot_id).state, SlotState.IDLE)
            self.assertIsNone(orch.slot_pool.get_slot(s_tianyi.slot_id).display_id)
            self.assertEqual(orch.slot_pool.get_slot(s_wechat.slot_id).state, SlotState.BOUND)
            self.assertIsNotNone(orch.slot_pool.get_slot(s_wechat.slot_id).display_id)
        finally:
            await orch.slot_pool.shutdown()

    async def test_idle_timeout_heartbeat_and_waiting_human_protection(self) -> None:
        alive = {90813, 91000}
        orch, fake = self._make_orch(alive, idle_s=1800.0)
        await orch.slot_pool.initialize()
        try:
            s_idle = await orch.allocate_slot(AllocateSlotRequest(task_id="finished-backup"))
            fake.windows.append(
                {
                    "window_id": 105198,
                    "pid": 90813,
                    "layer": 0,
                    "is_on_screen": True,
                    "title": "Backup",
                    "bounds": {"x": 100.0, "y": 100.0, "width": 1024.0, "height": 670.0},
                }
            )
            await orch.bind_app(BindAppRequest(slot_id=s_idle.slot_id, pid=90813))

            s_human = await orch.allocate_slot(AllocateSlotRequest(task_id="needs-human"))
            fake.windows.append(
                {
                    "window_id": 105200,
                    "pid": 91000,
                    "layer": 0,
                    "is_on_screen": True,
                    "title": "Captcha",
                    "bounds": {"x": 100.0, "y": 100.0, "width": 800.0, "height": 600.0},
                }
            )
            await orch.bind_app(BindAppRequest(slot_id=s_human.slot_id, pid=91000))
            await orch.slot_pool.set_slot_state(s_human.slot_id, SlotState.WAITING_HUMAN)

            t0 = time.time()
            # Heartbeat refreshes activity -> not reaped at +1000s
            await orch.heartbeat_slot(s_idle.slot_id)
            r1 = await orch.reap_stale_slots_once(now=t0 + 1000.0)
            self.assertEqual(r1, [])

            # Past 1800s idle -> finished-backup auto-reclaimed, WAITING_HUMAN untouched!
            r2 = await orch.reap_stale_slots_once(now=t0 + 1900.0)
            self.assertEqual(len(r2), 1)
            self.assertEqual(r2[0]["slot_id"], s_idle.slot_id)
            self.assertEqual(r2[0]["reason"], "idle_timeout")
            self.assertEqual(orch.slot_pool.get_slot(s_idle.slot_id).state, SlotState.IDLE)
            self.assertEqual(orch.slot_pool.get_slot(s_human.slot_id).state, SlotState.WAITING_HUMAN)
        finally:
            await orch.slot_pool.shutdown()

    async def test_empty_display_reclaim_and_double_ownership_detach(self) -> None:
        alive = {90813}
        orch, fake = self._make_orch(alive, idle_s=3600.0, empty_grace_s=180.0)
        await orch.slot_pool.initialize()
        try:
            s2 = await orch.allocate_slot(AllocateSlotRequest(task_id="old-slot"))
            fake.windows.append(
                {
                    "window_id": 105198,
                    "pid": 90813,
                    "layer": 0,
                    "is_on_screen": True,
                    "title": "Tianyi",
                    "bounds": {"x": 100.0, "y": 100.0, "width": 1024.0, "height": 670.0},
                }
            )
            await orch.bind_app(BindAppRequest(slot_id=s2.slot_id, pid=90813))

            # New slot binds the SAME window 105198 -> must detach from s2 automatically
            s3 = await orch.allocate_slot(AllocateSlotRequest(task_id="new-slot"))
            await orch.bind_app(BindAppRequest(slot_id=s3.slot_id, pid=90813))

            self.assertEqual(orch.slot_pool.get_slot(s2.slot_id).bound_pids, [])
            self.assertEqual(orch.slot_pool.get_slot(s3.slot_id).bound_windows[90813], [105198])

            # Pin s3 as keep_alive dynamically via update_slot_keep_alive
            await orch.update_slot_keep_alive(s3.slot_id, SlotKeepAliveRequest(keep_alive=True))
            self.assertTrue(orch.slot_pool.get_slot(s3.slot_id).keep_alive)

            # s2 (now empty) gets reaped cleanly after dead_pid_grace_s
            t0 = time.time()
            await orch.reap_stale_slots_once(now=t0 + 10.0)
            r = await orch.reap_stale_slots_once(now=t0 + 200.0)
            self.assertEqual(len(r), 1)
            self.assertEqual(r[0]["slot_id"], s2.slot_id)
            self.assertEqual(orch.slot_pool.get_slot(s2.slot_id).state, SlotState.IDLE)
            self.assertEqual(orch.slot_pool.get_slot(s3.slot_id).state, SlotState.BOUND)
        finally:
            await orch.slot_pool.shutdown()

    async def test_close_apps_protects_everyday_and_external_window_apps(self) -> None:
        alive = {1001, 1002, 1003}
        orch, fake = self._make_orch(alive)
        await orch.slot_pool.initialize()
        try:
            # 1) Protected everyday app (Google Chrome) with only bound window -> Cmd+H, never Cmd+Q
            s1 = await orch.allocate_slot(AllocateSlotRequest(task_id="t-chrome"))
            fake.windows.append(
                {
                    "window_id": 5001,
                    "pid": 1001,
                    "app_name": "Google Chrome",
                    "layer": 0,
                    "is_on_screen": True,
                    "title": "Flow",
                    "bounds": {"x": 1950.0, "y": 30.0, "width": 1400.0, "height": 900.0},
                }
            )
            await orch.bind_app(BindAppRequest(slot_id=s1.slot_id, pid=1001))
            await orch.release_slot(ReleaseSlotRequest(slot_id=s1.slot_id, close_apps=True))

            # 2) Non-protected app that ALSO has an external window on Display 1 -> skip Cmd+Q and Cmd+H
            s2 = await orch.allocate_slot(AllocateSlotRequest(task_id="t-shared-user-win"))
            fake.windows.append(
                {
                    "window_id": 5002,
                    "pid": 1002,
                    "app_name": "CustomTool",
                    "layer": 0,
                    "is_on_screen": True,
                    "title": "Slot Win",
                    "bounds": {"x": 1950.0, "y": 30.0, "width": 1000.0, "height": 700.0},
                }
            )
            await orch.bind_app(BindAppRequest(slot_id=s2.slot_id, pid=1002))
            # User opens another window of the same app on Display 1
            fake.windows.append(
                {
                    "window_id": 5099,
                    "pid": 1002,
                    "app_name": "CustomTool",
                    "layer": 0,
                    "is_on_screen": True,
                    "title": "User Main Win",
                    "bounds": {"x": 100.0, "y": 100.0, "width": 1000.0, "height": 700.0},
                }
            )
            await orch.release_slot(ReleaseSlotRequest(slot_id=s2.slot_id, close_apps=True))

            # 3) Dedicated one-off utility app (TianyiCloud) with only bound window -> Cmd+Q allowed
            s3 = await orch.allocate_slot(AllocateSlotRequest(task_id="t-tianyi"))
            fake.windows.append(
                {
                    "window_id": 5003,
                    "pid": 1003,
                    "app_name": "TianyiCloud",
                    "layer": 0,
                    "is_on_screen": True,
                    "title": "Tianyi",
                    "bounds": {"x": 1950.0, "y": 30.0, "width": 1000.0, "height": 700.0},
                }
            )
            await orch.bind_app(BindAppRequest(slot_id=s3.slot_id, pid=1003))
            await orch.release_slot(ReleaseSlotRequest(slot_id=s3.slot_id, close_apps=True))

            self.assertEqual(
                fake.hotkeys,
                [
                    (1001, ["cmd", "h"]),
                    (1003, ["cmd", "q"]),
                ],
            )
        finally:
            await orch.slot_pool.shutdown()

    async def test_zero_trust_policy_downgrades_rogue_agent_keep_alive_and_reclaims(self) -> None:
        alive = {77001}
        orch, fake = self._make_orch(alive, idle_s=1800.0)
        # Switch to default Zero-Trust policy (only human owner or whitelist can keep_alive)
        orch.policy.update_config(
            allow_agent_keep_alive=False,
            pinned_task_ids=["wechat-watch-resident"],
        )
        await orch.slot_pool.initialize()
        try:
            # Rogue AI (e.g., Claude/GPT/Muse) tries to pin Feishu permanently
            s_feishu = await orch.allocate_slot(
                AllocateSlotRequest(task_id="feishu-temp-task", keep_alive=True),
                human_override=False,
            )
            self.assertFalse(s_feishu.keep_alive)

            fake.windows.append(
                {
                    "window_id": 77101,
                    "pid": 77001,
                    "app_name": "Feishu",
                    "layer": 0,
                    "is_on_screen": True,
                    "title": "Feishu",
                    "bounds": {"x": 1950.0, "y": 30.0, "width": 1200.0, "height": 800.0},
                }
            )
            await orch.bind_app(BindAppRequest(slot_id=s_feishu.slot_id, pid=77001))

            # Rogue AI also cannot escalate keep_alive via /keep_alive
            with self.assertRaises(PermissionError):
                await orch.update_slot_keep_alive(
                    s_feishu.slot_id,
                    SlotKeepAliveRequest(keep_alive=True),
                    human_override=False,
                )

            # Health exposes live countdown for this temporary slot
            h = orch.health()
            self.assertIn(s_feishu.slot_id, h["reclaim_countdowns_s"])

            # After 30m idle, gateway auto-reclaims it even though AI asked for keep_alive=True
            t0 = time.time()
            reaped = await orch.reap_stale_slots_once(now=t0 + 1900.0)
            self.assertEqual(len(reaped), 1)
            self.assertEqual(reaped[0]["slot_id"], s_feishu.slot_id)
            self.assertEqual(reaped[0]["reason"], "idle_timeout")

            # Rogue AI tries idle_timeout_s=0 or 99999999 to bypass auto-reclaim -> blocked/clamped!
            s_zero = await orch.allocate_slot(
                AllocateSlotRequest(task_id="sneaky-zero", keep_alive=False, idle_timeout_s=0.0),
                human_override=False,
            )
            self.assertEqual(s_zero.idle_timeout_s, 1800.0)
            s_huge = await orch.allocate_slot(
                AllocateSlotRequest(task_id="sneaky-huge", keep_alive=False, idle_timeout_s=99999999.0),
                human_override=False,
            )
            self.assertEqual(s_huge.idle_timeout_s, 3600.0)
            await orch.release_slot(ReleaseSlotRequest(slot_id=s_zero.slot_id))
            await orch.release_slot(ReleaseSlotRequest(slot_id=s_huge.slot_id))

            # Peeked temporary slot must NEVER be reaped as empty_display_timeout while user borrows it!
            s_peek = await orch.allocate_slot(
                AllocateSlotRequest(task_id="borrowed-temp", keep_alive=False),
                human_override=False,
            )
            fake.windows.append(
                {
                    "window_id": 77201,
                    "pid": 77001,
                    "app_name": "Feishu",
                    "layer": 0,
                    "is_on_screen": True,
                    "title": "Feishu",
                    "bounds": {"x": 220.0, "y": 90.0, "width": 1200.0, "height": 800.0},
                }
            )
            await orch.bind_app(BindAppRequest(slot_id=s_peek.slot_id, pid=77001))
            await orch.peek_slot(s_peek.slot_id)
            t1 = time.time()
            # Even after 10 hours while actively peeked, reaper skips it!
            self.assertEqual(await orch.reap_stale_slots_once(now=t1 + 36000.0), [])
            self.assertEqual(orch.slot_pool.get_slot(s_peek.slot_id).state, SlotState.BOUND)

            # Human owner CAN explicitly pin any slot
            s_human_pin = await orch.allocate_slot(
                AllocateSlotRequest(task_id="feishu-temp-task", keep_alive=False)
            )
            await orch.update_slot_keep_alive(
                s_human_pin.slot_id,
                SlotKeepAliveRequest(keep_alive=True),
                human_override=True,
            )
            self.assertTrue(orch.slot_pool.get_slot(s_human_pin.slot_id).keep_alive)
        finally:
            await orch.slot_pool.shutdown()

    async def test_plan_a_release_stows_app_via_native_hide_and_unhides_on_rebind(self) -> None:
        alive = {2001}
        hidden_pids: set[int] = set()
        hide_calls: list[int] = []
        unhide_calls: list[int] = []
        bounds_at_unhide: list[dict[str, Any]] = []

        def fake_hide(pid: int) -> bool:
            hide_calls.append(pid)
            hidden_pids.add(pid)
            for w in fake.windows:
                if w["pid"] == pid:
                    w["is_on_screen"] = False
            return True

        def fake_unhide(pid: int) -> bool:
            unhide_calls.append(pid)
            for w in fake.windows:
                if w["pid"] == pid and w["window_id"] == 8001:
                    bounds_at_unhide.append(dict(w["bounds"]))
                    w["is_on_screen"] = True
            hidden_pids.discard(pid)
            return True

        orch, fake = self._make_orch(
            alive,
            hide_app_fn=fake_hide,
            is_app_hidden_fn=lambda p: p in hidden_pids,
            unhide_app_fn=fake_unhide,
        )
        await orch.slot_pool.initialize()
        try:
            s1 = await orch.allocate_slot(AllocateSlotRequest(task_id="chrome-task-1"))
            fake.windows.extend(
                [
                    {
                        "window_id": 8001,
                        "pid": 2001,
                        "app_name": "Google Chrome",
                        "layer": 0,
                        "is_on_screen": True,
                        "title": "Creem",
                        "bounds": {"x": 1950.0, "y": 30.0, "width": 1600.0, "height": 950.0},
                    },
                    # Off-screen Chromium helper surface must NOT count as an external window
                    {
                        "window_id": 8002,
                        "pid": 2001,
                        "app_name": "Google Chrome",
                        "layer": 0,
                        "is_on_screen": False,
                        "title": "",
                        "bounds": {"x": 200.0, "y": 50.0, "width": 400.0, "height": 100.0},
                    },
                ]
            )
            await orch.bind_app(BindAppRequest(slot_id=s1.slot_id, pid=2001))

            # Default release (close_apps=False) must hide Chrome silently without Cmd+Q
            # AND pre-park its hidden window centered on Display 1 so clicking Dock never opens on Display 2
            await orch.release_slot(ReleaseSlotRequest(slot_id=s1.slot_id))
            self.assertEqual(hide_calls, [2001])
            self.assertEqual(fake.hotkeys, [])
            self.assertEqual(fake.clicks, [])
            self.assertIn(2001, hidden_pids)
            parked_b = fake.windows[0]["bounds"]
            self.assertGreaterEqual(parked_b["x"], 40.0)
            self.assertLessEqual(parked_b["x"] + parked_b["width"], 1920.0)

            # Next task re-binding the hidden Chrome PID must pre-move into slot BEFORE unhide (0ms flash!)
            s2 = await orch.allocate_slot(AllocateSlotRequest(task_id="chrome-task-2"))
            bound = await orch.bind_app(BindAppRequest(slot_id=s2.slot_id, pid=2001))
            self.assertEqual(unhide_calls, [2001])
            self.assertEqual(len(bounds_at_unhide), 1)
            self.assertGreaterEqual(bounds_at_unhide[0]["x"], 1920.0)
            self.assertEqual(bound["window_id"], 8001)
            self.assertNotIn(2001, hidden_pids)
        finally:
            await orch.slot_pool.shutdown()

    async def test_plan_a_release_minimizes_only_slot_window_when_external_window_exists(self) -> None:
        alive = {2002}
        hide_calls: list[int] = []
        orch, fake = self._make_orch(alive, hide_app_fn=lambda p: (hide_calls.append(p) or True))
        await orch.slot_pool.initialize()
        try:
            s1 = await orch.allocate_slot(AllocateSlotRequest(task_id="chrome-dual-win"))
            fake.windows.append(
                {
                    "window_id": 8101,
                    "pid": 2002,
                    "app_name": "Google Chrome",
                    "layer": 0,
                    "is_on_screen": True,
                    "title": "Slot Window",
                    "bounds": {"x": 1950.0, "y": 30.0, "width": 1400.0, "height": 900.0},
                }
            )
            fake.window_elements[8101] = [
                {"element_token": "s1:1", "role": "AXButton", "subrole": "AXCloseButton", "enabled": True},
                {"element_token": "s1:2", "role": "AXButton", "subrole": "AXFullScreenButton", "enabled": True},
                {"element_token": "s1:3", "role": "AXButton", "subrole": "AXMinimizeButton", "enabled": True},
            ]
            await orch.bind_app(BindAppRequest(slot_id=s1.slot_id, pid=2002))
            # User also has another Chrome window open on Display 1 outside the slot
            fake.windows.append(
                {
                    "window_id": 8199,
                    "pid": 2002,
                    "app_name": "Google Chrome",
                    "layer": 0,
                    "is_on_screen": True,
                    "title": "User Main Window",
                    "bounds": {"x": 100.0, "y": 100.0, "width": 1200.0, "height": 800.0},
                }
            )

            await orch.release_slot(ReleaseSlotRequest(slot_id=s1.slot_id))
            # Must NOT hide the whole app because Display 1 has window 8199
            self.assertEqual(hide_calls, [])
            # Must click ONLY AXMinimizeButton (s1:3) in background on window 8101
            self.assertEqual(len(fake.clicks), 1)
            self.assertEqual(fake.clicks[0]["window_id"], 8101)
            self.assertEqual(fake.clicks[0]["element_token"], "s1:3")
            self.assertEqual(fake.clicks[0]["delivery_mode"], "background")
        finally:
            await orch.slot_pool.shutdown()

    async def test_plan_a_handoff_to_main_and_stow_opt_out(self) -> None:
        alive = {2003, 2004}
        hide_calls: list[int] = []
        orch, fake = self._make_orch(alive, hide_app_fn=lambda p: (hide_calls.append(p) or True))
        await orch.slot_pool.initialize()
        try:
            # 1) handoff_to_main=True cleanly centers window on Display 1 (1920x1080)
            s1 = await orch.allocate_slot(AllocateSlotRequest(task_id="kyc-handoff"))
            fake.windows.append(
                {
                    "window_id": 8201,
                    "pid": 2003,
                    "app_name": "Google Chrome",
                    "layer": 0,
                    "is_on_screen": True,
                    "title": "Creem KYC",
                    "bounds": {"x": 1950.0, "y": 30.0, "width": 1800.0, "height": 1000.0},
                }
            )
            await orch.bind_app(BindAppRequest(slot_id=s1.slot_id, pid=2003))
            await orch.release_slot(
                ReleaseSlotRequest(slot_id=s1.slot_id, handoff_to_main=True)
            )
            self.assertEqual(hide_calls, [])
            self.assertIn(2003, fake.brought_to_front)
            b = fake.windows[0]["bounds"]
            self.assertGreaterEqual(b["x"], 40.0)
            self.assertLessEqual(b["x"] + b["width"], 1920.0)
            self.assertLessEqual(b["width"], 1440.0)
            self.assertLessEqual(b["height"], 900.0)

            # 2) stow_windows=False leaves window untouched
            s2 = await orch.allocate_slot(AllocateSlotRequest(task_id="no-stow"))
            fake.windows.append(
                {
                    "window_id": 8202,
                    "pid": 2004,
                    "app_name": "Notes",
                    "layer": 0,
                    "is_on_screen": True,
                    "title": "Notes",
                    "bounds": {"x": 1950.0, "y": 30.0, "width": 900.0, "height": 600.0},
                }
            )
            await orch.bind_app(BindAppRequest(slot_id=s2.slot_id, pid=2004))
            await orch.release_slot(
                ReleaseSlotRequest(slot_id=s2.slot_id, stow_windows=False)
            )
            self.assertEqual(hide_calls, [])
            self.assertEqual(fake.clicks, [])
        finally:
            await orch.slot_pool.shutdown()

    async def test_plan_a_shared_pid_across_slots_never_hidden(self) -> None:
        alive = {2005}
        hide_calls: list[int] = []
        orch, fake = self._make_orch(alive, hide_app_fn=lambda p: (hide_calls.append(p) or True))
        await orch.slot_pool.initialize()
        try:
            s1 = await orch.allocate_slot(AllocateSlotRequest(task_id="shared-1"))
            fake.windows.append(
                {
                    "window_id": 8301,
                    "pid": 2005,
                    "app_name": "Google Chrome",
                    "layer": 0,
                    "is_on_screen": True,
                    "title": "Tab 1",
                    "bounds": {"x": 1950.0, "y": 30.0, "width": 1400.0, "height": 900.0},
                }
            )
            await orch.bind_app(BindAppRequest(slot_id=s1.slot_id, pid=2005))

            s2 = await orch.allocate_slot(AllocateSlotRequest(task_id="shared-2"))
            fake.windows.append(
                {
                    "window_id": 8302,
                    "pid": 2005,
                    "app_name": "Google Chrome",
                    "layer": 0,
                    "is_on_screen": True,
                    "title": "Tab 2",
                    "bounds": {"x": 3870.0, "y": 30.0, "width": 1400.0, "height": 900.0},
                }
            )
            await orch.bind_app(BindAppRequest(slot_id=s2.slot_id, pid=2005))

            await orch.release_slot(ReleaseSlotRequest(slot_id=s1.slot_id))
            self.assertEqual(hide_calls, [])
            self.assertEqual(fake.clicks, [])
        finally:
            await orch.slot_pool.shutdown()

    async def test_peek_bidirectional_child_window_follow_and_return(self) -> None:
        alive = {5633}
        orch, fake = self._make_orch(alive)
        await orch.slot_pool.initialize()
        try:
            s1 = await orch.allocate_slot(
                AllocateSlotRequest(task_id="wechat-watch-resident", keep_alive=True)
            )
            fake.windows.append(
                {
                    "window_id": 426,
                    "pid": 5633,
                    "app_name": "WeChat",
                    "layer": 0,
                    "is_on_screen": True,
                    "title": "微信",
                    "bounds": {"x": 1950.0, "y": 30.0, "width": 1280.0, "height": 820.0},
                }
            )
            await orch.bind_app(BindAppRequest(slot_id=s1.slot_id, pid=5633))

            # 1) User peeks WeChat onto Display 1
            res = await orch.peek_slot(s1.slot_id)
            self.assertTrue(res["ok"])
            self.assertLess(fake.windows[0]["bounds"]["x"], 1920.0)

            # 2) While peeked, user clicks a chat image -> WeChat opens image viewer on Display 2!
            fake.windows.append(
                {
                    "window_id": 127188,
                    "pid": 5633,
                    "app_name": "WeChat",
                    "layer": 0,
                    "is_on_screen": True,
                    "title": "图片和视频",
                    "bounds": {"x": 3014.0, "y": 50.0, "width": 825.0, "height": 997.0},
                }
            )

            # 3) Patrol immediately pulls the image viewer onto Display 1 (clamped & centered)
            p1 = await orch.window_fence.patrol_once()
            self.assertEqual(len(p1["peek_followed"]), 1)
            self.assertEqual(p1["peek_followed"][0]["window_id"], 127188)
            img_b = fake.windows[1]["bounds"]
            self.assertGreaterEqual(img_b["x"], 40.0)
            self.assertLessEqual(img_b["x"] + img_b["width"], 1920.0)
            self.assertLessEqual(img_b["height"], 960.0)

            # 4) User manually drags image viewer to left side of Display 1 -> patrol MUST NOT fight it
            fake.windows[1]["bounds"]["x"] = 120.0
            fake.windows[1]["bounds"]["y"] = 80.0
            p2 = await orch.window_fence.patrol_once()
            self.assertEqual(p2["peek_followed"], [])
            self.assertEqual(fake.windows[1]["bounds"]["x"], 120.0)

            # 5) Unpeek returns BOTH main WeChat AND image viewer cleanly back into slot-1 (x >= 1920)
            await orch.unpeek_slot(s1.slot_id)
            self.assertGreaterEqual(fake.windows[0]["bounds"]["x"], 1920.0)
            self.assertGreaterEqual(fake.windows[1]["bounds"]["x"], 1920.0)
        finally:
            await orch.slot_pool.shutdown()

    async def test_bind_prefers_main_window_over_image_viewer_and_prunes_closed_wid(self) -> None:
        alive = {5633}
        orch, fake = self._make_orch(alive)
        await orch.slot_pool.initialize()
        try:
            s1 = await orch.allocate_slot(
                AllocateSlotRequest(task_id="wechat-primary", keep_alive=True)
            )
            # Transient image viewer appears BEFORE main WeChat window in list_windows
            fake.windows.extend(
                [
                    {
                        "window_id": 127188,
                        "pid": 5633,
                        "app_name": "WeChat",
                        "layer": 0,
                        "is_on_screen": True,
                        "title": "图片和视频",
                        "bounds": {"x": 1950.0, "y": 30.0, "width": 825.0, "height": 997.0},
                    },
                    {
                        "window_id": 426,
                        "pid": 5633,
                        "app_name": "WeChat",
                        "layer": 0,
                        "is_on_screen": True,
                        "title": "微信",
                        "bounds": {"x": 1950.0, "y": 30.0, "width": 1280.0, "height": 820.0},
                    },
                ]
            )
            bound = await orch.bind_app(BindAppRequest(slot_id=s1.slot_id, pid=5633))
            # Must choose main WeChat window (426), NOT transient viewer (127188)
            self.assertEqual(bound["window_id"], 426)

            # Simulate stale closed wid sitting at index 0, then peek -> must prune & peek live 426
            await orch.slot_pool.sync_pid_windows(s1.slot_id, 5633, [999999, 426])
            fake.windows = [w for w in fake.windows if w["window_id"] == 426]
            peek_res = await orch.peek_slot(s1.slot_id)
            self.assertEqual(peek_res["window_id"], 426)
            self.assertEqual(orch.slot_pool.get_slot(s1.slot_id).bound_windows[5633], [426])
        finally:
            await orch.slot_pool.shutdown()


if __name__ == "__main__":
    unittest.main()
