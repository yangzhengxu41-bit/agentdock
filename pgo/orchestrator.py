"""Top-level Parallel GUI Orchestrator (PGO) facade wiring all subsystems."""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from pgo.alerts import AlertDispatcher
from pgo.cua_client import CuaDriverError, CuaMCPClient
from pgo.fixed_display import FixedSerialDisplayManager
from pgo.license import LicenseManager
from pgo.lock_manager import GlobalLeaseManager
from pgo.policy import LeasePolicyEngine
from pgo.models import (
    ActRequest,
    AllocateSlotRequest,
    BindAppRequest,
    CriticalTxRequest,
    EscalateSlotRequest,
    ObserveRequest,
    ReleaseSlotRequest,
    ResolveTakeoverRequest,
    SlotInfo,
    SlotKeepAliveRequest,
    SlotState,
    TakeoverTicket,
)
from pgo.router import TieredInputRouter
from pgo.slot_pool import VirtualDisplaySlotPool
from pgo.takeover import TakeoverManager
from pgo.telemetry import TelemetryCollector
from pgo.window_fence import WindowFence

logger = logging.getLogger(__name__)

DEFAULT_PROTECTED_CLOSE_APPS: frozenset[str] = frozenset(
    {
        "google chrome",
        "chrome",
        "safari",
        "arc",
        "firefox",
        "wechat",
        "weixin",
        "微信",
        "finder",
        "访达",
        "photos",
        "照片",
        "chatgpt",
        "antigravity",
        "cursor",
        "visual studio code",
        "code",
        "terminal",
        "iterm2",
        "notes",
        "备忘录",
        "mail",
        "messages",
        "信息",
        "rustdesk",
    }
)


class SlotWaitingHumanError(RuntimeError):
    """Raised when an operation is attempted on a slot currently in Tier 3 WAITING_HUMAN."""


class ThumbnailUnavailableError(RuntimeError):
    """Raised when a live thumbnail cannot be captured right now and no cached frame exists."""


def _default_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


class ParallelGUIOrchestrator:
    """Coordinates SlotPool, WindowFence, GlobalLeaseManager, TieredInputRouter, Takeover, Telemetry."""

    def __init__(
        self,
        *,
        slot_count: int = 4,
        width: int = 1920,
        height: int = 1080,
        lock_resolution: bool = True,
        display_backend: str = "cua",
        fixed_display: FixedSerialDisplayManager | None = None,
        on_demand: bool = True,
        stagger_s: float = 1.2,
        display_op_spacing_s: float = 0.8,
        heartbeat_interval_s: float = 60.0,
        patrol_interval_s: float = 0.5,
        human_idle_threshold_ms: float = 800.0,
        max_human_defer_ms: float = 3000.0,
        circuit_breaker_threshold: int = 2,
        takeover_webhook_url: str | None = None,
        cua_socket_path: str | None = None,
        thumbnail_cache_ttl_s: float = 4.0,
        thumbnail_timeout_s: float = 8.0,
        reaper_interval_s: float = 30.0,
        default_idle_timeout_s: float = 1800.0,
        unbound_timeout_s: float = 300.0,
        dead_pid_grace_s: float = 120.0,
        empty_display_grace_s: float = 180.0,
        protected_close_apps: set[str] | frozenset[str] | None = None,
        pid_alive_fn: Callable[[int], bool] | None = None,
    ) -> None:
        self.cua = CuaMCPClient(socket_path=cua_socket_path)
        resolved_fixed_display: FixedSerialDisplayManager | None = fixed_display
        if resolved_fixed_display is None and display_backend == "fixed_serial":
            cand = FixedSerialDisplayManager()
            if cand.is_available:
                resolved_fixed_display = cand
            else:
                logger.warning(
                    "Requested display_backend=fixed_serial but helper missing at %s; falling back to cua",
                    cand.helper_path,
                )
        self.slot_pool = VirtualDisplaySlotPool(
            self.cua,
            slot_count=slot_count,
            width=width,
            height=height,
            lock_resolution=lock_resolution,
            on_demand=on_demand,
            stagger_s=stagger_s,
            display_op_spacing_s=display_op_spacing_s,
            heartbeat_interval_s=heartbeat_interval_s,
            fixed_display=resolved_fixed_display,
            on_slot_healed=self._handle_slot_healed,
        )
        self.lease_manager = GlobalLeaseManager(
            self.cua,
            default_human_idle_threshold_ms=human_idle_threshold_ms,
            default_max_human_defer_ms=max_human_defer_ms,
        )
        self.window_fence = WindowFence(
            self.cua,
            self.slot_pool,
            patrol_interval_s=patrol_interval_s,
            pause_predicate=lambda: self.lease_manager.foreground_lock.is_locked,
        )
        self.router = TieredInputRouter(
            self.cua,
            self.slot_pool,
            self.window_fence,
            self.lease_manager,
        )
        self.takeover = TakeoverManager(
            self.cua,
            self.slot_pool,
            circuit_breaker_threshold=circuit_breaker_threshold,
            webhook_url=takeover_webhook_url,
        )
        self.telemetry = TelemetryCollector()
        self.license = LicenseManager()
        self.alerts = AlertDispatcher()
        self.policy = LeasePolicyEngine(
            allow_agent_keep_alive=os.environ.get("PGO_ALLOW_AGENT_KEEP_ALIVE", "0").lower() in ("1", "true", "yes")
        )
        self._thumb_cache: dict[str, tuple[float, bytes]] = {}
        self._thumb_locks: dict[str, asyncio.Lock] = {}
        self._thumb_cache_ttl_s = max(0.5, float(thumbnail_cache_ttl_s))
        self._thumb_timeout_s = max(1.0, float(thumbnail_timeout_s))
        self._active_slot_ops: dict[str, int] = {}

        # Auto-reclaim (idle / dead-PID / empty-display reaper)
        self.reaper_interval_s = max(0.0, float(reaper_interval_s))
        self.default_idle_timeout_s = max(0.0, float(default_idle_timeout_s))
        self.unbound_timeout_s = max(0.0, float(unbound_timeout_s))
        self.dead_pid_grace_s = max(0.0, float(dead_pid_grace_s))
        self.empty_display_grace_s = max(0.0, float(empty_display_grace_s))
        self.protected_close_apps: frozenset[str] = (
            frozenset(a.strip().lower() for a in protected_close_apps if a.strip())
            if protected_close_apps is not None
            else DEFAULT_PROTECTED_CLOSE_APPS
        )
        self._pid_alive = pid_alive_fn or _default_pid_alive
        self._reaper_task: asyncio.Task[None] | None = None
        self._slots_ever_bound: set[str] = set()
        self._reclaimed_count = 0
        self._recent_reclaims: list[dict[str, Any]] = []
        self._started = False

    @contextmanager
    def _track_slot_op(self, slot_id: str) -> Iterator[None]:
        self._active_slot_ops[slot_id] = self._active_slot_ops.get(slot_id, 0) + 1
        try:
            yield
        finally:
            rem = self._active_slot_ops.get(slot_id, 1) - 1
            if rem <= 0:
                self._active_slot_ops.pop(slot_id, None)
            else:
                self._active_slot_ops[slot_id] = rem

    async def start(self) -> dict[str, Any]:
        if self._started:
            return self.health()
        await self.cua.start()
        await self.slot_pool.initialize()
        self.window_fence.start()
        if self.reaper_interval_s > 0 and (self._reaper_task is None or self._reaper_task.done()):
            self._reaper_task = asyncio.create_task(
                self._reaper_loop(), name="pgo-slot-auto-reaper"
            )
        self._started = True
        return self.health()

    async def stop(self) -> None:
        self._started = False
        if self._reaper_task and not self._reaper_task.done():
            self._reaper_task.cancel()
            try:
                await self._reaper_task
            except asyncio.CancelledError:
                pass
        self._reaper_task = None
        await self.window_fence.stop()
        await self.slot_pool.shutdown()
        await self.cua.close()

    async def _handle_slot_healed(self, slot: SlotInfo) -> None:
        logger.info("Re-fencing windows for healed slot %s", slot.slot_id)
        await self.window_fence.enforce_slot_now(slot.slot_id)

    def _assert_not_waiting_human(self, slot_id: str) -> None:
        slot = self.slot_pool.get_slot(slot_id)
        if slot.state == SlotState.WAITING_HUMAN:
            raise SlotWaitingHumanError(f"Slot {slot_id} is WAITING_HUMAN; resolve takeover before acting")

    async def allocate_slot(
        self, req: AllocateSlotRequest, *, human_override: bool = False
    ) -> SlotInfo:
        eff_keep_alive, _downgraded = self.policy.resolve_allocate_keep_alive(
            req.task_id, req.keep_alive, human_override=human_override
        )
        eff_idle_timeout = self.policy.resolve_idle_timeout(
            req.idle_timeout_s,
            task_id=req.task_id,
            default_timeout_s=self.default_idle_timeout_s,
            human_override=human_override,
        )
        slot = await self.slot_pool.allocate(
            req.task_id,
            owner=req.owner,
            priority=req.priority,
            preferred_slot_id=req.preferred_slot_id,
            width=req.width,
            height=req.height,
            keep_alive=eff_keep_alive,
            idle_timeout_s=eff_idle_timeout,
            close_apps_on_reclaim=req.close_apps_on_reclaim,
        )
        self._slots_ever_bound.discard(slot.slot_id)
        return slot

    async def _close_or_protect_bound_pid(self, slot: SlotInfo, pid: int) -> None:
        """Close a bound app on release unless it is protected or has windows outside this slot.

        - Shared PID across multiple PGO slots -> skip completely.
        - Has visible layer-0 windows outside this slot (e.g., user's primary display) -> skip Cmd+Q & Cmd+H.
        - Protected everyday app (Chrome, Photos, ChatGPT, WeChat, Finder, etc.) with no external windows ->
          never Cmd+Q; send Cmd+H to hide cleanly so it stays alive without popping onto Display 1.
        - Dedicated one-off utility app with only this slot's windows -> Cmd+Q as requested.
        """
        if not slot.task_session or self.window_fence.is_shared_pid(pid):
            return

        bound_wids = set(slot.bound_windows.get(pid, []))
        app_names: set[str] = set()
        has_external_window = False
        try:
            res = await self.cua.call_tool(
                "list_windows", {"pid": pid, "session": slot.task_session}
            )
            windows = res["structured"].get("windows", []) if isinstance(res.get("structured"), dict) else []
            for w in windows:
                if not isinstance(w, dict):
                    continue
                aname = str(w.get("app_name") or "").strip().lower()
                if aname:
                    app_names.add(aname)
                if int(w.get("layer", 0) or 0) != 0:
                    continue
                wid = w.get("window_id")
                is_on_screen = w.get("is_on_screen", True)
                if wid is not None and is_on_screen and int(wid) not in bound_wids:
                    has_external_window = True
        except Exception as exc:
            logger.debug("list_windows before close_apps failed for pid=%s: %s", pid, exc)

        is_protected_app = any(
            (name in self.protected_close_apps)
            for name in app_names
        )

        if has_external_window:
            logger.info(
                "Skipping Cmd+Q/Cmd+H for pid=%s (%s) on %s release: app has windows outside this slot",
                pid,
                sorted(app_names) or "unknown",
                slot.slot_id,
            )
            return

        if is_protected_app:
            logger.info(
                "Protected app pid=%s (%s) on %s release: hiding (Cmd+H) instead of quitting (Cmd+Q)",
                pid,
                sorted(app_names),
                slot.slot_id,
            )
            try:
                await self.cua.call_tool(
                    "hotkey", {"pid": pid, "keys": ["cmd", "h"], "session": slot.task_session}
                )
            except Exception:
                pass
            return

        try:
            await self.cua.call_tool(
                "hotkey", {"pid": pid, "keys": ["cmd", "q"], "session": slot.task_session}
            )
        except Exception:
            pass

    async def release_slot(self, req: ReleaseSlotRequest) -> SlotInfo:
        slot = self.slot_pool.get_slot(req.slot_id)
        if req.close_apps and slot.task_session:
            for pid in list(slot.bound_pids):
                await self._close_or_protect_bound_pid(slot, pid)
        self.window_fence.set_slot_peeked(req.slot_id, False)
        self.window_fence.clear_slot_bindings(req.slot_id)
        self.takeover.record_success(req.slot_id)
        self._thumb_cache.pop(req.slot_id, None)
        self._slots_ever_bound.discard(req.slot_id)
        return await self.slot_pool.release(req.slot_id)

    async def heartbeat_slot(self, slot_id: str) -> SlotInfo:
        """Refresh a bound slot's activity timestamp without sending GUI events."""
        return self.slot_pool.touch_activity(slot_id)

    async def update_slot_keep_alive(
        self, slot_id: str, req: SlotKeepAliveRequest, *, human_override: bool = False
    ) -> SlotInfo:
        cur = self.slot_pool.get_slot(slot_id)
        desired_ka = req.keep_alive
        if desired_ka is True and not self.policy.can_set_keep_alive(
            cur.task_id, True, human_override=human_override
        ):
            raise PermissionError(
                f"Agent is not permitted to pin keep_alive=True for task {cur.task_id!r}; pin from AgentDock Pro UI or add to policy.json"
            )
        eff_idle_timeout = self.policy.resolve_idle_timeout(
            req.idle_timeout_s,
            task_id=cur.task_id,
            default_timeout_s=self.default_idle_timeout_s,
            human_override=human_override,
        )
        return await self.slot_pool.update_lease_policy(
            slot_id,
            keep_alive=desired_ka,
            idle_timeout_s=eff_idle_timeout,
            close_apps_on_reclaim=req.close_apps_on_reclaim,
        )

    async def bind_app(self, req: BindAppRequest) -> dict[str, Any]:
        self._assert_not_waiting_human(req.slot_id)
        with self._track_slot_op(req.slot_id):
            res = await self.window_fence.bind_app(
                req.slot_id,
                bundle_id=req.bundle_id,
                name=req.name,
                pid=req.pid,
                additional_arguments=req.additional_arguments,
                creates_new_application_instance=req.creates_new_application_instance,
                window_width=req.window_width,
                window_height=req.window_height,
                wait_window_timeout_s=req.wait_window_timeout_s,
            )
        self._slots_ever_bound.add(req.slot_id)
        self.slot_pool.touch_activity(req.slot_id)
        return res

    async def observe(self, req: ObserveRequest) -> dict[str, Any]:
        t0 = time.monotonic()
        self.slot_pool.touch_activity(req.slot_id)
        with self._track_slot_op(req.slot_id):
            res = await self.router.observe(req)
        dt_ms = (time.monotonic() - t0) * 1000.0
        self.telemetry.record(
            slot_id=req.slot_id,
            op="observe",
            tier="T0",
            ok=bool(res.get("ok")),
            latency_ms=dt_ms,
        )
        return res

    async def act(self, req: ActRequest) -> dict[str, Any]:
        self._assert_not_waiting_human(req.slot_id)
        self.slot_pool.touch_activity(req.slot_id)
        t0 = time.monotonic()
        try:
            with self._track_slot_op(req.slot_id):
                res = await self.router.dispatch_action(req)
        except TimeoutError:
            dt_ms = (time.monotonic() - t0) * 1000.0
            self.telemetry.record(
                slot_id=req.slot_id,
                op=f"act:{req.intent}",
                tier="T2",
                ok=False,
                latency_ms=dt_ms,
                detail="timeout",
            )
            await self.takeover.record_failure(
                req.slot_id,
                reason=f"act_{req.intent}_timeout",
                pid=req.pid,
                window_id=req.window_id,
            )
            raise

        dt_ms = (time.monotonic() - t0) * 1000.0
        tier = str(res.get("tier_used", "T1"))
        ok = bool(res.get("ok"))
        metrics = res.get("metrics") or {}
        lock_kind = "clipboard" if res.get("tx_type") == "clipboard_paste" else ("foreground" if tier == "T2" else None)
        reported_hold = metrics.get("clipboard_hold_ms") if lock_kind == "clipboard" else metrics.get("hold_ms")
        if reported_hold is None:
            reported_hold = metrics.get("hold_ms")
        self.telemetry.record(
            slot_id=req.slot_id,
            op=f"act:{req.intent}",
            tier=tier,
            ok=ok,
            latency_ms=dt_ms,
            hold_ms=reported_hold,
            lock_kind=lock_kind,
        )
        if ok:
            self.takeover.record_success(req.slot_id)
        return res

    async def run_critical_tx(self, req: CriticalTxRequest) -> dict[str, Any]:
        self._assert_not_waiting_human(req.slot_id)
        self.slot_pool.touch_activity(req.slot_id)
        t0 = time.monotonic()
        try:
            with self._track_slot_op(req.slot_id):
                res = await self.router.run_critical_tx(req)
        except TimeoutError:
            dt_ms = (time.monotonic() - t0) * 1000.0
            self.telemetry.record(
                slot_id=req.slot_id,
                op=f"tx:{req.tx_type}",
                tier="T2",
                ok=False,
                latency_ms=dt_ms,
                detail="ttl_timeout",
            )
            await self.takeover.record_failure(
                req.slot_id,
                reason=f"{req.tx_type}_timeout",
                detail="Critical section TTL exceeded",
                pid=req.pid,
                window_id=req.window_id,
            )
            raise

        dt_ms = (time.monotonic() - t0) * 1000.0
        ok = bool(res.get("ok"))
        metrics = res.get("metrics") or {}
        lock_kind = "clipboard" if req.tx_type == "clipboard_paste" else "foreground"
        reported_hold = metrics.get("clipboard_hold_ms") if lock_kind == "clipboard" else metrics.get("hold_ms")
        if reported_hold is None:
            reported_hold = metrics.get("hold_ms")
        self.telemetry.record(
            slot_id=req.slot_id,
            op=f"tx:{req.tx_type}",
            tier="T2",
            ok=ok,
            latency_ms=dt_ms,
            hold_ms=reported_hold,
            lock_kind=lock_kind,
            detail=res.get("result", {}).get("reason") if not ok else None,
        )
        if ok:
            self.takeover.record_success(req.slot_id)
        else:
            ticket = await self.takeover.record_failure(
                req.slot_id,
                reason=str(res.get("result", {}).get("reason") or f"{req.tx_type}_failed"),
                detail=f"tx={req.tx_type}",
                pid=req.pid,
                window_id=req.window_id,
            )
            if ticket is not None:
                res["tier_used"] = "T3"
                res["takeover_ticket"] = ticket.model_dump()
        return res

    async def escalate_slot(self, req: EscalateSlotRequest) -> TakeoverTicket:
        ticket = await self.takeover.escalate(
            req.slot_id,
            reason=req.reason,
            detail=req.detail,
            pid=req.pid,
            window_id=req.window_id,
        )
        if self.license.is_pro:
            try:
                await self.alerts.notify(
                    title=f"人工接管请求 · {req.slot_id}",
                    message=f"原因：{req.reason}" + (f"（{req.detail}）" if req.detail else ""),
                    level="warning",
                    slot_id=req.slot_id,
                    extra={"ticket_id": ticket.ticket_id},
                )
            except Exception:
                pass
        return ticket

    async def resolve_takeover(
        self, ticket_id: str, req: ResolveTakeoverRequest
    ) -> TakeoverTicket:
        ticket = await self.takeover.resolve(ticket_id, action=req.action, note=req.note)
        if req.action == "abort":
            try:
                await self.release_slot(
                    ReleaseSlotRequest(slot_id=ticket.slot_id, close_apps=req.close_apps)
                )
            except Exception as exc:
                logger.warning("Abort release for %s failed: %s", ticket.slot_id, exc)
        return ticket

    async def capture_slot_thumbnail(self, slot_id: str) -> bytes | None:
        """Capture a non-intrusive display_only PNG thumbnail for dashboard display.

        Coalesces concurrent requests per slot, caches for `self._thumb_cache_ttl_s` (4.0s),
        defers to cached frames while the slot or foreground input lock is busy so dashboard
        polling never contends with live actions, and degrades gracefully on cua-driver timeouts.
        """
        now = time.monotonic()
        cached = self._thumb_cache.get(slot_id)
        if cached and (now - cached[0]) < self._thumb_cache_ttl_s:
            return cached[1]

        slot = self.slot_pool.get_slot(slot_id)
        if slot.state == SlotState.IDLE or not slot.bound_pids or not slot.task_session:
            return None

        # Never contend with an active observe/act/critical_tx or foreground lock
        if self._active_slot_ops.get(slot_id, 0) > 0 or self.lease_manager.foreground_lock.is_locked:
            if cached:
                return cached[1]
            raise ThumbnailUnavailableError(f"Slot {slot_id} is busy; thumbnail deferred")

        lock = self._thumb_locks.setdefault(slot_id, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            cached = self._thumb_cache.get(slot_id)
            if cached and (now - cached[0]) < self._thumb_cache_ttl_s:
                return cached[1]

            slot = self.slot_pool.get_slot(slot_id)
            if slot.state == SlotState.IDLE or not slot.bound_pids or not slot.task_session:
                return None

            if self._active_slot_ops.get(slot_id, 0) > 0 or self.lease_manager.foreground_lock.is_locked:
                if cached:
                    return cached[1]
                raise ThumbnailUnavailableError(f"Slot {slot_id} is busy; thumbnail deferred")

            pid = slot.bound_pids[0]
            wids = slot.bound_windows.get(pid, [])
            if not wids:
                return None
            wid = wids[0]

            tmp = Path(tempfile.gettempdir()) / f"pgo-thumb-{slot_id}.png"
            try:
                res = await self.cua.call_tool(
                    "get_window_state",
                    {
                        "pid": pid,
                        "window_id": wid,
                        "include_accessibility_tree": False,
                        "display_only": True,
                        "include_screenshot": True,
                        "screenshot_out_file": str(tmp),
                        "session": slot.task_session,
                    },
                    timeout=self._thumb_timeout_s,
                )
            except (CuaDriverError, TimeoutError, Exception) as exc:
                logger.warning("Thumbnail capture degraded for %s: %s", slot_id, exc)
                if cached:
                    return cached[1]
                raise ThumbnailUnavailableError(f"Thumbnail temporarily unavailable: {exc}") from exc

            if res.get("ok") and tmp.exists():
                data = tmp.read_bytes()
                self._thumb_cache[slot_id] = (time.monotonic(), data)
                return data
            if cached:
                return cached[1]
            return None

    async def reap_stale_slots_once(self, *, now: float | None = None) -> list[dict[str, Any]]:
        """Inspect all BOUND slots and auto-reclaim dead, empty, unbound, or idle-expired slots.

        Protection invariants:
          - Never touches IDLE / PROVISIONING / DRAINING / WAITING_HUMAN slots.
          - Never touches slots with an in-flight API operation.
          - `keep_alive=True` slots (e.g. resident watchers like WeChat) are completely exempt
            from idle-timeout and empty-display reclamation as long as their bound PID is alive.
        """
        ts = time.time() if now is None else float(now)
        reclaimed: list[dict[str, Any]] = []
        bound_slots = [s for s in self.slot_pool.list_slots() if s.state == SlotState.BOUND]
        if not bound_slots:
            return reclaimed

        # Fetch live global window list once per pass for empty-display verification
        live_windows: list[dict[str, Any]] | None = None
        if any(s.bound_pids and not s.keep_alive and s.bounds is not None for s in bound_slots):
            try:
                lw = await self.cua.call_tool(
                    "list_windows", {"session": self.slot_pool.infra_session}, timeout=5.0
                )
                if lw.get("ok"):
                    live_windows = lw["structured"].get("windows", [])
            except Exception:
                live_windows = None

        for slot in bound_slots:
            if self._active_slot_ops.get(slot.slot_id, 0) > 0:
                continue
            # Never auto-reclaim a slot while the human owner is actively borrowing it on Display 1!
            if self.window_fence.is_slot_peeked(slot.slot_id):
                if slot.empty_since_ts is not None:
                    await self.slot_pool.set_empty_since(slot.slot_id, None)
                continue

            # 1. Prune exited PIDs cleanly
            if slot.bound_pids:
                self._slots_ever_bound.add(slot.slot_id)
                dead_pids = {pid for pid in slot.bound_pids if not self._pid_alive(pid)}
                if dead_pids:
                    slot = await self.slot_pool.prune_dead_pids(slot.slot_id, dead_pids)

            reason: str | None = None
            last_act = slot.last_activity_ts or slot.created_ts or ts
            idle_s = max(0.0, ts - last_act)

            # Rule 1: All previously bound PIDs died (grace period protects brief app restarts)
            if not slot.bound_pids and slot.slot_id in self._slots_ever_bound:
                empty_since = slot.empty_since_ts or ts
                if slot.empty_since_ts is None:
                    await self.slot_pool.set_empty_since(slot.slot_id, empty_since)
                if self.dead_pid_grace_s <= 0 or (ts - empty_since) >= self.dead_pid_grace_s:
                    reason = "all_bound_pids_dead"

            # Rule 2: Allocated slot that never bound any app
            elif not slot.bound_pids and not slot.keep_alive:
                if self.unbound_timeout_s > 0 and idle_s >= self.unbound_timeout_s:
                    reason = "unbound_timeout"

            # Rule 3: Live PID(s) present, check empty-display & idle-TTL for non-keep_alive slots
            elif slot.bound_pids and not slot.keep_alive:
                # 3a. Empty virtual display (all windows closed or owned by another display)
                if live_windows is not None and slot.bounds is not None and self.empty_display_grace_s > 0:
                    has_live_win_in_slot = False
                    bound_pid_set = set(slot.bound_pids)
                    for w in live_windows:
                        wpid = int(w.get("pid", 0) or 0)
                        if wpid not in bound_pid_set or not w.get("is_on_screen", False):
                            continue
                        wb = w.get("bounds") or w.get("frame") or {}
                        bw = float(wb.get("width", wb.get("w", 0)) or 0)
                        bh = float(wb.get("height", wb.get("h", 0)) or 0)
                        bx = float(wb.get("x", 0) or 0)
                        by = float(wb.get("y", 0) or 0)
                        if bw < 100 or bh < 60:
                            continue
                        # Count window as present if its center is inside this slot's display
                        cx, cy = bx + bw / 2.0, by + bh / 2.0
                        if (
                            slot.bounds.x <= cx <= slot.bounds.x + slot.bounds.width
                            and slot.bounds.y <= cy <= slot.bounds.y + slot.bounds.height
                        ):
                            has_live_win_in_slot = True
                            break
                    if has_live_win_in_slot:
                        if slot.empty_since_ts is not None:
                            await self.slot_pool.set_empty_since(slot.slot_id, None)
                    else:
                        empty_since = slot.empty_since_ts or ts
                        if slot.empty_since_ts is None:
                            await self.slot_pool.set_empty_since(slot.slot_id, empty_since)
                        if (ts - empty_since) >= self.empty_display_grace_s and idle_s >= self.empty_display_grace_s:
                            reason = "empty_display_timeout"

                # 3b. Idle task TTL
                if reason is None:
                    eff_ttl = (
                        self.default_idle_timeout_s
                        if slot.idle_timeout_s is None
                        else float(slot.idle_timeout_s)
                    )
                    if eff_ttl > 0 and idle_s >= eff_ttl:
                        reason = "idle_timeout"
            elif slot.bound_pids and slot.empty_since_ts is not None:
                # Keep-alive slot with live PID -> clear any transient empty marker
                await self.slot_pool.set_empty_since(slot.slot_id, None)

            if reason is not None:
                logger.info(
                    "Auto-reclaiming slot %s (task=%s reason=%s idle_s=%.1f close_apps=%s)",
                    slot.slot_id,
                    slot.task_id,
                    reason,
                    idle_s,
                    slot.close_apps_on_reclaim,
                )
                try:
                    await self.release_slot(
                        ReleaseSlotRequest(
                            slot_id=slot.slot_id,
                            close_apps=slot.close_apps_on_reclaim,
                        )
                    )
                    ev = {
                        "ts": ts,
                        "slot_id": slot.slot_id,
                        "task_id": slot.task_id,
                        "reason": reason,
                        "idle_s": round(idle_s, 1),
                        "close_apps": slot.close_apps_on_reclaim,
                    }
                    self._reclaimed_count += 1
                    self._recent_reclaims.append(ev)
                    if len(self._recent_reclaims) > 30:
                        self._recent_reclaims.pop(0)
                    reclaimed.append(ev)
                except Exception as exc:
                    logger.warning("Auto-reclaim failed for %s: %s", slot.slot_id, exc)

        return reclaimed

    async def _reaper_loop(self) -> None:
        try:
            while self._started:
                await asyncio.sleep(self.reaper_interval_s)
                if not self._started:
                    break
                try:
                    await self.reap_stale_slots_once()
                except Exception as exc:
                    logger.debug("Auto-reaper pass warning: %s", exc)
        except asyncio.CancelledError:
            raise

    async def peek_slot(self, slot_id: str) -> dict[str, Any]:
        """Pro feature: temporarily pull a slot's primary window onto Display 1 (centered) for human viewing."""
        slot = self.slot_pool.get_slot(slot_id)
        if not slot.bound_pids or not slot.task_session:
            raise RuntimeError(f"Slot {slot_id} has no bound application to peek")
        # Return any OTHER currently peeked slot cleanly so Display 1 & HUD never collide
        for other_sid in list(self.window_fence.peeked_slots()):
            if other_sid != slot_id:
                try:
                    await self.unpeek_slot(other_sid)
                except Exception:
                    self.window_fence.set_slot_peeked(other_sid, False)
        self.window_fence.set_slot_peeked(slot_id, True)
        pid = slot.bound_pids[0]
        wids = slot.bound_windows.get(pid, [])
        if not wids:
            raise RuntimeError(f"Slot {slot_id} has no bound window for pid={pid}")
        wid = wids[0]
        # Preserve the window's real dimensions (clamped gently within Display 1) & center cleanly
        geom = self.window_fence._window_geometry.get(wid)
        if geom is not None:
            pw = max(220, min(int(round(geom[2])), 1440))
            ph = max(180, min(int(round(geom[3])), 900))
        else:
            pw, ph = 1280, 820
        px = max(60, (1920 - pw) // 2)
        py = max(60, (1080 - ph) // 2)
        moved = await self.window_fence._move_window_with_retry(
            pid=pid,
            window_id=wid,
            x=px,
            y=py,
            width=pw,
            height=ph,
            session=slot.task_session,
            retries=3,
        )
        try:
            await self.cua.call_tool("bring_to_front", {"pid": pid, "session": slot.task_session})
        except Exception:
            pass
        return {
            "ok": moved,
            "slot_id": slot_id,
            "index": slot.index,
            "app_name": slot.app_name,
            "owner": slot.owner,
            "task_id": slot.task_id,
            "peeked": True,
            "pid": pid,
            "window_id": wid,
        }

    async def unpeek_slot(self, slot_id: str) -> dict[str, Any]:
        """Pro feature: return a peeked slot's windows back into its isolated virtual display."""
        slot = self.slot_pool.get_slot(slot_id)
        self.window_fence.set_slot_peeked(slot_id, False)
        recalls: list[dict[str, Any]] = []
        for pid in list(slot.bound_pids):
            r, _, _ = await self.window_fence.fence_pid_windows_now(slot_id, pid)
            recalls.extend(r)
        return {"ok": True, "slot_id": slot_id, "peeked": False, "recalls": len(recalls)}

    def doctor(self) -> dict[str, Any]:
        """Run self-diagnostics for AgentDock (cua-driver, fixed_serial helper, ColorSync profiles, license)."""
        from pgo.fixed_display import default_helper_path

        helper = default_helper_path()
        icc_dir = Path("/Library/ColorSync/Profiles/Displays")
        pgo_iccs: list[str] = []
        if icc_dir.is_dir():
            try:
                pgo_iccs = sorted(p.name for p in icc_dir.iterdir() if "PGO-Slot" in p.name or "AgentDock" in p.name)
            except Exception:
                pass
        checks = {
            "gateway_running": self._started,
            "cua_driver_connected": self.cua.is_running,
            "fixed_serial_helper_present": helper.is_file(),
            "display_backend": self.slot_pool.display_backend,
            "resolution_locked": self.slot_pool.lock_resolution,
            "default_resolution": f"{self.slot_pool.width}x{self.slot_pool.height}",
            "colorsync_pgo_icc_count": len(pgo_iccs),
            "colorsync_pgo_iccs": pgo_iccs,
            "colorsync_healthy": len(pgo_iccs) <= max(4, self.slot_pool.slot_count + 2),
            "license_tier": self.license.tier,
            "active_slots": sum(1 for s in self.slot_pool.list_slots() if s.state != SlotState.IDLE),
        }
        all_ok = (
            checks["gateway_running"]
            and checks["cua_driver_connected"]
            and checks["fixed_serial_helper_present"]
            and checks["colorsync_healthy"]
        )
        return {"ok": all_ok, "checks": checks, "mcp_config_snippet": {
            "mcpServers": {
                "agentdock": {
                    "command": str(Path(os.sys.executable).resolve()),
                    "args": ["-m", "pgo.mcp_server"],
                }
            }
        }}

    def health(self) -> dict[str, Any]:
        now = time.time()
        reclaim_countdowns: dict[str, int] = {}
        for s in self.slot_pool.list_slots():
            if s.state == SlotState.BOUND and not s.keep_alive:
                ttl = s.idle_timeout_s if s.idle_timeout_s is not None else self.default_idle_timeout_s
                if ttl > 0 and s.last_activity_ts > 0:
                    rem = max(0, int(ttl - (now - s.last_activity_ts)))
                    reclaim_countdowns[s.slot_id] = rem
        return {
            "status": "ok" if self._started else "stopped",
            "product": "AgentDock",
            "version": "0.4.0",
            "cua_running": self.cua.is_running,
            "license": self.license.status(),
            "policy": self.policy.get_config(),
            "peeked_slots": self.window_fence.peeked_slots(),
            "reclaim_countdowns_s": reclaim_countdowns,
            "slot_pool": self.slot_pool.stats(),
            "window_fence": self.window_fence.stats(),
            "locks": self.lease_manager.stats(),
            "takeovers": self.takeover.stats(),
            "reaper": {
                "enabled": self.reaper_interval_s > 0,
                "interval_s": self.reaper_interval_s,
                "default_idle_timeout_s": self.default_idle_timeout_s,
                "unbound_timeout_s": self.unbound_timeout_s,
                "dead_pid_grace_s": self.dead_pid_grace_s,
                "empty_display_grace_s": self.empty_display_grace_s,
                "reclaimed_count": self._reclaimed_count,
                "recent_reclaims": self._recent_reclaims[-10:],
            },
        }

    def metrics(self) -> dict[str, Any]:
        return {
            "health": self.health(),
            "telemetry": self.telemetry.snapshot(),
        }
