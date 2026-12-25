"""Unit tests for VirtualDisplaySlotPool (both on-demand and pre-provisioned modes)."""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pgo.models import SlotState
from pgo.slot_pool import SlotUnavailableError, VirtualDisplaySlotPool


class FakeCuaClient:
    """Simulates macOS WindowServer leftward shifting of virtual displays."""

    def __init__(self) -> None:
        self.next_did = 100
        self.displays: list[dict[str, Any]] = []
        self.sessions: set[str] = set()
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def _recompute_x(self) -> None:
        # Newest display sits at -w, older ones shift left by -w each
        n = len(self.displays)
        for i, d in enumerate(self.displays):
            d["x"] = -d["width"] * (n - i)

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
        raise_on_tool_error: bool = False,
    ) -> dict[str, Any]:
        args = dict(arguments or {})
        self.calls.append((name, args))

        if name == "start_session":
            self.sessions.add(args["session"])
            return {"ok": True, "is_error": False, "text": "ok", "structured": {"session": args["session"]}}
        if name == "end_session":
            self.sessions.discard(args["session"])
            return {"ok": True, "is_error": False, "text": "ok", "structured": {}}
        if name == "set_agent_cursor_enabled":
            return {"ok": True, "is_error": False, "text": "ok", "structured": {}}
        if name == "agent_display":
            action = args["action"]
            if action == "create":
                w = float(args.get("width", 1440))
                h = float(args.get("height", 900))
                did = self.next_did
                self.next_did += 1
                new_d = {"display_id": did, "x": -w, "y": 0.0, "width": w, "height": h}
                self.displays.append(new_d)
                self._recompute_x()
                return {"ok": True, "is_error": False, "text": f"Created {did}", "structured": dict(new_d)}
            if action == "list":
                return {
                    "ok": True,
                    "is_error": False,
                    "text": f"{len(self.displays)} displays",
                    "structured": {"displays": [dict(d) for d in self.displays]},
                }
            if action == "remove":
                did = int(args["display_id"])
                self.displays = [d for d in self.displays if d["display_id"] != did]
                self._recompute_x()
                return {"ok": True, "is_error": False, "text": f"Removed {did}", "structured": {}}
        return {"ok": True, "is_error": False, "text": "ok", "structured": {}}


class TestVirtualDisplaySlotPool(unittest.IsolatedAsyncioTestCase):
    async def test_on_demand_create_and_teardown(self) -> None:
        fake = FakeCuaClient()
        pool = VirtualDisplaySlotPool(
            fake,  # type: ignore[arg-type]
            slot_count=4,
            width=1440,
            height=900,
            on_demand=True,
            display_op_spacing_s=0.0,
            heartbeat_interval_s=60.0,
        )
        await pool.initialize()
        # Idle Mac: ZERO displays created at startup
        self.assertEqual(len(fake.displays), 0)
        self.assertEqual(pool.stats()["active_displays_count"], 0)

        # Allocate 2 tasks -> exactly 2 displays, shifted coords reconciled
        s1 = await pool.allocate("t-1")
        self.assertEqual(len(fake.displays), 1)
        self.assertEqual(s1.bounds.x, -1440.0)

        s2 = await pool.allocate("t-2")
        self.assertEqual(len(fake.displays), 2)
        self.assertEqual(pool.get_slot("slot-1").bounds.x, -2880.0)
        self.assertEqual(s2.bounds.x, -1440.0)

        # Release slot-1 -> display removed immediately, slot-2 coordinate re-synced
        await pool.release("slot-1")
        self.assertEqual(len(fake.displays), 1)
        self.assertIsNone(pool.get_slot("slot-1").display_id)
        self.assertEqual(pool.get_slot("slot-2").bounds.x, -1440.0)

        # Release slot-2 -> back to 0 displays while idle!
        await pool.release("slot-2")
        self.assertEqual(len(fake.displays), 0)
        self.assertEqual(pool.stats()["active_displays_count"], 0)

        await pool.shutdown()

    async def test_pre_provisioned_geometry_reconciliation_and_overflow(self) -> None:
        fake = FakeCuaClient()
        pool = VirtualDisplaySlotPool(
            fake,  # type: ignore[arg-type]
            slot_count=4,
            width=1440,
            height=900,
            on_demand=False,
            stagger_s=0.0,
            display_op_spacing_s=0.0,
            heartbeat_interval_s=60.0,
        )
        slots = await pool.initialize()
        self.assertEqual(len(slots), 4)
        self.assertEqual([s.bounds.x for s in slots if s.bounds], [-5760.0, -4320.0, -2880.0, -1440.0])

        allocated = [await pool.allocate(f"t-{i}") for i in range(4)]
        with self.assertRaises(SlotUnavailableError):
            await pool.allocate("t-overflow")

        for s in allocated:
            rel = await pool.release(s.slot_id)
            self.assertEqual(rel.state, SlotState.IDLE)
            self.assertNotIn(s.task_session, fake.sessions)
        self.assertEqual(len(fake.displays), 4)

        await pool.shutdown()
        self.assertEqual(len(fake.displays), 0)

    async def test_resolution_collapse_self_heal(self) -> None:
        fake = FakeCuaClient()
        healed: list[str] = []

        async def on_heal(slot: Any) -> None:
            healed.append(slot.slot_id)

        pool = VirtualDisplaySlotPool(
            fake,  # type: ignore[arg-type]
            slot_count=2,
            on_demand=True,
            display_op_spacing_s=0.0,
            heartbeat_interval_s=60.0,
            rebuild_cooldown_s=10.0,
            on_slot_healed=on_heal,
        )
        await pool.initialize()
        await pool.allocate("t-heal")
        # Simulate WindowServer unexpectedly dropping the active display
        fake.displays.pop(0)

        slots = await pool.refresh_geometry(allow_heal=True)
        await asyncio.sleep(0.05)
        self.assertEqual(healed, ["slot-1"])
        self.assertEqual(slots[0].heal_count, 1)
        self.assertEqual(slots[0].bounds.width, 1920.0)
        self.assertEqual(slots[0].bounds.height, 1080.0)
        self.assertEqual(slots[0].state, SlotState.BOUND)

        await pool.shutdown()

    async def test_lock_resolution_enforces_default_1920x1080(self) -> None:
        fake = FakeCuaClient()
        pool = VirtualDisplaySlotPool(
            fake,  # type: ignore[arg-type]
            slot_count=2,
            width=1920,
            height=1080,
            lock_resolution=True,
            on_demand=True,
            align_right_of_main=False,
            display_op_spacing_s=0.0,
            heartbeat_interval_s=60.0,
        )
        await pool.initialize()
        s1 = await pool.allocate("t-custom-ignored", width=1440, height=960)
        self.assertEqual(s1.bounds.width, 1920.0)
        self.assertEqual(s1.bounds.height, 1080.0)
        self.assertTrue(pool.stats()["lock_resolution"])
        await pool.shutdown()

    async def test_unlock_resolution_allows_custom_size(self) -> None:
        fake = FakeCuaClient()
        pool = VirtualDisplaySlotPool(
            fake,  # type: ignore[arg-type]
            slot_count=2,
            width=1920,
            height=1080,
            lock_resolution=False,
            on_demand=True,
            align_right_of_main=False,
            display_op_spacing_s=0.0,
            heartbeat_interval_s=60.0,
        )
        await pool.initialize()
        s1 = await pool.allocate("t-custom-ok", width=1440, height=960)
        self.assertEqual(s1.bounds.width, 1440.0)
        self.assertEqual(s1.bounds.height, 960.0)
        await pool.shutdown()

    async def test_align_right_retries_when_display_starts_at_negative_x(self) -> None:
        fake = FakeCuaClient()
        pool = VirtualDisplaySlotPool(
            fake,  # type: ignore[arg-type]
            slot_count=2,
            width=1920,
            height=1080,
            on_demand=True,
            align_right_of_main=True,
            display_op_spacing_s=0.0,
            heartbeat_interval_s=60.0,
        )
        align_calls = 0

        async def fake_align() -> bool:
            nonlocal align_calls
            align_calls += 1
            if align_calls >= 2:
                for idx, d in enumerate(fake.displays):
                    d["x"] = 1920.0 * (idx + 1)
                    d["y"] = 0.0
                return True
            return False

        pool._align_active_displays_right_locked = fake_align  # type: ignore[method-assign]
        await pool.initialize()
        s1 = await pool.allocate("t-align-retry")
        self.assertGreaterEqual(align_calls, 2)
        self.assertEqual(s1.bounds.x, 1920.0)
        self.assertEqual(s1.bounds.y, 0.0)
        await pool.shutdown()

    async def test_fixed_serial_backend_keeps_identical_uuid_across_recreate(self) -> None:
        from pgo.fixed_display import slot_hardware_identity

        class FakeFixedDisplay:
            def __init__(self) -> None:
                self.started = False
                self.closed = False
                self._next_did = 500
                self.displays: dict[int, dict[str, Any]] = {}
                self.created_identities: list[tuple[int, int, int]] = []

            async def start(self) -> None:
                self.started = True

            async def create_display(
                self, *, slot_index: int, name: str, width: int, height: int
            ) -> dict[str, Any]:
                ident = slot_hardware_identity(slot_index)
                self.created_identities.append(ident)
                did = self._next_did
                self._next_did += 1
                uuid = f"FIXED-UUID-SLOT-{slot_index}-{ident[2]:08X}"
                d = {
                    "display_id": did,
                    "uuid": uuid,
                    "name": name,
                    "x": 1920.0 * slot_index,
                    "y": 0.0,
                    "width": float(width),
                    "height": float(height),
                    "vendor_id": ident[0],
                    "product_id": ident[1],
                    "serial_num": ident[2],
                }
                self.displays[did] = d
                return d

            async def remove_display(self, display_id: int) -> dict[str, Any]:
                self.displays.pop(display_id, None)
                return {"ok": True, "removed": True, "display_id": display_id}

            async def list_displays(self) -> list[dict[str, Any]]:
                return list(self.displays.values())

            async def close(self) -> None:
                self.displays.clear()
                self.closed = True

        fake_cua = FakeCuaClient()
        fake_fixed = FakeFixedDisplay()
        pool = VirtualDisplaySlotPool(
            fake_cua,  # type: ignore[arg-type]
            slot_count=2,
            width=1920,
            height=1080,
            on_demand=True,
            align_right_of_main=False,
            display_op_spacing_s=0.0,
            heartbeat_interval_s=60.0,
            fixed_display=fake_fixed,  # type: ignore[arg-type]
        )
        await pool.initialize()
        self.assertTrue(fake_fixed.started)
        self.assertEqual(pool.stats()["display_backend"], "fixed_serial")

        s1 = await pool.allocate("t-1", preferred_slot_id="slot-2")
        uuid1 = s1.display_uuid
        self.assertIsNotNone(uuid1)
        await pool.release("slot-2")
        self.assertEqual(len(fake_fixed.displays), 0)

        s2 = await pool.allocate("t-2", preferred_slot_id="slot-2")
        self.assertEqual(s2.display_uuid, uuid1)
        self.assertEqual(fake_fixed.created_identities[0], fake_fixed.created_identities[1])
        self.assertEqual(len(fake_cua.displays), 0)  # cua agent_display was never called

        await pool.shutdown()
        self.assertTrue(fake_fixed.closed)


if __name__ == "__main__":
    unittest.main()
