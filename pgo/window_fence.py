"""Subsystem 2: Window Fence & Affinity Enforcer.

Responsibilities:
  - Proxy background application launch via `cua-driver launch_app` (never `open` / `osascript`)
    or attach an existing PID to a bound virtual display slot.
  - Move main windows and newly spawned child windows into the owning slot's
    live virtual display rectangle via `set_window_frame` (with retry for the
    WindowServer-before-AXWindow race observed during Phase 0).
  - Run a lightweight background anti-escape patrol that pulls escaped windows
    and newly opened child windows back into their assigned slot bounds.
  - Detect cross-PID Layer-8 modal panels (`NSOpenPanel`, `NSSavePanel`, Alerts)
    via global `list_windows()` and attribute them to their owning slot.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable

from pgo.cua_client import CuaDriverError, CuaMCPClient
from pgo.macos_windows import get_main_display_bounds as _default_get_main_display_bounds
from pgo.macos_windows import is_app_hidden as _default_is_app_hidden
from pgo.macos_windows import unhide_app_pid as _default_unhide_app_pid
from pgo.models import DisplayBounds, SlotInfo, SlotState
from pgo.slot_pool import VirtualDisplaySlotPool

logger = logging.getLogger(__name__)


_MODAL_TITLE_EXACT = {
    "open",
    "save",
    "save as",
    "export",
    "choose",
    "打开",
    "存储",
    "另存为",
    "导出",
    "选择",
}


_TRANSIENT_VIEWER_TITLES = {
    "图片和视频",
    "image and video",
    "quick look",
    "快速查看",
    "预览",
    "media viewer",
}


def _is_modal_title(title: str) -> bool:
    t = title.strip().lower()
    if not t:
        return False
    return t in _MODAL_TITLE_EXACT or "dialog" in t


def _primary_window_rank(w: dict[str, Any], *, owned_wids: set[int]) -> tuple[int, int, int, float]:
    """Rank candidate layer-0 windows so the real main app window beats transient viewers."""
    wid = int(w.get("window_id") or 0)
    title = str(w.get("title") or "").strip().lower()
    app_name = str(w.get("app_name") or "").strip().lower()
    b = _extract_bounds(w)
    area = (b.width * b.height) if b is not None else 0.0
    is_unowned = 1 if wid not in owned_wids else 0
    not_viewer = 0 if title in _TRANSIENT_VIEWER_TITLES else 1
    matches_app = 1 if (title and app_name and (title == app_name or title in ("微信", "wechat"))) else 0
    return (is_unowned, not_viewer, matches_app, area)


def _extract_bounds(win: dict[str, Any]) -> DisplayBounds | None:
    b = win.get("bounds") or win.get("frame") or win
    try:
        w = float(b.get("width", b.get("w", 0)) or 0)
        h = float(b.get("height", b.get("h", 0)) or 0)
        x = float(b.get("x", 0) or 0)
        y = float(b.get("y", 0) or 0)
        return DisplayBounds(x=x, y=y, width=w, height=h)
    except Exception:
        return None


class WindowFence:
    """Enforces slot-to-window geometric isolation and tracks Layer-8 modal panels."""

    def __init__(
        self,
        cua: CuaMCPClient,
        slot_pool: VirtualDisplaySlotPool,
        *,
        patrol_interval_s: float = 0.5,
        window_margin_px: int = 30,
        pause_predicate: Any = None,
        unmovable_wid_cooldown_s: float = 60.0,
        is_app_hidden_fn: Callable[[int], bool] | None = None,
        unhide_app_fn: Callable[[int], bool] | None = None,
        main_display_bounds_fn: Callable[[], tuple[float, float, float, float]] | None = None,
    ) -> None:
        self.cua = cua
        self.slot_pool = slot_pool
        self.patrol_interval_s = patrol_interval_s
        self.window_margin_px = window_margin_px
        self._pause_predicate = pause_predicate
        self.unmovable_wid_cooldown_s = max(0.0, float(unmovable_wid_cooldown_s))
        self._is_app_hidden = is_app_hidden_fn or _default_is_app_hidden
        self._unhide_app = unhide_app_fn or _default_unhide_app_pid
        self._get_main_display_bounds = main_display_bounds_fn or _default_get_main_display_bounds

        # Ownership registries
        self._pid_to_slots: dict[int, set[str]] = {}
        self._window_to_slot: dict[int, str] = {}
        self._pid_to_bundle: dict[int, str] = {}
        self._window_redirects: dict[int, tuple[int, int]] = {}  # stale_wid -> (live_pid, live_wid)
        # Remembered per-window slot-relative geometry: wid -> (rel_x, rel_y, width, height)
        self._window_geometry: dict[int, tuple[float, float, float, float]] = {}
        self._slot_last_action_ts: dict[str, float] = {}
        self._slot_modal_panels: dict[str, list[dict[str, Any]]] = {}
        # Cooldown for auxiliary/non-AXWindow wids (e.g. WeChat shadow/popover windows)
        self._unmovable_wid_until: dict[int, float] = {}
        # Slots temporarily lent to Display 1 via Pro Human Peek (skip fencing while peeked)
        self._peeked_slots: set[str] = set()

        # Telemetry
        self._patrol_task: asyncio.Task[None] | None = None
        self._post_action_tasks: dict[tuple[str, int], asyncio.Task[None]] = {}
        self._escape_recalls: list[dict[str, Any]] = []
        self._child_captures: list[dict[str, Any]] = []
        self._modal_fences: list[dict[str, Any]] = []
        self._rebind_events: list[dict[str, Any]] = []
        self._max_history_events = 500
        self._patrol_cycles = 0
        self._running = False

    def start(self) -> None:
        if self._patrol_task is None or self._patrol_task.done():
            self._running = True
            self._patrol_task = asyncio.create_task(
                self._patrol_loop(), name="pgo-window-fence-patrol"
            )

    async def stop(self) -> None:
        self._running = False
        if self._patrol_task and not self._patrol_task.done():
            self._patrol_task.cancel()
            try:
                await self._patrol_task
            except asyncio.CancelledError:
                pass
        self._patrol_task = None
        for task in list(self._post_action_tasks.values()):
            if not task.done():
                task.cancel()
        self._post_action_tasks.clear()

    def note_slot_activity(self, slot_id: str) -> None:
        self._slot_last_action_ts[slot_id] = time.time()

    def is_shared_pid(self, pid: int) -> bool:
        return len(self._pid_to_slots.get(pid, set())) > 1

    def get_slot_for_window(self, window_id: int) -> str | None:
        return self._window_to_slot.get(window_id)

    def set_slot_peeked(self, slot_id: str, peeked: bool) -> None:
        if peeked:
            self._peeked_slots.add(slot_id)
        else:
            self._peeked_slots.discard(slot_id)

    def is_slot_peeked(self, slot_id: str) -> bool:
        return slot_id in self._peeked_slots

    def peeked_slots(self) -> list[str]:
        return sorted(self._peeked_slots)

    def _remember_window_geometry(
        self,
        window_id: int,
        slot_bounds: DisplayBounds,
        x: float,
        y: float,
        width: float,
        height: float,
    ) -> None:
        """Record a window's slot-relative offset and size so heals/recalls preserve geometry."""
        if width < 100 or height < 60:
            return
        rel_x = max(0.0, float(x) - slot_bounds.x)
        rel_y = max(0.0, float(y) - slot_bounds.y)
        self._window_geometry[int(window_id)] = (rel_x, rel_y, float(width), float(height))

    def _compute_restore_frame(
        self,
        slot_bounds: DisplayBounds,
        *,
        window_id: int,
        live_bounds: DisplayBounds | None = None,
        is_modal: bool = False,
        default_offset: int | None = None,
    ) -> tuple[int, int, int, int]:
        """Compute a clamped (x, y, width, height) inside `slot_bounds` preserving window size.

        Priority: remembered geometry -> live bounds -> conservative default (never forcibly
        maximizes a window to slot_width - 2*margin x slot_height - 2*margin).
        """
        max_w = max(160.0, slot_bounds.width - 2 * self.window_margin_px)
        max_h = max(120.0, slot_bounds.height - 2 * self.window_margin_px)
        remembered = self._window_geometry.get(int(window_id))

        if remembered is not None:
            rel_x, rel_y, base_w, base_h = remembered
        elif live_bounds is not None and live_bounds.width >= 100 and live_bounds.height >= 60:
            off = float(default_offset if default_offset is not None else (80 if is_modal else self.window_margin_px))
            rel_x, rel_y = off, off
            base_w, base_h = live_bounds.width, live_bounds.height
        else:
            off = float(default_offset if default_offset is not None else (80 if is_modal else self.window_margin_px))
            rel_x, rel_y = off, off
            base_w, base_h = min(1100.0, max_w), min(760.0, max_h)

        min_w = 160 if is_modal else 200
        min_h = 120 if is_modal else 160
        tw = int(max(min_w, min(base_w, max_w)))
        th = int(max(min_h, min(base_h, max_h)))

        tx = int(slot_bounds.x + rel_x)
        ty = int(slot_bounds.y + rel_y)
        if tx < int(slot_bounds.x):
            tx = int(slot_bounds.x + self.window_margin_px)
        if ty < int(slot_bounds.y):
            ty = int(slot_bounds.y + self.window_margin_px)
        if tx + tw > int(slot_bounds.x + slot_bounds.width):
            tx = int(max(slot_bounds.x + self.window_margin_px, slot_bounds.x + slot_bounds.width - tw - 16))
        if ty + th > int(slot_bounds.y + slot_bounds.height):
            ty = int(max(slot_bounds.y + self.window_margin_px, slot_bounds.y + slot_bounds.height - th - 16))
        return tx, ty, tw, th

    def resolve_window(self, slot_id: str, pid: int, window_id: int) -> tuple[int, int, int | None]:
        """Follow any stale->live window_id redirect for this slot."""
        cur_pid, cur_wid = pid, window_id
        seen: set[int] = {cur_wid}
        rebound_from: int | None = None
        while cur_wid in self._window_redirects:
            next_pid, next_wid = self._window_redirects[cur_wid]
            if next_wid in seen:
                break
            owner = self._window_to_slot.get(next_wid)
            if owner is not None and owner != slot_id:
                break
            rebound_from = window_id
            cur_pid, cur_wid = next_pid, next_wid
            seen.add(cur_wid)
        return cur_pid, cur_wid, rebound_from

    async def rebind_stale_window(
        self, slot_id: str, pid: int, stale_window_id: int
    ) -> dict[str, Any] | None:
        """Recover from a stale CGWindowID (`window_not_found`) by re-enumerating live windows.

        Searches live layer-0 windows of `pid` (and, if `pid` restarted, looks up the same
        `bundle_id`), re-fences the replacement window into `slot.bounds`, updates SlotPool,
        and records a transparent redirect so subsequent calls with the old ID also succeed.
        """
        slot = self.slot_pool.get_slot(slot_id)
        if slot.state != SlotState.BOUND or slot.bounds is None or not slot.task_session:
            return None
        session = slot.task_session

        async def _find_live_candidates(target_pid: int) -> list[dict[str, Any]]:
            try:
                lw = await self.cua.call_tool("list_windows", {"pid": target_pid, "session": session})
            except Exception:
                return []
            cands: list[dict[str, Any]] = []
            for w in lw["structured"].get("windows", []):
                wid = w.get("window_id")
                layer = int(w.get("layer", 0) or 0)
                b = _extract_bounds(w)
                if not wid or layer != 0 or b is None:
                    continue
                if b.width < 120 or b.height < 80 or not w.get("is_on_screen", False):
                    continue
                if str(w.get("title", "")) in ("Open", "Save", "Save As"):
                    continue
                owner = self._window_to_slot.get(int(wid))
                if owner is not None and owner != slot_id:
                    continue
                cands.append(w)
            return cands

        live_pid = pid
        candidates = await _find_live_candidates(live_pid)

        # Fallback: if app process restarted with a new PID under the same bundle_id
        if not candidates and pid in self._pid_to_bundle:
            bundle_id = self._pid_to_bundle[pid]
            try:
                apps_res = await self.cua.call_tool("list_apps", {"session": session})
                for app in apps_res["structured"].get("apps", []):
                    if app.get("bundle_id") == bundle_id and app.get("pid"):
                        cand_pid = int(app["pid"])
                        c2 = await _find_live_candidates(cand_pid)
                        if c2:
                            live_pid = cand_pid
                            self._pid_to_bundle[live_pid] = bundle_id
                            candidates = c2
                            break
            except Exception:
                pass

        if not candidates:
            return None

        # Prefer a candidate already inside slot.bounds, otherwise a new window != stale_window_id
        def _score(w: dict[str, Any]) -> tuple[int, int]:
            wid = int(w["window_id"])
            b = _extract_bounds(w)
            in_slot = 1 if (b is not None and slot.bounds is not None and slot.bounds.contains_rect(b.x, b.y, b.width, b.height)) else 0
            is_fresh = 1 if wid != stale_window_id else 0
            return (in_slot, is_fresh)

        candidates.sort(key=_score, reverse=True)
        chosen = candidates[0]
        new_wid = int(chosen["window_id"])
        cur_b = _extract_bounds(chosen)

        # Re-fence into slot.bounds if the recreated window drifted out of the slot
        old_geom = self._window_geometry.pop(stale_window_id, None)
        if old_geom is not None and new_wid not in self._window_geometry:
            self._window_geometry[new_wid] = old_geom
        if cur_b is not None and not slot.bounds.contains_rect(cur_b.x, cur_b.y, cur_b.width, cur_b.height):
            tx, ty, tw, th = self._compute_restore_frame(
                slot.bounds, window_id=new_wid, live_bounds=cur_b, is_modal=False
            )
            ok = await self._move_window_with_retry(
                pid=live_pid,
                window_id=new_wid,
                x=tx,
                y=ty,
                width=tw,
                height=th,
                session=session,
                retries=4,
            )
            if ok:
                self._remember_window_geometry(new_wid, slot.bounds, tx, ty, tw, th)
        elif cur_b is not None:
            self._remember_window_geometry(new_wid, slot.bounds, cur_b.x, cur_b.y, cur_b.width, cur_b.height)

        # Update registries & SlotPool atomically
        self._window_to_slot.pop(stale_window_id, None)
        self._window_to_slot[new_wid] = slot_id
        self._pid_to_slots.setdefault(live_pid, set()).add(slot_id)
        if new_wid != stale_window_id or live_pid != pid:
            self._window_redirects[stale_window_id] = (live_pid, new_wid)
        await self.slot_pool.replace_window_binding(
            slot_id,
            old_pid=pid,
            old_window_id=stale_window_id,
            new_pid=live_pid,
            new_window_id=new_wid,
        )
        event = {
            "ts": time.time(),
            "slot_id": slot_id,
            "old_pid": pid,
            "old_window_id": stale_window_id,
            "pid": live_pid,
            "window_id": new_wid,
            "title": chosen.get("title", ""),
        }
        self._rebind_events.append(event)
        logger.info(
            "Rebound stale window for %s: (%d, %d) -> (%d, %d)",
            slot_id,
            pid,
            stale_window_id,
            live_pid,
            new_wid,
        )
        return event

    def clear_slot_bindings(self, slot_id: str) -> None:
        removed_wids: set[int] = set()
        for pid, slots in list(self._pid_to_slots.items()):
            slots.discard(slot_id)
            if not slots:
                self._pid_to_slots.pop(pid, None)
                self._pid_to_bundle.pop(pid, None)
        for wid, sid in list(self._window_to_slot.items()):
            if sid == slot_id:
                self._window_to_slot.pop(wid, None)
                removed_wids.add(wid)
        for old_wid, (_, new_wid) in list(self._window_redirects.items()):
            if old_wid in removed_wids or new_wid in removed_wids:
                self._window_redirects.pop(old_wid, None)
        for wid in removed_wids:
            self._window_geometry.pop(wid, None)
        self._slot_modal_panels.pop(slot_id, None)

    async def bind_app(
        self,
        slot_id: str,
        *,
        bundle_id: str | None = None,
        name: str | None = None,
        pid: int | None = None,
        additional_arguments: list[str] | None = None,
        creates_new_application_instance: bool = False,
        window_width: int | None = None,
        window_height: int | None = None,
        wait_window_timeout_s: float = 8.0,
    ) -> dict[str, Any]:
        """Launch (via background launch_app) or attach an app and move its window into slot."""
        slot = self.slot_pool.get_slot(slot_id)
        if slot.state != SlotState.BOUND or slot.bounds is None or slot.task_session is None:
            raise RuntimeError(f"Slot {slot_id} is not BOUND with a valid virtual display")

        session = slot.task_session
        pre_window_ids: set[int] = set()

        if pid is None:
            if not bundle_id and not name:
                raise ValueError("One of pid, bundle_id, or name must be provided")

            # Snapshot existing windows of this app if already running (for new-window diff)
            if bundle_id or name:
                apps_res = await self.cua.call_tool("list_apps", {"session": session})
                for app in apps_res["structured"].get("apps", []):
                    if (bundle_id and app.get("bundle_id") == bundle_id) or (
                        name and str(app.get("name", "")).lower() == name.lower()
                    ):
                        existing_pid = app.get("pid")
                        if existing_pid:
                            lw = await self.cua.call_tool(
                                "list_windows", {"pid": int(existing_pid), "session": session}
                            )
                            for w in lw["structured"].get("windows", []):
                                if w.get("window_id"):
                                    pre_window_ids.add(int(w["window_id"]))

            launch_args: dict[str, Any] = {"session": session}
            if bundle_id:
                launch_args["bundle_id"] = bundle_id
            elif name:
                launch_args["name"] = name
            if additional_arguments:
                launch_args["additional_arguments"] = additional_arguments
            if creates_new_application_instance:
                launch_args["creates_new_application_instance"] = True

            launch_res = await self.cua.call_tool(
                "launch_app", launch_args, raise_on_tool_error=True
            )
            sc = launch_res["structured"]
            if sc.get("pid") is None:
                raise RuntimeError(f"launch_app did not return pid: {launch_res['text']}")
            pid = int(sc["pid"])
            if bundle_id:
                self._pid_to_bundle[pid] = bundle_id

        # Zero-flash wake for previously stowed/hidden apps:
        # Pre-move eligible hidden layer-0 window(s) into `slot.bounds` WHILE STILL HIDDEN
        # before calling `unhide()`, so Display 1 sees 0ms / 0px flash on wake.
        if self._is_app_hidden(pid):
            try:
                lw_hid = await self.cua.call_tool("list_windows", {"pid": pid, "session": session})
                for hw in lw_hid["structured"].get("windows", []):
                    hwid = hw.get("window_id")
                    hlayer = int(hw.get("layer", 0) or 0)
                    hb = _extract_bounds(hw)
                    if not hwid or hlayer != 0 or hb is None:
                        continue
                    if hb.width < 120 or hb.height < 80:
                        continue
                    if not str(hw.get("title") or "").strip() and (hb.width < 400 or hb.height < 300):
                        continue
                    if slot.bounds.contains_rect(hb.x, hb.y, hb.width, hb.height):
                        continue
                    tw = int(min(window_width or hb.width, slot.bounds.width - 2 * self.window_margin_px))
                    th = int(min(window_height or hb.height, slot.bounds.height - 2 * self.window_margin_px))
                    tx = int(slot.bounds.x + self.window_margin_px)
                    ty = int(slot.bounds.y + self.window_margin_px)
                    await self._move_window_with_retry(
                        pid=pid,
                        window_id=int(hwid),
                        x=tx,
                        y=ty,
                        width=max(200, tw),
                        height=max(160, th),
                        session=session,
                        retries=2,
                    )
            except Exception as exc:
                logger.debug("Pre-move of hidden windows before unhide skipped for pid=%s: %s", pid, exc)
            if self._unhide_app(pid):
                logger.info("Unhid previously hidden app pid=%s before binding to %s", pid, slot_id)
                await asyncio.sleep(0.08)

        # Wait for an eligible layer-0 window to become visible & AX-ready
        chosen_win: dict[str, Any] | None = None
        deadline = time.monotonic() + wait_window_timeout_s
        while time.monotonic() < deadline:
            lw = await self.cua.call_tool("list_windows", {"pid": pid, "session": session})
            wins = lw["structured"].get("windows", [])
            candidates: list[dict[str, Any]] = []
            for w in wins:
                wid = w.get("window_id")
                layer = int(w.get("layer", 0) or 0)
                b = _extract_bounds(w)
                if not wid or layer != 0 or b is None:
                    continue
                if b.width < 120 or b.height < 80:
                    continue
                if not w.get("is_on_screen", False):
                    continue
                candidates.append(w)

            # Prefer non-modal windows as the primary window when binding an existing app
            non_modal = [w for w in candidates if not _is_modal_title(str(w.get("title", "")))]
            pool_cands = non_modal if non_modal else candidates

            # Prefer newly created window when diffing against pre_window_ids
            owned_set = set(self._window_to_slot.keys())
            new_cands = [w for w in pool_cands if int(w["window_id"]) not in pre_window_ids]
            if new_cands:
                chosen_win = max(
                    new_cands, key=lambda w: _primary_window_rank(w, owned_wids=owned_set)
                )
                break
            if pool_cands:
                # Prefer unowned, non-viewer, largest primary app window
                chosen_win = max(
                    pool_cands, key=lambda w: _primary_window_rank(w, owned_wids=owned_set)
                )
                break
            await asyncio.sleep(0.2)

        if chosen_win is None:
            raise RuntimeError(
                f"No eligible on-screen layer-0 window appeared for pid={pid} within {wait_window_timeout_s}s"
            )

        wid = int(chosen_win["window_id"])
        cur_b = _extract_bounds(chosen_win)
        target_w = int(
            min(
                window_width or (cur_b.width if cur_b else 1100),
                slot.bounds.width - 2 * self.window_margin_px,
            )
        )
        target_h = int(
            min(
                window_height or (cur_b.height if cur_b else 760),
                slot.bounds.height - 2 * self.window_margin_px,
            )
        )
        target_x = int(slot.bounds.x + self.window_margin_px)
        target_y = int(slot.bounds.y + self.window_margin_px)

        moved = await self._move_window_with_retry(
            pid=pid,
            window_id=wid,
            x=target_x,
            y=target_y,
            width=max(200, target_w),
            height=max(160, target_h),
            session=session,
        )
        self._remember_window_geometry(
            wid, slot.bounds, target_x, target_y, max(200, target_w), max(160, target_h)
        )

        # Register ownership in both WindowFence and SlotPool
        self._pid_to_slots.setdefault(pid, set()).add(slot_id)
        self._window_to_slot[wid] = slot_id
        await self.slot_pool.register_binding(slot_id, pid, wid, app_name=chosen_win.get("app_name"))
        self.note_slot_activity(slot_id)
        # Also pull any already-open secondary or modal windows (e.g. Open/Save dialogs) into this slot
        await self.fence_pid_windows_now(slot_id, pid)

        return {
            "slot_id": slot_id,
            "pid": pid,
            "window_id": wid,
            "title": chosen_win.get("title", ""),
            "app_name": chosen_win.get("app_name", ""),
            "shared_pid": self.is_shared_pid(pid),
            "target_frame": {
                "x": target_x,
                "y": target_y,
                "width": max(200, target_w),
                "height": max(160, target_h),
            },
            "moved_ok": moved,
        }

    def _is_wid_in_cooldown(self, window_id: int) -> bool:
        until = self._unmovable_wid_until.get(int(window_id))
        if until is None:
            return False
        if time.monotonic() < until:
            return True
        self._unmovable_wid_until.pop(int(window_id), None)
        return False

    def _record_event(self, bucket: list[dict[str, Any]], event: dict[str, Any]) -> None:
        bucket.append(event)
        if len(bucket) > self._max_history_events:
            del bucket[: len(bucket) - self._max_history_events]

    async def _move_window_with_retry(
        self,
        *,
        pid: int,
        window_id: int,
        x: int,
        y: int,
        width: int,
        height: int,
        session: str,
        retries: int = 6,
    ) -> bool:
        """Retry `set_window_frame` across transient AXWindow initialization races."""
        if self._is_wid_in_cooldown(window_id):
            return False
        last_err = ""
        for attempt in range(retries):
            res = await self.cua.call_tool(
                "set_window_frame",
                {
                    "pid": pid,
                    "window_id": window_id,
                    "x": x,
                    "y": y,
                    "width": width,
                    "height": height,
                    "session": session,
                },
            )
            if res["ok"]:
                self._unmovable_wid_until.pop(int(window_id), None)
                return True
            last_err = res["text"]
            if "no matching AXWindow" in last_err or "not found" in last_err.lower():
                await asyncio.sleep(0.2 * (attempt + 1))
                continue
            break
        if self.unmovable_wid_cooldown_s > 0 and (
            "no matching AXWindow" in last_err
            or "does not expose a settable AXSize" in last_err
        ):
            self._unmovable_wid_until[int(window_id)] = time.monotonic() + self.unmovable_wid_cooldown_s
        logger.warning(
            "set_window_frame failed for pid=%d wid=%d after %d tries: %s",
            pid,
            window_id,
            retries,
            last_err,
        )
        return False

    async def fence_pid_windows_now(
        self, slot_id: str, pid: int
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        """Fence all escaped windows (main, child, AND modal Open/Save dialogs) of `pid` into `slot_id`.

        Returns `(recalls, child_captures, modal_fences)`.
        """
        recalls: list[dict[str, Any]] = []
        children: list[dict[str, Any]] = []
        modals_moved: list[dict[str, Any]] = []

        try:
            slot = self.slot_pool.get_slot(slot_id)
        except Exception:
            return recalls, children, modals_moved
        if slot.state != SlotState.BOUND or slot.bounds is None or not slot.task_session:
            return recalls, children, modals_moved

        shared = self.is_shared_pid(pid)
        try:
            lw = await self.cua.call_tool("list_windows", {"pid": pid, "session": slot.task_session})
        except Exception:
            return recalls, children, modals_moved

        for w in lw["structured"].get("windows", []):
            wid = w.get("window_id")
            if not wid:
                continue
            wid = int(wid)
            layer = int(w.get("layer", 0) or 0)
            b = _extract_bounds(w)
            # Cover normal windows (0), floating panels (3), and modal dialogs (8)
            if layer not in (0, 3, 8) or b is None or not w.get("is_on_screen", False):
                continue
            if b.width < 100 or b.height < 80:
                continue

            title = str(w.get("title", ""))
            is_modal = layer in (3, 8) or _is_modal_title(title)
            owner = self._window_to_slot.get(wid)
            if owner is not None and owner != slot.slot_id:
                continue
            if owner is None and shared and not is_modal:
                continue

            is_new_child = owner is None
            if is_new_child:
                self._window_to_slot[wid] = slot.slot_id
                if not is_modal:
                    # Keep transient modal dialogs out of primary bound_windows list
                    # so thumbnails & primary window targeting stay pinned to the main window.
                    await self.slot_pool.register_binding(slot.slot_id, pid, wid)

            if slot.bounds.contains_rect(b.x, b.y, b.width, b.height):
                self._remember_window_geometry(wid, slot.bounds, b.x, b.y, b.width, b.height)
                continue
            if self._is_wid_in_cooldown(wid):
                continue

            default_offset = 80 if is_modal else (50 if is_new_child else self.window_margin_px)
            tx, ty, tw, th = self._compute_restore_frame(
                slot.bounds,
                window_id=wid,
                live_bounds=b,
                is_modal=is_modal,
                default_offset=default_offset,
            )
            ok = await self._move_window_with_retry(
                pid=pid,
                window_id=wid,
                x=tx,
                y=ty,
                width=tw,
                height=th,
                session=slot.task_session,
                retries=3,
            )
            if ok:
                self._remember_window_geometry(wid, slot.bounds, tx, ty, tw, th)
            event = {
                "ts": time.time(),
                "slot_id": slot.slot_id,
                "pid": pid,
                "window_id": wid,
                "title": title,
                "layer": layer,
                "is_modal": is_modal,
                "from": b.model_dump(),
                "to": {"x": tx, "y": ty, "width": tw, "height": th},
                "is_new_child": is_new_child,
                "recalled_ok": ok,
            }
            if is_modal:
                self._record_event(self._modal_fences, event)
                modals_moved.append(event)
                logger.info(
                    "Fenced modal dialog into %s: pid=%d wid=%d title=%r (%s -> %s) ok=%s",
                    slot.slot_id,
                    pid,
                    wid,
                    title,
                    (b.x, b.y),
                    (tx, ty),
                    ok,
                )
            elif is_new_child:
                self._record_event(self._child_captures, event)
                children.append(event)
            else:
                self._escape_recalls.append(event)
                recalls.append(event)

        return recalls, children, modals_moved

    async def fence_panel_into_slot(
        self, slot_id: str, panel: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Move an attributed modal panel into `slot_id`.

        Note: On macOS, cross-PID `Open and Save Panel Service` (XPC Powerbox) helper windows
        do not expose an AXWindow of their own — moving the host app's NSOpenPanel window
        moves both the frame and its hosted XPC view cleanly without futile retries.
        """
        try:
            slot = self.slot_pool.get_slot(slot_id)
        except Exception:
            return None
        if slot.state != SlotState.BOUND or slot.bounds is None or not slot.task_session:
            return None

        if panel.get("is_xpc_panel"):
            moved_any: dict[str, Any] | None = None
            for host_pid in list(slot.bound_pids):
                _, _, mfs = await self.fence_pid_windows_now(slot_id, host_pid)
                if mfs:
                    moved_any = mfs[-1]
            if moved_any and moved_any.get("recalled_ok"):
                panel["bounds"] = moved_any["to"]
            return moved_any

        pb = panel.get("bounds")
        if not isinstance(pb, dict):
            return None
        bx = float(pb.get("x", 0.0))
        by = float(pb.get("y", 0.0))
        bw = float(pb.get("width", 0.0))
        bh = float(pb.get("height", 0.0))
        if bw < 100 or bh < 60:
            return None
        if slot.bounds.contains_rect(bx, by, bw, bh):
            return None

        tw = int(min(bw, slot.bounds.width - 2 * self.window_margin_px))
        th = int(min(bh, slot.bounds.height - 2 * self.window_margin_px))
        tx = int(slot.bounds.x + 80)
        ty = int(slot.bounds.y + 80)
        if tx + tw > slot.bounds.x + slot.bounds.width:
            tx = int(max(slot.bounds.x + self.window_margin_px, slot.bounds.x + slot.bounds.width - tw - 16))
        if ty + th > slot.bounds.y + slot.bounds.height:
            ty = int(max(slot.bounds.y + self.window_margin_px, slot.bounds.y + slot.bounds.height - th - 16))

        pid = int(panel["pid"])
        wid = int(panel["window_id"])
        if self._is_wid_in_cooldown(wid):
            return None
        ok = await self._move_window_with_retry(
            pid=pid,
            window_id=wid,
            x=tx,
            y=ty,
            width=max(160, tw),
            height=max(120, th),
            session=slot.task_session,
            retries=2,
        )
        event = {
            "ts": time.time(),
            "slot_id": slot.slot_id,
            "pid": pid,
            "window_id": wid,
            "title": str(panel.get("title", "")),
            "app_name": str(panel.get("app_name", "")),
            "is_xpc_panel": bool(panel.get("is_xpc_panel", False)),
            "is_modal": True,
            "from": pb,
            "to": {"x": tx, "y": ty, "width": max(160, tw), "height": max(120, th)},
            "recalled_ok": ok,
        }
        self._record_event(self._modal_fences, event)
        if ok:
            self._remember_window_geometry(wid, slot.bounds, tx, ty, max(160, tw), max(120, th))
            panel["bounds"] = {"x": float(tx), "y": float(ty), "width": float(max(160, tw)), "height": float(max(120, th))}
            logger.info(
                "Fenced modal panel into %s: pid=%d wid=%d app=%r title=%r (%s -> %s)",
                slot.slot_id,
                pid,
                wid,
                panel.get("app_name", ""),
                panel.get("title", ""),
                (bx, by),
                (tx, ty),
            )
        return event

    def schedule_post_action_fence(self, slot_id: str, pid: int) -> None:
        """Schedule fast non-blocking post-action modal/child window checks (+120ms, +450ms)."""
        if not self._running:
            return
        key = (slot_id, pid)
        existing = self._post_action_tasks.get(key)
        if existing is not None and not existing.done():
            return

        async def _quick_watch() -> None:
            try:
                for delay_s in (0.12, 0.33):
                    await asyncio.sleep(delay_s)
                    if self._pause_predicate and self._pause_predicate():
                        continue
                    await self.fence_pid_windows_now(slot_id, pid)
                    # Also catch any cross-PID XPC Powerbox dialog triggered by this action
                    slot = self.slot_pool.get_slot(slot_id)
                    if slot.state == SlotState.BOUND:
                        panels = await self.scan_modal_panels([slot])
                        for p in panels:
                            if p.get("attributed_slot") == slot_id and (
                                p.get("attribution_rule") == "pid"
                                or (p.get("is_xpc_panel") and p.get("attribution_rule") == "recent_action")
                            ):
                                await self.fence_panel_into_slot(slot_id, p)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Post-action modal watch warning: %s", exc)
            finally:
                self._post_action_tasks.pop(key, None)

        self._post_action_tasks[key] = asyncio.create_task(
            _quick_watch(), name=f"pgo-post-act-fence-{slot_id}-{pid}"
        )

    async def peek_follow_pid_windows_now(
        self,
        slot_id: str,
        pid: int,
        *,
        exclude_wids: set[int] | None = None,
    ) -> list[dict[str, Any]]:
        """While a slot is Peeked on Display 1, pull any visible child/viewer windows
        of `pid` that spawned inside the virtual display onto Display 1 automatically.

        Windows already centered/positioned inside Display 1 are left strictly untouched
        so the user can freely drag, resize, or arrange them.
        """
        if slot_id not in self._peeked_slots:
            return []
        slot = self.slot_pool.get_slot(slot_id)
        if slot.state != SlotState.BOUND or slot.bounds is None or not slot.task_session:
            return []

        try:
            lw = await self.cua.call_tool(
                "list_windows", {"pid": pid, "session": slot.task_session}
            )
        except Exception as exc:
            logger.debug("peek_follow list_windows failed pid=%s: %s", pid, exc)
            return []

        mx, my, mw, mh = self._get_main_display_bounds()
        max_w = max(320.0, min(mw - 100.0, 1440.0))
        max_h = max(240.0, min(mh - 100.0, 960.0))
        skip_wids = exclude_wids or set()
        followed: list[dict[str, Any]] = []

        for w in lw["structured"].get("windows", []):
            wid_raw = w.get("window_id")
            if not wid_raw:
                continue
            wid = int(wid_raw)
            if wid in skip_wids or self._is_wid_in_cooldown(wid):
                continue
            layer = int(w.get("layer", 0) or 0)
            if layer not in (0, 8):
                continue
            if not w.get("is_on_screen", False):
                continue
            b = _extract_bounds(w)
            if b is None or b.width < 120 or b.height < 80:
                continue

            # If this window is already on Display 1, never interfere with user positioning
            cx, cy = b.x + b.width / 2.0, b.y + b.height / 2.0
            on_main_display = (mx <= cx <= mx + mw) and (my <= cy <= my + mh)
            if on_main_display:
                continue

            # Window is stranded on the virtual display (or another off-main screen) -> bring to Display 1
            if wid not in self._window_geometry and slot.bounds is not None:
                self._remember_window_geometry(wid, slot.bounds, b.x, b.y, b.width, b.height)
            self._window_to_slot[wid] = slot_id
            await self.slot_pool.register_binding(slot_id, pid, wid)

            pw = int(round(max(220.0, min(b.width, max_w))))
            ph = int(round(max(180.0, min(b.height, max_h))))
            offset = (len(followed) % 4) * 26
            px = int(round(mx + max(40.0, (mw - pw) / 2.0) + offset))
            py = int(round(my + max(48.0, (mh - ph) / 2.0) + offset))

            moved = await self._move_window_with_retry(
                pid=pid,
                window_id=wid,
                x=px,
                y=py,
                width=pw,
                height=ph,
                session=slot.task_session,
                retries=2,
            )
            if not moved and self.unmovable_wid_cooldown_s > 0:
                self._unmovable_wid_until[wid] = time.monotonic() + self.unmovable_wid_cooldown_s
                continue
            if moved:
                ev = {
                    "ts": time.time(),
                    "slot_id": slot_id,
                    "pid": pid,
                    "window_id": wid,
                    "title": w.get("title", ""),
                    "from": {"x": b.x, "y": b.y, "width": b.width, "height": b.height},
                    "to": {"x": px, "y": py, "width": pw, "height": ph},
                }
                followed.append(ev)
                logger.info(
                    "Peek-followed child window onto Display 1 for %s: pid=%s wid=%s title=%r ((%.0f, %.0f) -> (%d, %d))",
                    slot_id,
                    pid,
                    wid,
                    w.get("title", ""),
                    b.x,
                    b.y,
                    px,
                    py,
                )
        return followed

    async def patrol_once(self) -> dict[str, Any]:
        """Run one pass of anti-escape window check + Layer-8/XPC modal panel fencing + peek child follow."""
        recalls_this_pass: list[dict[str, Any]] = []
        children_this_pass: list[dict[str, Any]] = []
        modals_fenced_this_pass: list[dict[str, Any]] = []
        peek_followed_this_pass: list[dict[str, Any]] = []

        all_active_slots = [
            s
            for s in self.slot_pool.list_slots()
            if s.state == SlotState.BOUND
            and s.bounds is not None
            and s.task_session
        ]
        bound_slots = [s for s in all_active_slots if s.slot_id not in self._peeked_slots]
        peeked_slots = [s for s in all_active_slots if s.slot_id in self._peeked_slots]

        # 1. Check every bound PID's windows (main, child, AND same-PID Open/Save/modal dialogs)
        seen_pids: set[tuple[str, int]] = set()
        for slot in bound_slots:
            for pid in list(slot.bound_pids):
                if (slot.slot_id, pid) in seen_pids:
                    continue
                seen_pids.add((slot.slot_id, pid))
                recs, kids, mfs = await self.fence_pid_windows_now(slot.slot_id, pid)
                recalls_this_pass.extend(recs)
                children_this_pass.extend(kids)
                modals_fenced_this_pass.extend(mfs)

        # 1b. For slots currently Peeked on Display 1, pull newly opened virtual-display child windows to Display 1
        seen_peek_pids: set[tuple[str, int]] = set()
        for slot in peeked_slots:
            for pid in list(slot.bound_pids):
                if (slot.slot_id, pid) in seen_peek_pids:
                    continue
                seen_peek_pids.add((slot.slot_id, pid))
                followed = await self.peek_follow_pid_windows_now(slot.slot_id, pid)
                peek_followed_this_pass.extend(followed)

        # 2. Scan global Layer-8 & cross-PID XPC modal panels (`NSOpenPanel` / `NSSavePanel` / Alert)
        modals = await self.scan_modal_panels(bound_slots)
        now = time.time()
        for p in modals:
            attr_sid = p.get("attributed_slot")
            if not attr_sid:
                continue
            rule = p.get("attribution_rule")
            # Always fence direct-PID modals; fence cross-PID XPC panels only when triggered recently (<=5s)
            # so we never interfere with an unrelated human user's dialog on the main display.
            if rule == "pid" or (
                p.get("is_xpc_panel")
                and rule == "recent_action"
                and (now - self._slot_last_action_ts.get(attr_sid, 0.0)) <= 5.0
            ):
                ev = await self.fence_panel_into_slot(attr_sid, p)
                if ev is not None:
                    modals_fenced_this_pass.append(ev)

        self._patrol_cycles += 1
        return {
            "patrol_cycle": self._patrol_cycles,
            "recalls": recalls_this_pass,
            "children_captured": children_this_pass,
            "modals_fenced": modals_fenced_this_pass,
            "peek_followed": peek_followed_this_pass,
            "modal_panels": modals,
        }

    async def scan_modal_panels(
        self, bound_slots: list[SlotInfo] | None = None
    ) -> list[dict[str, Any]]:
        """Discover cross-PID Layer-8 modal panels via global `list_windows()`."""
        if bound_slots is None:
            bound_slots = [
                s for s in self.slot_pool.list_slots() if s.state == SlotState.BOUND
            ]
        try:
            lw = await self.cua.call_tool(
                "list_windows", {"session": self.slot_pool.infra_session}
            )
        except Exception:
            return []

        found: list[dict[str, Any]] = []
        by_slot: dict[str, list[dict[str, Any]]] = {s.slot_id: [] for s in bound_slots}

        # Most recently active slot within last 5s (fallback attribution for XPC Powerbox)
        now = time.time()
        recent_slot: str | None = None
        recent_ts = 0.0
        for s in bound_slots:
            ts = self._slot_last_action_ts.get(s.slot_id, 0.0)
            if ts > recent_ts and (now - ts) <= 10.0:
                recent_ts = ts
                recent_slot = s.slot_id

        for w in lw["structured"].get("windows", []):
            wid = w.get("window_id")
            if not wid:
                continue
            pid = int(w.get("pid", 0) or 0)
            layer = int(w.get("layer", 0) or 0)
            app_name = str(w.get("app_name", ""))
            title = str(w.get("title", ""))
            is_xpc_panel = "Open and Save Panel Service" in app_name
            is_modal = layer >= 8 or is_xpc_panel or _is_modal_title(title)
            if not is_modal:
                continue

            b = _extract_bounds(w)
            # Ignore 0x0 placeholder sheets created momentarily before XPC Powerbox renders
            if b is None or b.width < 100 or b.height < 60:
                continue
            attributed_slot: str | None = None
            attribution_rule: str | None = None

            # Attribution rule 1: direct PID ownership
            pid_slots = self._pid_to_slots.get(pid)
            if pid_slots and len(pid_slots) == 1:
                attributed_slot = next(iter(pid_slots))
                attribution_rule = "pid"

            # Attribution rule 2: geometric containment in a slot's virtual display
            if attributed_slot is None and b is not None:
                for s in bound_slots:
                    if s.bounds and s.bounds.contains_rect(b.x, b.y, b.width, b.height):
                        attributed_slot = s.slot_id
                        attribution_rule = "geometry"
                        break

            # Attribution rule 3: most recently active slot (for XPC Powerbox spawning on main display)
            if attributed_slot is None and is_xpc_panel and recent_slot is not None:
                attributed_slot = recent_slot
                attribution_rule = "recent_action"

            panel_info = {
                "window_id": int(wid),
                "pid": pid,
                "app_name": app_name,
                "title": title,
                "layer": layer,
                "is_xpc_panel": is_xpc_panel,
                "bounds": b.model_dump() if b else None,
                "attributed_slot": attributed_slot,
                "attribution_rule": attribution_rule,
            }
            found.append(panel_info)
            if attributed_slot and attributed_slot in by_slot:
                by_slot[attributed_slot].append(panel_info)

        self._slot_modal_panels = by_slot
        return found

    def get_modal_panels_for_slot(self, slot_id: str) -> list[dict[str, Any]]:
        return list(self._slot_modal_panels.get(slot_id, []))

    async def ensure_window_in_slot(
        self, slot_id: str, pid: int, window_id: int
    ) -> tuple[bool, dict[str, Any] | None]:
        """Pre-flight fence guard: verify `window_id` is strictly inside `slot.bounds`.

        If ANY edge spills outside the virtual display (e.g. left half on primary display
        x<1920 after Show Desktop / Exposé, or drifted vertically), immediately pull it
        back into `slot.bounds` and re-verify before allowing any foreground click/input.
        Returns `(is_inside_slot, live_bounds_dict)`.
        """
        slot = self.slot_pool.get_slot(slot_id)
        if slot.state != SlotState.BOUND or slot.bounds is None or not slot.task_session:
            return False, None

        async def _find_win() -> dict[str, Any] | None:
            lw = await self.cua.call_tool(
                "list_windows", {"pid": pid, "session": slot.task_session}
            )
            for w in lw["structured"].get("windows", []):
                if int(w.get("window_id") or 0) == int(window_id):
                    return w
            return None

        try:
            win = await _find_win()
        except Exception:
            return False, None

        if win is None:
            # Window may not be listed under pid (e.g., transient or already closed); let caller decide
            return True, None

        b = _extract_bounds(win)
        if b is None:
            return True, None

        if slot.bounds.contains_rect(b.x, b.y, b.width, b.height):
            self._remember_window_geometry(window_id, slot.bounds, b.x, b.y, b.width, b.height)
            return True, b.model_dump()

        # Window straddles or escaped outside slot bounds -> pull back immediately!
        layer = int(win.get("layer", 0) or 0)
        title = str(win.get("title", ""))
        is_modal = layer in (3, 8) or _is_modal_title(title)
        tx, ty, tw, th = self._compute_restore_frame(
            slot.bounds,
            window_id=window_id,
            live_bounds=b,
            is_modal=is_modal,
        )
        ok = await self._move_window_with_retry(
            pid=pid,
            window_id=window_id,
            x=tx,
            y=ty,
            width=tw,
            height=th,
            session=slot.task_session,
            retries=3,
        )
        event = {
            "ts": time.time(),
            "slot_id": slot.slot_id,
            "pid": pid,
            "window_id": window_id,
            "title": title,
            "layer": layer,
            "is_modal": is_modal,
            "preflight": True,
            "from": b.model_dump(),
            "to": {"x": tx, "y": ty, "width": tw, "height": th},
            "recalled_ok": ok,
        }
        if is_modal:
            self._modal_fences.append(event)
        else:
            self._escape_recalls.append(event)
        logger.info(
            "Pre-flight fenced window into %s: pid=%d wid=%d title=%r (%s -> %s) ok=%s",
            slot.slot_id,
            pid,
            window_id,
            title,
            (b.x, b.y),
            (tx, ty),
            ok,
        )
        if not ok:
            return False, b.model_dump()

        # Re-verify live position after move so we NEVER click on the primary display
        try:
            win_after = await _find_win()
            b_after = _extract_bounds(win_after) if win_after else None
        except Exception:
            b_after = None

        if b_after is not None:
            inside = slot.bounds.contains_rect(b_after.x, b_after.y, b_after.width, b_after.height)
            if inside:
                self._remember_window_geometry(
                    window_id, slot.bounds, b_after.x, b_after.y, b_after.width, b_after.height
                )
            return inside, b_after.model_dump()

        self._remember_window_geometry(window_id, slot.bounds, tx, ty, tw, th)
        return True, {"x": float(tx), "y": float(ty), "width": float(tw), "height": float(th)}

    async def enforce_slot_now(self, slot_id: str) -> None:
        """Re-fence all windows owned by a slot (e.g. after virtual display heal).

        Preserves each window's remembered (or live) width, height, and slot-relative position
        instead of stretching windows to full slot dimensions, and immediately pulls any
        associated modal dialogs (Open/Save panels) back into the healed virtual display.
        """
        slot = self.slot_pool.get_slot(slot_id)
        if slot.bounds is None or slot.task_session is None:
            return
        for pid, wids in list(slot.bound_windows.items()):
            live_by_wid: dict[int, DisplayBounds] = {}
            try:
                lw = await self.cua.call_tool(
                    "list_windows", {"pid": pid, "session": slot.task_session}
                )
                for w in lw["structured"].get("windows", []):
                    w_id = w.get("window_id")
                    wb = _extract_bounds(w)
                    if w_id and wb is not None:
                        live_by_wid[int(w_id)] = wb
            except Exception:
                pass

            for wid in list(wids):
                tx, ty, tw, th = self._compute_restore_frame(
                    slot.bounds,
                    window_id=wid,
                    live_bounds=live_by_wid.get(wid),
                    is_modal=False,
                )
                ok = await self._move_window_with_retry(
                    pid=pid,
                    window_id=wid,
                    x=tx,
                    y=ty,
                    width=tw,
                    height=th,
                    session=slot.task_session,
                    retries=3,
                )
                if ok:
                    self._remember_window_geometry(wid, slot.bounds, tx, ty, tw, th)

            # Immediately pull any escaped secondary or modal windows (e.g. Open/Save dialogs)
            # that macOS dumped onto the primary screen when the old virtual display disappeared.
            await self.fence_pid_windows_now(slot_id, pid)

    async def _patrol_loop(self) -> None:
        try:
            while self._running:
                await asyncio.sleep(self.patrol_interval_s)
                if self._pause_predicate and self._pause_predicate():
                    continue
                try:
                    await self.patrol_once()
                except Exception as exc:
                    logger.debug("WindowFence patrol warning: %s", exc)
        except asyncio.CancelledError:
            raise

    def stats(self) -> dict[str, Any]:
        return {
            "running": self._running,
            "patrol_cycles": self._patrol_cycles,
            "tracked_pids": len(self._pid_to_slots),
            "tracked_windows": len(self._window_to_slot),
            "escape_recalls_count": len(self._escape_recalls),
            "child_captures_count": len(self._child_captures),
            "modal_fences_count": len(self._modal_fences),
            "window_rebinds_count": len(self._rebind_events),
            "recent_recalls": self._escape_recalls[-10:],
            "recent_child_captures": self._child_captures[-10:],
            "recent_modal_fences": self._modal_fences[-10:],
            "recent_rebinds": self._rebind_events[-10:],
            "modal_panels_by_slot": self._slot_modal_panels,
        }
