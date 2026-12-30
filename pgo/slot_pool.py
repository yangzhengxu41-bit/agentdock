"""Subsystem 1: Virtual Display Slot Pool (On-Demand + Pre-Provisioned modes).

Default mode (`on_demand=True`, Phase 2):
  - Idle Mac has ZERO virtual displays (`agent_display list` == 0).
  - Virtual display (1440x900) is created on demand inside `allocate()` under
    the dedicated long-lived infrastructure session (`pgo-infra-pool`).
  - Virtual display is removed immediately inside `release()` when the task ends.
  - Consecutive display create/remove operations are paced (`display_op_spacing_s`)
    to protect WindowServer / ColorSync.
  - Because macOS WindowServer shifts existing virtual displays horizontally
    whenever another display is added or removed, `refresh_geometry()` runs after
    every create/remove and updates every active slot's live `(x, y, width, height)`
    before releasing the pool lock so WindowFence never sees stale coordinates.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from pgo.cua_client import CuaDriverError, CuaMCPClient
from pgo.fixed_display import FixedSerialDisplayManager
from pgo.models import DisplayBounds, SlotInfo, SlotState

logger = logging.getLogger(__name__)


class SlotPoolError(RuntimeError):
    """Base error for Slot Pool operations."""


class SlotUnavailableError(SlotPoolError):
    """Raised when no IDLE virtual display slot is available."""


class SlotNotFoundError(SlotPoolError):
    """Raised when a requested slot_id does not exist."""


class VirtualDisplaySlotPool:
    """Manages virtual display slots (on-demand by default) and isolated task sessions."""

    def __init__(
        self,
        cua: CuaMCPClient,
        *,
        slot_count: int = 4,
        width: int = 1920,
        height: int = 1080,
        lock_resolution: bool = True,
        on_demand: bool = True,
        align_right_of_main: bool = True,
        infra_session: str | None = None,
        stagger_s: float = 1.2,
        display_op_spacing_s: float = 0.8,
        heartbeat_interval_s: float = 60.0,
        rebuild_cooldown_s: float = 30.0,
        min_valid_width: float = 1024.0,
        min_valid_height: float = 600.0,
        fixed_display: FixedSerialDisplayManager | None = None,
        on_slot_healed: Callable[[SlotInfo], Awaitable[None]] | None = None,
    ) -> None:
        self.cua = cua
        self.slot_count = slot_count
        self.width = width
        self.height = height
        self.lock_resolution = lock_resolution
        self.on_demand = on_demand
        self.align_right_of_main = align_right_of_main
        self.fixed_display = fixed_display
        self.display_backend = "fixed_serial" if fixed_display is not None else "cua"
        self.infra_session = infra_session or f"pgo-infra-pool-{int(time.time() * 1000) % 1000000}"
        self.stagger_s = stagger_s
        self.display_op_spacing_s = display_op_spacing_s
        self.heartbeat_interval_s = heartbeat_interval_s
        self.rebuild_cooldown_s = rebuild_cooldown_s
        self.min_valid_width = min_valid_width
        self.min_valid_height = min_valid_height
        self.on_slot_healed = on_slot_healed

        self._slots: dict[str, SlotInfo] = {}
        self._last_heal_attempt: dict[str, float] = {}
        self._consecutive_heals: dict[str, int] = {}
        self._lock = asyncio.Lock()
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._initialized = False
        self._heartbeat_count = 0
        self._last_heartbeat_ok_ts = 0.0
        self._last_geometry_sync_ts = 0.0
        self._last_display_op_ts = 0.0
        self._total_displays_created = 0
        self._total_displays_removed = 0

    @property
    def is_initialized(self) -> bool:
        return self._initialized

    @property
    def heartbeat_count(self) -> int:
        return self._heartbeat_count

    async def _pace_display_op(self) -> None:
        """Ensure minimum spacing between WindowServer display add/remove calls."""
        if self.display_op_spacing_s <= 0 or self._last_display_op_ts <= 0:
            return
        elapsed = time.monotonic() - self._last_display_op_ts
        if elapsed < self.display_op_spacing_s:
            await asyncio.sleep(self.display_op_spacing_s - elapsed)

    async def initialize(self) -> list[SlotInfo]:
        """Initialize infra session and slot descriptors (0 displays created when on_demand=True)."""
        async with self._lock:
            if self._initialized:
                return list(self._slots.values())

            if self.fixed_display is not None:
                await self.fixed_display.start()

            await self.cua.call_tool(
                "start_session",
                {"session": self.infra_session},
                raise_on_tool_error=True,
            )
            await self.cua.call_tool(
                "set_agent_cursor_enabled",
                {"enabled": False, "session": self.infra_session},
            )

            now = time.time()
            for idx in range(1, self.slot_count + 1):
                slot_id = f"slot-{idx}"
                display_name = f"PGO-Slot-{idx}"
                slot = SlotInfo(
                    slot_id=slot_id,
                    index=idx,
                    display_name=display_name,
                    state=SlotState.IDLE if self.on_demand else SlotState.PROVISIONING,
                    created_ts=now,
                )
                self._slots[slot_id] = slot
                if not self.on_demand:
                    await self._create_display_for_slot(slot)
                    if idx < self.slot_count and self.stagger_s > 0:
                        await asyncio.sleep(self.stagger_s)

            if not self.on_demand:
                await self._align_active_displays_right_locked()
                await self._refresh_geometry_locked(allow_heal=False)
                for slot in self._slots.values():
                    if slot.display_id is not None and slot.bounds is not None:
                        slot.state = SlotState.IDLE
                    else:
                        slot.state = SlotState.FAULTED
                        slot.last_error = "display missing after initial provisioning"

            self._initialized = True
            self._heartbeat_task = asyncio.create_task(
                self._heartbeat_loop(), name="pgo-slot-pool-heartbeat"
            )
            logger.info(
                "SlotPool initialized (backend=%s, on_demand=%s, default=%dx%d, lock_resolution=%s, align_right=%s, capacity=%d, active_displays=%d)",
                self.display_backend,
                self.on_demand,
                self.width,
                self.height,
                self.lock_resolution,
                self.align_right_of_main,
                self.slot_count,
                sum(1 for s in self._slots.values() if s.display_id is not None),
            )
            return list(self._slots.values())

    async def _align_active_displays_right_locked(self) -> bool:
        """Align all live slot displays horizontally to the right of main at y = main.y.

        Runs in a short fresh subprocess so CoreGraphics always reads the live WindowServer
        display table (without macOS headless-process RunLoop caching lag).
        """
        if not self.align_right_of_main or sys.platform != "darwin":
            return False
        ordered_ids = [
            str(s.display_id)
            for s in sorted(self._slots.values(), key=lambda x: x.index)
            if s.display_id is not None
        ]
        if not ordered_ids:
            return False
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "pgo.display_layout",
                *ordered_ids,
                cwd=str(Path(__file__).resolve().parent.parent),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            err_text = (stderr or b"").decode("utf-8", errors="replace").strip()
            if proc.returncode != 0:
                logger.warning(
                    "Display right-alignment helper exited rc=%s for %s: %s",
                    proc.returncode,
                    ordered_ids,
                    err_text,
                )
            elif err_text:
                logger.info("Display right-alignment helper (%s): %s", ordered_ids, err_text)
            moved = b"MOVED" in (stdout or b"")
            if moved:
                await asyncio.sleep(0.25)
            return moved
        except Exception as exc:
            logger.warning("Display right-alignment helper failed: %s", exc)
            return False

    async def _ensure_active_displays_aligned_right_locked(
        self,
        *,
        allow_heal: bool = False,
        max_attempts: int = 3,
        retry_delay_s: float = 0.35,
    ) -> None:
        """Align active virtual displays right of main and verify no active slot remains at negative X.

        macOS WindowServer may finish auto-placing a brand-new virtual display on the left (x < 0)
        shortly after `agent_display create` returns; retrying with a short settle delay ensures
        the caller never receives negative-X bounds.
        """
        if not self.align_right_of_main or sys.platform != "darwin":
            await self._refresh_geometry_locked(allow_heal=allow_heal)
            return

        attempts = max(1, int(max_attempts))
        for attempt in range(1, attempts + 1):
            await self._align_active_displays_right_locked()
            await self._refresh_geometry_locked(allow_heal=allow_heal if attempt == 1 else False)
            misplaced = [
                (s.slot_id, s.display_id, s.bounds.x, s.bounds.y)
                for s in self._slots.values()
                if s.display_id is not None and s.bounds is not None and s.bounds.x < 0
            ]
            if not misplaced:
                return
            if attempt < attempts:
                logger.warning(
                    "Active virtual display(s) still at negative X after alignment attempt %d/%d: %s; retrying in %.2fs",
                    attempt,
                    attempts,
                    misplaced,
                    retry_delay_s,
                )
                if retry_delay_s > 0:
                    await asyncio.sleep(retry_delay_s)
            else:
                logger.warning(
                    "Active virtual display(s) remained at negative X after %d alignment attempts: %s",
                    attempts,
                    misplaced,
                )

    async def _create_display_for_slot(
        self, slot: SlotInfo, *, width: int | None = None, height: int | None = None
    ) -> None:
        if self.lock_resolution:
            req_w = int(self.width)
            req_h = int(self.height)
            if (width is not None and int(width) != req_w) or (height is not None and int(height) != req_h):
                logger.info(
                    "Ignoring caller display size %sx%s for %s; resolution is locked to %dx%d",
                    width,
                    height,
                    slot.slot_id,
                    req_w,
                    req_h,
                )
        else:
            req_w = int(width or self.width)
            req_h = int(height or self.height)
        await self._pace_display_op()
        if self.fixed_display is not None:
            sc = await self.fixed_display.create_display(
                slot_index=slot.index,
                name=slot.display_name,
                width=req_w,
                height=req_h,
            )
        else:
            res = await self.cua.call_tool(
                "agent_display",
                {
                    "action": "create",
                    "name": slot.display_name,
                    "width": req_w,
                    "height": req_h,
                    "session": self.infra_session,
                },
                raise_on_tool_error=True,
            )
            sc = res["structured"]
        self._last_display_op_ts = time.monotonic()
        self._total_displays_created += 1

        did = sc.get("display_id")
        if did is None:
            raise SlotPoolError(f"display create returned no display_id: {sc}")
        slot.display_id = int(did)
        slot.display_uuid = str(sc["uuid"]) if sc.get("uuid") else None
        slot.bounds = DisplayBounds(
            x=float(sc.get("x", 0.0)),
            y=float(sc.get("y", 0.0)),
            width=float(sc.get("width", req_w)),
            height=float(sc.get("height", req_h)),
        )
        slot.last_heartbeat_ts = time.time()
        slot.last_error = None

    async def _remove_display_for_slot(self, slot: SlotInfo) -> None:
        if slot.display_id is None:
            return
        await self._pace_display_op()
        did = slot.display_id
        try:
            if self.fixed_display is not None:
                await self.fixed_display.remove_display(did)
            else:
                await self.cua.call_tool(
                    "agent_display",
                    {
                        "action": "remove",
                        "display_id": did,
                        "session": self.infra_session,
                    },
                )
            self._total_displays_removed += 1
        except Exception as exc:
            logger.warning("Failed removing display %s for %s: %s", did, slot.slot_id, exc)
        finally:
            self._last_display_op_ts = time.monotonic()
            slot.display_id = None
            slot.bounds = None

    async def refresh_geometry(self, *, allow_heal: bool = True) -> list[SlotInfo]:
        """Query live display bounds from the active display backend and heal missing active slots."""
        async with self._lock:
            return await self._refresh_geometry_locked(allow_heal=allow_heal)

    async def _refresh_geometry_locked(self, *, allow_heal: bool) -> list[SlotInfo]:
        if self.fixed_display is not None:
            raw_displays = await self.fixed_display.list_displays()
        else:
            res = await self.cua.call_tool(
                "agent_display",
                {"action": "list", "session": self.infra_session},
                raise_on_tool_error=True,
            )
            raw_displays = res["structured"].get("displays", [])
        live_by_id: dict[int, DisplayBounds] = {}
        for item in raw_displays:
            if not isinstance(item, dict) or item.get("display_id") is None:
                continue
            live_by_id[int(item["display_id"])] = DisplayBounds(
                x=float(item.get("x", 0.0)),
                y=float(item.get("y", 0.0)),
                width=float(item.get("width", 0.0)),
                height=float(item.get("height", 0.0)),
            )

        now = time.time()
        self._last_geometry_sync_ts = now
        healed_slots: list[SlotInfo] = []

        for slot in self._slots.values():
            # In on_demand mode, IDLE slots legitimately have display_id=None
            if self.on_demand and slot.display_id is None and slot.state == SlotState.IDLE:
                slot.last_heartbeat_ts = now
                continue

            live = live_by_id.get(slot.display_id) if slot.display_id is not None else None
            missing = live is None or live.width <= 0 or live.height <= 0
            if not missing and live is not None:
                # Note: macOS 27.0 may switch virtual displays to an 800x500 logical mode
                # under display-manager scaling; NEVER tear down a live display mid-task
                # (destroying it dumps windows to the primary screen). Sync live bounds instead.
                if live.width < self.min_valid_width or live.height < self.min_valid_height:
                    if slot.bounds is None or slot.bounds.width != live.width or slot.bounds.height != live.height:
                        logger.info(
                            "Slot %s display %s scaled to %sx%s; syncing live bounds without teardown",
                            slot.slot_id,
                            slot.display_id,
                            live.width,
                            live.height,
                        )
                slot.bounds = live
                slot.last_heartbeat_ts = now
                self._consecutive_heals[slot.slot_id] = 0
                if slot.state == SlotState.FAULTED:
                    slot.state = SlotState.BOUND if slot.task_id else SlotState.IDLE
                    slot.last_error = None
                continue

            # Active display genuinely disappeared from WindowServer
            reason = f"display {slot.display_id} missing"
            logger.warning("Slot %s fault detected: %s", slot.slot_id, reason)
            slot.last_error = reason
            prev_state = slot.state
            slot.state = SlotState.FAULTED

            # Only heal displays belonging to actively BOUND slots (never thrash IDLE slots),
            # with exponential backoff and a max consecutive cap to protect WindowServer.
            consec = self._consecutive_heals.get(slot.slot_id, 0)
            effective_cooldown = min(300.0, self.rebuild_cooldown_s * (2 ** consec))
            if allow_heal and slot.task_id is not None and consec < 3:
                last_try = self._last_heal_attempt.get(slot.slot_id, 0.0)
                if now - last_try >= effective_cooldown:
                    self._last_heal_attempt[slot.slot_id] = now
                    self._consecutive_heals[slot.slot_id] = consec + 1
                    try:
                        if slot.display_id is not None and live is not None:
                            await self._remove_display_for_slot(slot)
                        await self._create_display_for_slot(slot)
                        slot.heal_count += 1
                        slot.state = SlotState.BOUND if slot.task_id else SlotState.IDLE
                        healed_slots.append(slot)
                        logger.info(
                            "Slot %s healed (new display_id=%s, heal_count=%d, prev=%s)",
                            slot.slot_id,
                            slot.display_id,
                            slot.heal_count,
                            prev_state,
                        )
                    except Exception as exc:
                        slot.last_error = f"heal failed: {exc}"
                        logger.exception("Failed to heal %s: %s", slot.slot_id, exc)

        if healed_slots:
            await self._ensure_active_displays_aligned_right_locked(allow_heal=False)
            if self.on_slot_healed is not None:
                for slot in healed_slots:
                    asyncio.create_task(self.on_slot_healed(slot.model_copy(deep=True)))

        return [s.model_copy(deep=True) for s in self._slots.values()]

    async def _heartbeat_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self.heartbeat_interval_s)
                try:
                    await self.refresh_geometry(allow_heal=True)
                    self._heartbeat_count += 1
                    self._last_heartbeat_ok_ts = time.time()
                except Exception as exc:
                    logger.warning("SlotPool heartbeat failed: %s", exc)
        except asyncio.CancelledError:
            raise

    async def allocate(
        self,
        task_id: str,
        *,
        owner: str | None = None,
        priority: int = 0,
        preferred_slot_id: str | None = None,
        width: int | None = None,
        height: int | None = None,
        keep_alive: bool = False,
        idle_timeout_s: float | None = None,
        close_apps_on_reclaim: bool = False,
    ) -> SlotInfo:
        """Allocate an IDLE slot, creating its virtual display on demand when enabled."""
        async with self._lock:
            if not self._initialized:
                raise SlotPoolError("SlotPool is not initialized")

            now = time.time()
            for existing in self._slots.values():
                if existing.task_id == task_id and existing.state == SlotState.BOUND:
                    existing.last_activity_ts = now
                    if keep_alive:
                        existing.keep_alive = True
                    if idle_timeout_s is not None:
                        existing.idle_timeout_s = idle_timeout_s
                    return existing.model_copy(deep=True)

            chosen: SlotInfo | None = None
            if preferred_slot_id:
                cand = self._slots.get(preferred_slot_id)
                if cand is None:
                    raise SlotNotFoundError(f"Unknown slot_id: {preferred_slot_id}")
                if cand.state == SlotState.IDLE:
                    chosen = cand

            if chosen is None:
                for cand in sorted(self._slots.values(), key=lambda s: s.index):
                    if cand.state == SlotState.IDLE:
                        chosen = cand
                        break

            if chosen is None:
                raise SlotUnavailableError("All virtual display slots are busy or faulted")

            if self.on_demand and chosen.display_id is None:
                chosen.state = SlotState.PROVISIONING
                try:
                    await self._create_display_for_slot(chosen, width=width, height=height)
                    # Arrange all active displays strictly right of main at y=0 (no negative X/Y)
                    # and reconcile live coordinates for ALL active displays with retry verification.
                    await self._ensure_active_displays_aligned_right_locked(allow_heal=False)
                except Exception as exc:
                    chosen.state = SlotState.IDLE
                    chosen.display_id = None
                    chosen.bounds = None
                    chosen.last_error = f"on-demand create failed: {exc}"
                    raise
            else:
                await self._align_active_displays_right_locked()
                await self._refresh_geometry_locked(allow_heal=True)

            if chosen.display_id is None or chosen.bounds is None:
                raise SlotUnavailableError(f"Chosen slot {chosen.slot_id} has no live display")

            safe_task = "".join(c if c.isalnum() or c in "-_" else "_" for c in task_id)[:40]
            task_session = f"pgo-{chosen.slot_id}-{safe_task}-{int(time.time() * 1000) % 100000}"

            await self.cua.call_tool(
                "start_session",
                {"session": task_session},
                raise_on_tool_error=True,
            )
            await self.cua.call_tool(
                "set_agent_cursor_enabled",
                {"enabled": False, "session": task_session},
            )

            chosen.state = SlotState.BOUND
            chosen.task_id = task_id
            chosen.owner = owner
            chosen.app_name = None
            chosen.task_session = task_session
            chosen.priority = priority
            chosen.bound_pids = []
            chosen.bound_windows = {}
            chosen.keep_alive = bool(keep_alive)
            chosen.idle_timeout_s = idle_timeout_s
            chosen.close_apps_on_reclaim = bool(close_apps_on_reclaim)
            chosen.last_activity_ts = now
            chosen.empty_since_ts = None
            return chosen.model_copy(deep=True)

    async def release(self, slot_id: str) -> SlotInfo:
        """Release a bound slot back to IDLE; removes its virtual display immediately when on_demand=True."""
        async with self._lock:
            slot = self._slots.get(slot_id)
            if slot is None:
                raise SlotNotFoundError(f"Unknown slot_id: {slot_id}")

            slot.state = SlotState.DRAINING
            old_session = slot.task_session
            slot.task_id = None
            slot.task_session = None
            slot.priority = 0
            slot.bound_pids = []
            slot.bound_windows = {}
            slot.keep_alive = False
            slot.owner = None
            slot.app_name = None
            slot.idle_timeout_s = None
            slot.close_apps_on_reclaim = False
            slot.last_activity_ts = 0.0
            slot.empty_since_ts = None

            if old_session:
                try:
                    await self.cua.call_tool("end_session", {"session": old_session})
                except CuaDriverError as exc:
                    logger.warning("end_session(%s) warning: %s", old_session, exc)

            if self.on_demand and slot.display_id is not None:
                await self._remove_display_for_slot(slot)
                slot.state = SlotState.IDLE
                # Keep remaining active displays compact & right-aligned at y=0
                has_others = any(s.display_id is not None for s in self._slots.values())
                if has_others:
                    await self._align_active_displays_right_locked()
                    await self._refresh_geometry_locked(allow_heal=False)
            else:
                slot.state = (
                    SlotState.IDLE
                    if slot.display_id is not None and slot.bounds is not None
                    else SlotState.FAULTED
                )
            return slot.model_copy(deep=True)

    async def register_binding(
        self, slot_id: str, pid: int, window_id: int | None = None, *, app_name: str | None = None
    ) -> SlotInfo:
        async with self._lock:
            slot = self._slots.get(slot_id)
            if slot is None:
                raise SlotNotFoundError(f"Unknown slot_id: {slot_id}")
            # Prevent double-ownership of the same window_id across two slots
            if window_id is not None:
                for other in self._slots.values():
                    if other.slot_id == slot_id:
                        continue
                    ow = other.bound_windows.get(pid)
                    if ow and window_id in ow:
                        ow.remove(window_id)
                        if not ow:
                            other.bound_windows.pop(pid, None)
                            if pid in other.bound_pids:
                                other.bound_pids.remove(pid)
            if pid not in slot.bound_pids:
                slot.bound_pids.append(pid)
            if window_id is not None:
                wins = slot.bound_windows.setdefault(pid, [])
                if window_id not in wins:
                    wins.append(window_id)
            if app_name:
                slot.app_name = str(app_name).strip()
            slot.last_activity_ts = time.time()
            slot.empty_since_ts = None
            return slot.model_copy(deep=True)

    def touch_activity(self, slot_id: str) -> SlotInfo:
        """Record real task activity on `slot_id` (resets idle-reclaim timer)."""
        slot = self._slots.get(slot_id)
        if slot is None:
            raise SlotNotFoundError(f"Unknown slot_id: {slot_id}")
        slot.last_activity_ts = time.time()
        return slot.model_copy(deep=True)

    async def update_lease_policy(
        self,
        slot_id: str,
        *,
        keep_alive: bool | None = None,
        idle_timeout_s: float | None = None,
        close_apps_on_reclaim: bool | None = None,
    ) -> SlotInfo:
        """Update per-slot auto-reclaim policy and refresh activity timestamp."""
        async with self._lock:
            slot = self._slots.get(slot_id)
            if slot is None:
                raise SlotNotFoundError(f"Unknown slot_id: {slot_id}")
            if keep_alive is not None:
                slot.keep_alive = bool(keep_alive)
            if idle_timeout_s is not None:
                slot.idle_timeout_s = max(0.0, float(idle_timeout_s))
            if close_apps_on_reclaim is not None:
                slot.close_apps_on_reclaim = bool(close_apps_on_reclaim)
            slot.last_activity_ts = time.time()
            return slot.model_copy(deep=True)

    async def prune_dead_pids(self, slot_id: str, dead_pids: set[int]) -> SlotInfo:
        """Remove exited PIDs and their stale window_ids from `slot_id`."""
        async with self._lock:
            slot = self._slots.get(slot_id)
            if slot is None:
                raise SlotNotFoundError(f"Unknown slot_id: {slot_id}")
            if dead_pids:
                slot.bound_pids = [p for p in slot.bound_pids if p not in dead_pids]
                for p in dead_pids:
                    slot.bound_windows.pop(p, None)
            return slot.model_copy(deep=True)

    async def sync_pid_windows(
        self, slot_id: str, pid: int, live_wids: list[int]
    ) -> SlotInfo:
        """Replace `slot.bound_windows[pid]` with the ordered list of live window_ids."""
        async with self._lock:
            slot = self._slots.get(slot_id)
            if slot is None:
                raise SlotNotFoundError(f"Unknown slot_id: {slot_id}")
            cleaned = [int(w) for w in live_wids if w]
            if cleaned:
                if pid not in slot.bound_pids:
                    slot.bound_pids.append(pid)
                slot.bound_windows[pid] = cleaned
            else:
                slot.bound_windows.pop(pid, None)
            return slot.model_copy(deep=True)

    async def set_empty_since(self, slot_id: str, ts: float | None) -> None:
        async with self._lock:
            slot = self._slots.get(slot_id)
            if slot is not None:
                slot.empty_since_ts = ts

    async def replace_window_binding(
        self,
        slot_id: str,
        *,
        old_pid: int,
        old_window_id: int,
        new_pid: int,
        new_window_id: int,
    ) -> SlotInfo:
        """Atomically swap a stale window binding for a freshly rebound window."""
        async with self._lock:
            slot = self._slots.get(slot_id)
            if slot is None:
                raise SlotNotFoundError(f"Unknown slot_id: {slot_id}")
            old_wins = slot.bound_windows.get(old_pid)
            if old_wins and old_window_id in old_wins:
                old_wins.remove(old_window_id)
                if not old_wins:
                    slot.bound_windows.pop(old_pid, None)
                    if old_pid != new_pid and old_pid in slot.bound_pids:
                        slot.bound_pids.remove(old_pid)
            if new_pid not in slot.bound_pids:
                slot.bound_pids.append(new_pid)
            new_wins = slot.bound_windows.setdefault(new_pid, [])
            if new_window_id not in new_wins:
                new_wins.append(new_window_id)
            return slot.model_copy(deep=True)

    async def set_slot_state(
        self, slot_id: str, new_state: SlotState, *, last_error: str | None = None
    ) -> SlotInfo:
        """Transition a slot's state safely under the pool lock (used by Tier 3 Takeover)."""
        async with self._lock:
            slot = self._slots.get(slot_id)
            if slot is None:
                raise SlotNotFoundError(f"Unknown slot_id: {slot_id}")
            slot.state = new_state
            if last_error is not None:
                slot.last_error = last_error
            elif new_state == SlotState.BOUND:
                slot.last_error = None
            return slot.model_copy(deep=True)

    def get_slot(self, slot_id: str) -> SlotInfo:
        slot = self._slots.get(slot_id)
        if slot is None:
            raise SlotNotFoundError(f"Unknown slot_id: {slot_id}")
        return slot.model_copy(deep=True)

    def list_slots(self) -> list[SlotInfo]:
        return [s.model_copy(deep=True) for s in sorted(self._slots.values(), key=lambda s: s.index)]

    def find_slot_by_pid(self, pid: int) -> SlotInfo | None:
        for slot in self._slots.values():
            if pid in slot.bound_pids:
                return slot.model_copy(deep=True)
        return None

    def stats(self) -> dict[str, Any]:
        return {
            "initialized": self._initialized,
            "display_backend": self.display_backend,
            "on_demand": self.on_demand,
            "default_resolution": f"{self.width}x{self.height}",
            "lock_resolution": self.lock_resolution,
            "infra_session": self.infra_session,
            "slot_count": len(self._slots),
            "active_displays_count": sum(1 for s in self._slots.values() if s.display_id is not None),
            "idle_count": sum(1 for s in self._slots.values() if s.state == SlotState.IDLE),
            "bound_count": sum(1 for s in self._slots.values() if s.state == SlotState.BOUND),
            "waiting_human_count": sum(1 for s in self._slots.values() if s.state == SlotState.WAITING_HUMAN),
            "faulted_count": sum(1 for s in self._slots.values() if s.state == SlotState.FAULTED),
            "total_displays_created": self._total_displays_created,
            "total_displays_removed": self._total_displays_removed,
            "heartbeat_count": self._heartbeat_count,
            "last_heartbeat_ok_ts": self._last_heartbeat_ok_ts,
            "last_geometry_sync_ts": self._last_geometry_sync_ts,
            "slots": [s.model_dump() for s in self.list_slots()],
        }

    async def shutdown(self) -> None:
        """Stop heartbeat, end active task sessions, and cleanly remove any remaining displays."""
        if self._heartbeat_task and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except asyncio.CancelledError:
                pass
        self._heartbeat_task = None

        async with self._lock:
            for slot in list(self._slots.values()):
                if slot.task_session:
                    try:
                        await self.cua.call_tool("end_session", {"session": slot.task_session})
                    except Exception:
                        pass
                if slot.display_id is not None:
                    await self._remove_display_for_slot(slot)
            if self.fixed_display is not None:
                await self.fixed_display.close()
            try:
                await self.cua.call_tool("end_session", {"session": self.infra_session})
            except Exception:
                pass
            self._slots.clear()
            self._initialized = False
