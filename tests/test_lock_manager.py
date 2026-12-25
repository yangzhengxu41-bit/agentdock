"""Unit tests for GlobalLeaseManager (offline, mock cua-driver)."""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pgo.lock_manager import GlobalLeaseManager


class FakeCuaClipboard:
    def __init__(self, initial: str = "HUMAN_ORIG") -> None:
        self.clip = initial
        self.escapes = 0
        self.calls: list[tuple[str, dict[str, Any]]] = []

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
        if name == "clipboard_read":
            return {"ok": True, "is_error": False, "text": self.clip, "structured": {"text": self.clip}}
        if name == "clipboard_write":
            self.clip = str(args.get("text", ""))
            return {"ok": True, "is_error": False, "text": "ok", "structured": {}}
        if name == "press_key" and args.get("key") == "escape":
            self.escapes += 1
            return {"ok": True, "is_error": False, "text": "ok", "structured": {}}
        return {"ok": True, "is_error": False, "text": "ok", "structured": {}}


class TestGlobalLeaseManager(unittest.IsolatedAsyncioTestCase):
    async def test_clipboard_mutual_exclusion_and_restore(self) -> None:
        fake = FakeCuaClipboard("HUMAN_SECRET")
        lm = GlobalLeaseManager(
            fake,  # type: ignore[arg-type]
            default_human_idle_threshold_ms=0.0,
            default_max_human_defer_ms=0.0,
        )
        observed: list[tuple[str, str]] = []

        async def worker(name: str, payload: str) -> None:
            async def body() -> str:
                await fake.call_tool("clipboard_write", {"text": payload})
                await asyncio.sleep(0.05)
                cur = (await fake.call_tool("clipboard_read", {"include_text": True}))["structured"]["text"]
                observed.append((name, cur))
                return cur

            await lm.run_with_locks(
                owner=name,
                session=f"sess-{name}",
                need_clipboard=True,
                ttl_ms=1000,
                body=body,
            )

        await asyncio.gather(
            worker("w1", "PAYLOAD_ONE"),
            worker("w2", "PAYLOAD_TWO"),
            worker("w3", "PAYLOAD_THREE"),
        )
        # Every worker saw ONLY its own payload without cross-contamination
        self.assertEqual(dict(observed), {"w1": "PAYLOAD_ONE", "w2": "PAYLOAD_TWO", "w3": "PAYLOAD_THREE"})
        # Original human clipboard restored after all workers finished
        self.assertEqual(fake.clip, "HUMAN_SECRET")

    async def test_watchdog_timeout_sends_escape_and_releases_lock(self) -> None:
        fake = FakeCuaClipboard("BASE")
        lm = GlobalLeaseManager(
            fake,  # type: ignore[arg-type]
            default_human_idle_threshold_ms=0.0,
            default_max_human_defer_ms=0.0,
        )

        async def hung_body() -> None:
            await asyncio.sleep(2.0)

        with self.assertRaises(asyncio.TimeoutError):
            await lm.run_with_locks(
                owner="hung-worker",
                session="s1",
                pid=999,
                window_id=123,
                need_foreground=True,
                need_clipboard=True,
                ttl_ms=200,
                restore_frontmost=False,
                body=hung_body,
            )

        self.assertEqual(lm.watchdog_timeouts, 1)
        self.assertGreaterEqual(fake.escapes, 1)
        self.assertFalse(lm.foreground_lock.is_locked)
        self.assertFalse(lm.clipboard_lock.is_locked)
        self.assertEqual(fake.clip, "BASE")

    async def test_human_idle_preemption_and_override(self) -> None:
        from unittest.mock import patch

        fake = FakeCuaClipboard("BASE")
        lm = GlobalLeaseManager(
            fake,  # type: ignore[arg-type]
            default_human_idle_threshold_ms=800.0,
            default_max_human_defer_ms=300.0,
        )
        # Simulate human actively typing (idle=50ms) -> must defer up to max_defer_ms (~300ms)
        with patch("pgo.lock_manager.get_hid_idle_ms", return_value=50.0):
            defer_ms = await lm.wait_for_human_idle()
            self.assertGreaterEqual(defer_ms, 240.0)
            self.assertEqual(lm.human_defers_count, 1)

            # Per-request override (0ms) bypasses defer immediately
            override_ms = await lm.wait_for_human_idle(idle_threshold_ms=0.0, max_defer_ms=0.0)
            self.assertEqual(override_ms, 0.0)

        # Simulate human idle >= 800ms -> proceeds immediately without defer
        with patch("pgo.lock_manager.get_hid_idle_ms", return_value=1200.0):
            idle_defer = await lm.wait_for_human_idle()
            self.assertLess(idle_defer, 50.0)


if __name__ == "__main__":
    unittest.main()
