"""Offline unit tests for heal geometry preservation & dashboard thumbnail resilience."""

from __future__ import annotations

import asyncio
import time
import unittest
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from pgo.cua_client import CuaDriverError
from pgo.orchestrator import ParallelGUIOrchestrator, ThumbnailUnavailableError
from pgo.server import create_app
from pgo.slot_pool import VirtualDisplaySlotPool
from pgo.window_fence import WindowFence


class FakeHealCua:
    def __init__(self) -> None:
        self.displays = [{"display_id": 313, "x": 1920.0, "y": 0.0, "width": 1920.0, "height": 1080.0}]
        self.windows: list[dict[str, Any]] = [
            {
                "window_id": 50159,
                "pid": 53892,
                "layer": 0,
                "is_on_screen": True,
                "app_name": "CloudDrive",
                "title": "CloudDrive",
                "bounds": {"x": 1950.0, "y": 30.0, "width": 1024.0, "height": 670.0},
            },
            {
                "window_id": 62357,
                "pid": 53892,
                "layer": 0,
                "is_on_screen": True,
                "app_name": "CloudDrive",
                "title": "Open",
                "bounds": {"x": 520.0, "y": 161.0, "width": 880.0, "height": 448.0},
            },
        ]
        self.moves: list[dict[str, Any]] = []
        self.screenshot_calls = 0
        self.fail_screenshots = False

    async def start(self) -> dict[str, Any]:
        return {"status": "ok"}

    async def close(self) -> None:
        pass

    @property
    def is_running(self) -> bool:
        return True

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
        if name == "get_window_state":
            self.screenshot_calls += 1
            if self.fail_screenshots:
                raise CuaDriverError("cua-driver MCP request tools/call timed out after 8.0s", code="timeout")
            out_path = args.get("screenshot_out_file")
            if out_path:
                Path(out_path).write_bytes(b"\x89PNG\r\n\x1a\nFAKE_THUMB_" + str(self.screenshot_calls).encode())
            return {"ok": True, "text": "ok", "structured": {}}
        return {"ok": True, "text": "ok", "structured": {}}


class TestHealGeometryPreservation(unittest.IsolatedAsyncioTestCase):
    async def test_heal_preserves_window_size_and_refences_modal_immediately(self) -> None:
        fake = FakeHealCua()
        pool = VirtualDisplaySlotPool(
            fake,  # type: ignore[arg-type]
            slot_count=1,
            on_demand=True,
            align_right_of_main=False,
            display_op_spacing_s=0.0,
        )
        await pool.initialize()
        slot = await pool.allocate("t-heal-geom")
        fence = WindowFence(fake, pool)  # type: ignore[arg-type]
        try:
            await fence.bind_app(slot.slot_id, pid=53892)
            # Verify initial placement inside slot (1950, 30, 1024x670) + Open modal at (2000, 80, 880x448)
            main_w = next(w for w in fake.windows if w["window_id"] == 50159)
            modal_w = next(w for w in fake.windows if w["window_id"] == 62357)
            self.assertEqual((main_w["bounds"]["width"], main_w["bounds"]["height"]), (1024.0, 670.0))
            self.assertEqual((modal_w["bounds"]["x"], modal_w["bounds"]["y"]), (2000.0, 80.0))

            # Simulate display 313 vanishing -> macOS dumps both windows to primary display
            main_w["bounds"] = {"x": 120.0, "y": 80.0, "width": 1024.0, "height": 670.0}
            modal_w["bounds"] = {"x": 520.0, "y": 161.0, "width": 880.0, "height": 448.0}

            # Simulate healed display 314 at same right-aligned origin (1920, 0, 1920x1080)
            fake.displays = [{"display_id": 314, "x": 1920.0, "y": 0.0, "width": 1920.0, "height": 1080.0}]
            fake.moves.clear()

            await fence.enforce_slot_now(slot.slot_id)

            # Main window MUST retain 1024x670 at (1950, 30), NEVER stretched to 1860x1020
            self.assertEqual(main_w["bounds"]["x"], 1950.0)
            self.assertEqual(main_w["bounds"]["y"], 30.0)
            self.assertEqual(main_w["bounds"]["width"], 1024.0)
            self.assertEqual(main_w["bounds"]["height"], 670.0)

            # Open modal MUST also be pulled back into healed slot immediately with original 880x448
            self.assertEqual(modal_w["bounds"]["x"], 2000.0)
            self.assertEqual(modal_w["bounds"]["y"], 80.0)
            self.assertEqual(modal_w["bounds"]["width"], 880.0)
            self.assertEqual(modal_w["bounds"]["height"], 448.0)
        finally:
            await pool.shutdown()

    async def test_heal_clamps_oversized_window_to_slot(self) -> None:
        fake = FakeHealCua()
        fake.windows = [
            {
                "window_id": 60001,
                "pid": 53892,
                "layer": 0,
                "is_on_screen": True,
                "app_name": "WideApp",
                "title": "WideApp",
                "bounds": {"x": 100.0, "y": 100.0, "width": 2400.0, "height": 1300.0},
            }
        ]
        pool = VirtualDisplaySlotPool(
            fake,  # type: ignore[arg-type]
            slot_count=1,
            on_demand=True,
            align_right_of_main=False,
            display_op_spacing_s=0.0,
        )
        await pool.initialize()
        slot = await pool.allocate("t-heal-clamp")
        fence = WindowFence(fake, pool)  # type: ignore[arg-type]
        try:
            await fence.bind_app(slot.slot_id, pid=53892)
            w = fake.windows[0]
            self.assertEqual(w["bounds"]["width"], 1860.0)
            self.assertEqual(w["bounds"]["height"], 1020.0)
        finally:
            await pool.shutdown()


class TestThumbnailResilience(unittest.IsolatedAsyncioTestCase):
    async def _make_orch(self) -> tuple[ParallelGUIOrchestrator, FakeHealCua, str]:
        fake = FakeHealCua()
        orch = ParallelGUIOrchestrator(
            slot_count=1,
            on_demand=True,
            display_op_spacing_s=0.0,
            thumbnail_cache_ttl_s=4.0,
            thumbnail_timeout_s=8.0,
        )
        orch.cua = fake  # type: ignore[assignment]
        orch.slot_pool.cua = fake  # type: ignore[assignment]
        orch.slot_pool.align_right_of_main = False
        orch.window_fence.cua = fake  # type: ignore[assignment]
        orch.lease_manager.cua = fake  # type: ignore[assignment]
        orch.router.cua = fake  # type: ignore[assignment]
        orch.takeover.cua = fake  # type: ignore[assignment]
        await orch.slot_pool.initialize()
        slot = await orch.slot_pool.allocate("t-thumb")
        await orch.window_fence.bind_app(slot.slot_id, pid=53892)
        return orch, fake, slot.slot_id

    async def test_thumbnail_caches_4s_defers_when_busy_and_falls_back_on_timeout(self) -> None:
        orch, fake, slot_id = await self._make_orch()
        try:
            # 1. First call captures fresh PNG
            png1 = await orch.capture_slot_thumbnail(slot_id)
            self.assertIsNotNone(png1)
            self.assertEqual(fake.screenshot_calls, 1)

            # 2. Immediate second call hits 4.0s cache -> zero extra cua-driver calls
            png2 = await orch.capture_slot_thumbnail(slot_id)
            self.assertEqual(png2, png1)
            self.assertEqual(fake.screenshot_calls, 1)

            # 3. Expire cache, then hold active slot op -> returns stale cache without hitting cua-driver
            orch._thumb_cache[slot_id] = (time.monotonic() - 10.0, png1)  # type: ignore[arg-type]
            with orch._track_slot_op(slot_id):
                png_busy = await orch.capture_slot_thumbnail(slot_id)
            self.assertEqual(png_busy, png1)
            self.assertEqual(fake.screenshot_calls, 1)

            # 4. Timeout on refresh with stale cache -> gracefully returns stale PNG instead of raising
            fake.fail_screenshots = True
            png_stale = await orch.capture_slot_thumbnail(slot_id)
            self.assertEqual(png_stale, png1)
            self.assertEqual(fake.screenshot_calls, 2)

            # 5. Timeout with NO cache -> raises ThumbnailUnavailableError (NOT raw CuaDriverError 500)
            orch._thumb_cache.pop(slot_id, None)
            with self.assertRaises(ThumbnailUnavailableError):
                await orch.capture_slot_thumbnail(slot_id)
        finally:
            await orch.slot_pool.shutdown()

    def test_server_returns_503_instead_of_500_when_thumbnail_unavailable(self) -> None:
        fake = FakeHealCua()
        fake.fail_screenshots = True
        orch = ParallelGUIOrchestrator(
            slot_count=1,
            on_demand=True,
            display_op_spacing_s=0.0,
        )
        orch.cua = fake  # type: ignore[assignment]
        orch.slot_pool.cua = fake  # type: ignore[assignment]
        orch.slot_pool.align_right_of_main = False
        orch.window_fence.cua = fake  # type: ignore[assignment]
        orch.lease_manager.cua = fake  # type: ignore[assignment]
        orch.router.cua = fake  # type: ignore[assignment]
        orch.takeover.cua = fake  # type: ignore[assignment]

        app = create_app(orchestrator=orch)
        with TestClient(app) as client:
            r_alloc = client.post("/slots/allocate", json={"task_id": "t-http-503"})
            self.assertEqual(r_alloc.status_code, 200)
            slot_id = r_alloc.json()["slot_id"]
            r_bind = client.post("/slots/bind_app", json={"slot_id": slot_id, "pid": 53892})
            self.assertEqual(r_bind.status_code, 200)
            r_thumb = client.get(f"/slots/{slot_id}/thumbnail")
            self.assertEqual(r_thumb.status_code, 503)
            self.assertEqual(r_thumb.headers.get("retry-after"), "2")


if __name__ == "__main__":
    unittest.main()
