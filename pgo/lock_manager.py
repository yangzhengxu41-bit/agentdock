"""Subsystem 4 (Phase 1 MVP): Global Critical-Section / Lease Manager.

Enforces strict partial-order locking to eliminate deadlocks:
    APP_INSTANCE_LOCK[pid]  <  FOREGROUND_INPUT_LOCK  <  CLIPBOARD_LOCK

Features:
  - Priority + FIFO fair async lock queues with wait/hold metrics
  - Human idle preemption gate (default: wait while `human_idle_ms < 800ms`,
    capped at `max_defer_ms = 3000ms`, overridable per-request)
  - Context save & restore for frontmost app and plain-text system clipboard
  - Hard TTL watchdog timeout with automatic Escape cleanup on timeout
"""

from __future__ import annotations

import asyncio
import heapq
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Awaitable, Callable, TypeVar

from pgo.cua_client import CuaMCPClient
from probes.human_probe import get_cursor_position, get_frontmost_app, get_hid_idle_ms

logger = logging.getLogger(__name__)
T = TypeVar("T")


class PriorityAsyncLock:
    """Fair Priority + FIFO async mutex with queue depth tracking."""

    def __init__(self, name: str) -> None:
        self.name = name
        self._locked = False
        self._seq = 0
        self._waiters: list[tuple[int, int, asyncio.Future[None]]] = []
        self._holder: str | None = None
        self._acquired_ts: float = 0.0
        self.total_acquisitions = 0
        self.total_wait_ms = 0.0
        self.total_hold_ms = 0.0

    @property
    def queue_depth(self) -> int:
        return sum(1 for _, _, f in self._waiters if not f.done())

    @property
    def is_locked(self) -> bool:
        return self._locked

    @property
    def holder(self) -> str | None:
        return self._holder

    async def acquire(self, owner: str, priority: int = 0) -> float:
        """Acquire lock; returns wait time in milliseconds."""
        t0 = time.monotonic()
        if not self._locked and not self._waiters:
            self._locked = True
            self._holder = owner
            self._acquired_ts = time.monotonic()
            self.total_acquisitions += 1
            return 0.0

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()
        self._seq += 1
        # Higher priority number = served first (-priority)
        heapq.heappush(self._waiters, (-priority, self._seq, fut))
        try:
            await fut
        except BaseException:
            if not fut.done():
                fut.cancel()
            elif not fut.cancelled():
                # We were handed ownership right as we were cancelled; pass it on.
                self._handoff()
            raise

        wait_ms = (time.monotonic() - t0) * 1000.0
        self._holder = owner
        self._acquired_ts = time.monotonic()
        self.total_acquisitions += 1
        self.total_wait_ms += wait_ms
        return wait_ms

    def release(self) -> float:
        """Release lock; returns hold time in milliseconds."""
        if not self._locked:
            return 0.0
        hold_ms = (time.monotonic() - self._acquired_ts) * 1000.0
        self.total_hold_ms += hold_ms
        self._holder = None
        self._handoff()
        return hold_ms

    def _handoff(self) -> None:
        while self._waiters:
            _, _, fut = heapq.heappop(self._waiters)
            if not fut.done():
                fut.set_result(None)
                return
        self._locked = False


@dataclass
class LeaseMetrics:
    lock_wait_ms: float = 0.0
    human_defer_ms: float = 0.0
    hold_ms: float = 0.0
    restored_frontmost: bool = False
    restored_clipboard: bool = False
    timed_out: bool = False


class GlobalLeaseManager:
    """Coordinates APP_INSTANCE_LOCK, FOREGROUND_INPUT_LOCK, and CLIPBOARD_LOCK."""

    def __init__(
        self,
        cua: CuaMCPClient,
        *,
        default_human_idle_threshold_ms: float = 800.0,
        default_max_human_defer_ms: float = 3000.0,
    ) -> None:
        self.cua = cua
        self.default_human_idle_threshold_ms = default_human_idle_threshold_ms
        self.default_max_human_defer_ms = default_max_human_defer_ms

        self._app_locks: dict[int, PriorityAsyncLock] = {}
        self.foreground_lock = PriorityAsyncLock("FOREGROUND_INPUT_LOCK")
        self.clipboard_lock = PriorityAsyncLock("CLIPBOARD_LOCK")

        self.watchdog_timeouts = 0
        self.human_defers_count = 0

    def get_app_lock(self, pid: int) -> PriorityAsyncLock:
        lock = self._app_locks.get(pid)
        if lock is None:
            lock = PriorityAsyncLock(f"APP_INSTANCE_LOCK[{pid}]")
            self._app_locks[pid] = lock
        return lock

    async def wait_for_human_idle(
        self,
        *,
        idle_threshold_ms: float | None = None,
        max_defer_ms: float | None = None,
    ) -> float:
        """Yield politely if the human is actively typing/moving physical mouse."""
        thresh = (
            self.default_human_idle_threshold_ms
            if idle_threshold_ms is None
            else float(idle_threshold_ms)
        )
        max_defer = (
            self.default_max_human_defer_ms
            if max_defer_ms is None
            else float(max_defer_ms)
        )
        if thresh <= 0 or max_defer <= 0:
            return 0.0

        t0 = time.monotonic()
        deferred = False
        while True:
            idle_ms = get_hid_idle_ms()
            if idle_ms >= thresh:
                break
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            if elapsed_ms >= max_defer:
                break
            deferred = True
            await asyncio.sleep(0.08)

        total_defer_ms = (time.monotonic() - t0) * 1000.0
        if deferred:
            self.human_defers_count += 1
        return total_defer_ms

    @asynccontextmanager
    async def app_instance_lease(
        self, pid: int, *, owner: str, priority: int = 0
    ) -> AsyncIterator[float]:
        lock = self.get_app_lock(pid)
        wait_ms = await lock.acquire(owner=owner, priority=priority)
        try:
            yield wait_ms
        finally:
            lock.release()

    async def run_with_locks(
        self,
        *,
        owner: str,
        session: str,
        pid: int | None = None,
        window_id: int | None = None,
        need_app_lock: bool = False,
        need_foreground: bool = False,
        need_clipboard: bool = False,
        priority: int = 0,
        ttl_ms: int = 3000,
        human_idle_threshold_ms: float | None = None,
        max_human_defer_ms: float | None = None,
        restore_frontmost: bool = True,
        restore_clipboard: bool = True,
        pre_clipboard_hook: Callable[[], Awaitable[None]] | None = None,
        body: Callable[[], Awaitable[T]],
    ) -> tuple[T, LeaseMetrics]:
        """Acquire locks in strict partial order, run `body` under hard TTL, restore context."""
        metrics = LeaseMetrics()
        acquired: list[PriorityAsyncLock] = []
        saved_frontmost: dict[str, Any] | None = None
        saved_cursor: tuple[float, float] | None = None
        saved_clipboard_text: str | None = None
        clipboard_had_text = False
        t_hold = time.monotonic()

        try:
            # Strict partial order: APP_INSTANCE_LOCK -> FOREGROUND_INPUT_LOCK -> CLIPBOARD_LOCK
            if need_app_lock and pid is not None:
                al = self.get_app_lock(pid)
                metrics.lock_wait_ms += await al.acquire(owner=owner, priority=priority)
                acquired.append(al)

            if need_foreground:
                metrics.lock_wait_ms += await self.foreground_lock.acquire(
                    owner=owner, priority=priority
                )
                acquired.append(self.foreground_lock)
                metrics.human_defer_ms = await self.wait_for_human_idle(
                    idle_threshold_ms=human_idle_threshold_ms,
                    max_defer_ms=max_human_defer_ms,
                )
                if restore_frontmost:
                    saved_frontmost = get_frontmost_app()
                    saved_cursor = get_cursor_position()

            if pre_clipboard_hook is not None:
                await pre_clipboard_hook()

            if need_clipboard:
                metrics.lock_wait_ms += await self.clipboard_lock.acquire(
                    owner=owner, priority=priority
                )
                acquired.append(self.clipboard_lock)
                t_hold = time.monotonic()
                if restore_clipboard:
                    cb_res = await self.cua.call_tool(
                        "clipboard_read",
                        {"include_text": True, "session": session},
                    )
                    sc = cb_res["structured"]
                    if cb_res["ok"] and isinstance(sc.get("text"), str):
                        saved_clipboard_text = sc["text"]
                        clipboard_had_text = True
            else:
                t_hold = time.monotonic()

            try:
                result = await asyncio.wait_for(body(), timeout=max(0.2, ttl_ms / 1000.0))
                return result, metrics
            except asyncio.TimeoutError:
                metrics.timed_out = True
                self.watchdog_timeouts += 1
                logger.warning(
                    "Critical section TTL (%dms) exceeded for owner=%s pid=%s wid=%s; sending Escape cleanup",
                    ttl_ms,
                    owner,
                    pid,
                    window_id,
                )
                # Multi-layer modal cleanup: Escape x2 + Cmd+. on desktop, owner window,
                # and any active XPC Open/Save Panel Service window so sheets never stay stuck.
                for _ in range(2):
                    try:
                        if need_foreground:
                            await self.cua.call_tool(
                                "press_key",
                                {"scope": "desktop", "key": "escape", "post_action_wait": "none", "session": session},
                                timeout=1.5,
                            )
                        elif pid is not None and window_id is not None:
                            await self.cua.call_tool(
                                "press_key",
                                {"pid": pid, "window_id": window_id, "key": "escape", "post_action_wait": "none", "session": session},
                                timeout=1.5,
                            )
                        await asyncio.sleep(0.08)
                    except Exception:
                        pass
                if need_foreground:
                    try:
                        await self.cua.call_tool(
                            "hotkey",
                            {"scope": "desktop", "keys": ["cmd", "."], "post_action_wait": "none", "session": session},
                            timeout=1.5,
                        )
                    except Exception:
                        pass
                    # Also explicitly dismiss any lingering XPC Open and Save Panel Service window
                    try:
                        lw = await self.cua.call_tool("list_windows", {"session": session}, timeout=1.5)
                        for w in lw["structured"].get("windows", []):
                            app_name = str(w.get("app_name", ""))
                            if "Open and Save Panel Service" in app_name and w.get("pid") and w.get("window_id"):
                                await self.cua.call_tool(
                                    "hotkey",
                                    {
                                        "pid": int(w["pid"]),
                                        "window_id": int(w["window_id"]),
                                        "keys": ["cmd", "."],
                                        "post_action_wait": "none",
                                        "session": session,
                                    },
                                    timeout=1.5,
                                )
                                await self.cua.call_tool(
                                    "press_key",
                                    {
                                        "pid": int(w["pid"]),
                                        "window_id": int(w["window_id"]),
                                        "key": "escape",
                                        "post_action_wait": "none",
                                        "session": session,
                                    },
                                    timeout=1.5,
                                )
                    except Exception:
                        pass
                raise
        finally:
            # Always restore clipboard BEFORE releasing CLIPBOARD_LOCK
            if need_clipboard and restore_clipboard and clipboard_had_text and saved_clipboard_text is not None:
                try:
                    await self.cua.call_tool(
                        "clipboard_write",
                        {"text": saved_clipboard_text, "session": session},
                        timeout=2.0,
                    )
                    metrics.restored_clipboard = True
                except Exception as exc:
                    logger.warning("Clipboard restore failed: %s", exc)

            # Always restore prior frontmost app & cursor BEFORE releasing FOREGROUND_INPUT_LOCK
            if need_foreground and restore_frontmost and saved_frontmost and saved_frontmost.get("pid"):
                cur_front = get_frontmost_app()
                if cur_front.get("pid") != saved_frontmost.get("pid"):
                    try:
                        await self.cua.call_tool(
                            "bring_to_front",
                            {"pid": int(saved_frontmost["pid"]), "session": session},
                            timeout=2.0,
                        )
                        metrics.restored_frontmost = True
                    except Exception as exc:
                        logger.warning("Frontmost restore failed: %s", exc)
                else:
                    metrics.restored_frontmost = True
                if saved_cursor is not None:
                    cur_pos = get_cursor_position()
                    if abs(cur_pos[0] - saved_cursor[0]) > 8.0 or abs(cur_pos[1] - saved_cursor[1]) > 8.0:
                        try:
                            await self.cua.call_tool(
                                "move_cursor",
                                {
                                    "scope": "desktop",
                                    "x": round(saved_cursor[0]),
                                    "y": round(saved_cursor[1]),
                                    "delivery_mode": "foreground",
                                    "session": session,
                                },
                                timeout=1.5,
                            )
                        except Exception:
                            pass

            # Record full actual critical-section hold time (including snapshot + restore)
            if acquired:
                metrics.hold_ms = round((time.monotonic() - t_hold) * 1000.0, 1)

            # Release in reverse order
            for lock in reversed(acquired):
                lock.release()

    def stats(self) -> dict[str, Any]:
        return {
            "foreground_lock": {
                "locked": self.foreground_lock.is_locked,
                "holder": self.foreground_lock.holder,
                "queue_depth": self.foreground_lock.queue_depth,
                "total_acquisitions": self.foreground_lock.total_acquisitions,
                "avg_wait_ms": round(
                    self.foreground_lock.total_wait_ms / max(1, self.foreground_lock.total_acquisitions),
                    1,
                ),
                "avg_hold_ms": round(
                    self.foreground_lock.total_hold_ms / max(1, self.foreground_lock.total_acquisitions),
                    1,
                ),
            },
            "clipboard_lock": {
                "locked": self.clipboard_lock.is_locked,
                "holder": self.clipboard_lock.holder,
                "queue_depth": self.clipboard_lock.queue_depth,
                "total_acquisitions": self.clipboard_lock.total_acquisitions,
                "avg_wait_ms": round(
                    self.clipboard_lock.total_wait_ms / max(1, self.clipboard_lock.total_acquisitions),
                    1,
                ),
                "avg_hold_ms": round(
                    self.clipboard_lock.total_hold_ms / max(1, self.clipboard_lock.total_acquisitions),
                    1,
                ),
            },
            "app_locks_tracked": len(self._app_locks),
            "watchdog_timeouts": self.watchdog_timeouts,
            "human_defers_count": self.human_defers_count,
            "human_idle_ms": round(get_hid_idle_ms(), 1),
        }
