"""Subsystem 3: Capability-Driven Tiered Input Router.

Routes GUI actions across:
  - Tier 0: Protocol/semantic background direct (AX actions / bound CDP) — zero global lock
  - Tier 1: Process-scoped background synthetic events (`SLEventPostToPid`,
            pixel-focus + settle + type_text) — zero global lock
  - Tier 2: Global critical-section atomic transactions via GlobalLeaseManager
            (`clipboard_paste`, `context_menu_select`, `native_file_dialog`,
            `foreground_drag`, `foreground_click`)

Completely app-agnostic: discovers `WindowCapabilityProfile` dynamically at runtime
and escalates based on deterministic cua-driver result codes.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from pgo.cua_client import CuaMCPClient
from pgo.lock_manager import GlobalLeaseManager
from pgo.models import (
    ActRequest,
    CriticalTxRequest,
    ObserveRequest,
    SlotState,
    WindowCapabilityProfile,
)
from pgo.slot_pool import VirtualDisplaySlotPool
from pgo.window_fence import WindowFence

logger = logging.getLogger(__name__)


def _has_non_ascii(text: str) -> bool:
    return any(ord(ch) > 127 for ch in text)


def _is_window_not_found(res: dict[str, Any]) -> bool:
    """Detect upstream cua-driver stale/closed CGWindowID errors across act & observe."""
    if res.get("ok"):
        return False
    sc = res.get("structured") or {}
    code = str(sc.get("code") or "").lower()
    if code in ("window_not_found", "window_id_not_found"):
        return True
    blob = f"{res.get('text', '')} {sc.get('reason', '')} {sc.get('error', '')}".lower()
    return any(
        needle in blob
        for needle in (
            "window_not_found",
            "window_id_not_found",
            "is not a live window",
            "has no record of window",
            "window not found",
            "no matching axwindow",
        )
    )


def _el_center(el: dict[str, Any]) -> tuple[float, float] | None:
    sf = el.get("screenshot_frame") or el.get("frame")
    if not isinstance(sf, dict):
        return None
    try:
        x = float(sf.get("x", 0.0))
        y = float(sf.get("y", 0.0))
        w = float(sf.get("w", sf.get("width", 0.0)))
        h = float(sf.get("h", sf.get("height", 0.0)))
        return (x + w / 2.0, y + h / 2.0)
    except Exception:
        return None


def _find_matching_element(
    meta: dict[str, Any], elements: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Match a cached element descriptor onto a fresh observe() element list after rebind."""
    want_role = str(meta.get("role") or "")
    want_label = str(meta.get("label") or meta.get("title") or meta.get("name") or "")
    want_center = meta.get("center")

    # Pass 1: exact role + non-empty label match (closest center if duplicates exist)
    if want_label:
        label_hits: list[tuple[float, dict[str, Any]]] = []
        for el in elements:
            if not isinstance(el, dict) or not el.get("element_token"):
                continue
            role = str(el.get("role") or "")
            lbl = str(el.get("label") or el.get("title") or el.get("name") or "")
            if role == want_role and lbl == want_label:
                dist = 0.0
                c = _el_center(el)
                if want_center and c:
                    dist = ((c[0] - want_center[0]) ** 2 + (c[1] - want_center[1]) ** 2) ** 0.5
                label_hits.append((dist, el))
        if label_hits:
            label_hits.sort(key=lambda t: t[0])
            return label_hits[0][1]

    # Pass 2: closest geometric match with same role (handles unlabeled native buttons like Calculator)
    if want_center:
        best_dist = 18.0
        best_el: dict[str, Any] | None = None
        for el in elements:
            if not isinstance(el, dict) or not el.get("element_token"):
                continue
            role = str(el.get("role") or "")
            if want_role and role != want_role:
                continue
            c = _el_center(el)
            if c is None:
                continue
            dist = ((c[0] - want_center[0]) ** 2 + (c[1] - want_center[1]) ** 2) ** 0.5
            if dist < best_dist:
                best_dist = dist
                best_el = el
        if best_el is not None:
            return best_el
    return None


class TieredInputRouter:
    """App-agnostic router deciding Fast Path vs Slow Path per action."""

    def __init__(
        self,
        cua: CuaMCPClient,
        slot_pool: VirtualDisplaySlotPool,
        window_fence: WindowFence,
        lease_manager: GlobalLeaseManager,
    ) -> None:
        self.cua = cua
        self.slot_pool = slot_pool
        self.window_fence = window_fence
        self.lease_manager = lease_manager
        self._profiles: dict[tuple[int, int], WindowCapabilityProfile] = {}
        # Lightweight per-slot element token metadata cache for automatic remap on window rebind
        self._token_meta: dict[str, dict[str, dict[str, Any]]] = {}

    def get_profile(self, pid: int, window_id: int) -> WindowCapabilityProfile:
        key = (pid, window_id)
        prof = self._profiles.get(key)
        if prof is None:
            prof = WindowCapabilityProfile(pid=pid, window_id=window_id)
            self._profiles[key] = prof
        return prof

    def _cache_elements(self, slot_id: str, elements: list[dict[str, Any]]) -> None:
        bucket = self._token_meta.setdefault(slot_id, {})
        # Keep cache bounded to recent snapshots
        if len(bucket) > 600:
            bucket.clear()
        for el in elements:
            if not isinstance(el, dict):
                continue
            tok = el.get("element_token")
            if not tok:
                continue
            bucket[str(tok)] = {
                "role": el.get("role"),
                "label": el.get("label"),
                "title": el.get("title"),
                "name": el.get("name"),
                "center": _el_center(el),
            }

    async def _capture_visual_hash(
        self, pid: int, window_id: int, session: str
    ) -> tuple[str | None, int, bool]:
        """Capture a non-intrusive `display_only=True` window screenshot hash.

        Returns `(sha256_prefix, byte_len, is_window_not_found)`.
        Using `display_only=True` preserves existing AX `element_token` snapshots.
        """
        tmp_path = os.path.join(
            tempfile.gettempdir(),
            f"pgo-vhash-{pid}-{window_id}-{int(time.monotonic() * 1e6) % 1000000}.png",
        )
        try:
            res = await self.cua.call_tool(
                "get_window_state",
                {
                    "pid": pid,
                    "window_id": window_id,
                    "include_accessibility_tree": False,
                    "display_only": True,
                    "include_screenshot": True,
                    "screenshot_out_file": tmp_path,
                    "session": session,
                },
                timeout=6.0,
            )
            if not res.get("ok"):
                return (None, 0, _is_window_not_found(res))
            p = Path(tmp_path)
            if p.exists():
                raw = p.read_bytes()
                if raw:
                    return (hashlib.sha256(raw).hexdigest()[:16], len(raw), False)
            b64 = (res.get("structured") or {}).get("screenshot_base64")
            if isinstance(b64, str) and b64:
                raw = base64.b64decode(b64)
                return (hashlib.sha256(raw).hexdigest()[:16], len(raw), False)
            return (None, 0, False)
        except Exception:
            return (None, 0, False)
        finally:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except Exception:
                pass

    async def observe(self, req: ObserveRequest) -> dict[str, Any]:
        """L1 Zero-Lock observation: AX tree + screenshot + attributed Layer-8 modals.

        Automatically recovers from stale `window_not_found` CGWindowIDs by re-enumerating
        and rebinding the live window for this slot.
        """
        slot = self.slot_pool.get_slot(req.slot_id)
        if slot.state != SlotState.BOUND or not slot.task_session:
            raise RuntimeError(f"Slot {req.slot_id} is not BOUND")

        eff_pid, eff_wid, rebound_from = self.window_fence.resolve_window(
            req.slot_id, req.pid, req.window_id
        )

        async def _call_observe(p: int, w: int) -> dict[str, Any]:
            args: dict[str, Any] = {
                "pid": p,
                "window_id": w,
                "max_elements": req.max_elements,
                "include_screenshot": req.include_screenshot,
                "tree_format": "elements",
                "session": slot.task_session,
            }
            if req.query:
                args["query"] = req.query
            if req.since:
                args["since"] = req.since
            if req.screenshot_out_file:
                args["screenshot_out_file"] = req.screenshot_out_file
            return await self.cua.call_tool("get_window_state", args)

        res = await _call_observe(eff_pid, eff_wid)
        if _is_window_not_found(res):
            rebound = await self.window_fence.rebind_stale_window(req.slot_id, eff_pid, eff_wid)
            if rebound is not None:
                rebound_from = rebound_from or req.window_id
                eff_pid = int(rebound["pid"])
                eff_wid = int(rebound["window_id"])
                res = await _call_observe(eff_pid, eff_wid)

        sc = res["structured"]

        # Update dynamic capability profile from observed tree
        prof = self.get_profile(eff_pid, eff_wid)
        elements = sc.get("elements", [])
        if elements:
            self._cache_elements(req.slot_id, elements)
        if sc.get("degraded"):
            prof.ax_mode = "degraded"
        elif len(elements) < 8:
            prof.ax_mode = "sparse"
        else:
            prof.ax_mode = "rich"
        if any(isinstance(el, dict) and el.get("in_web_content") for el in elements):
            prof.detected_electron = True
            prof.text_echo_trusted = False
        prof.last_probed_ts = time.time()

        self.window_fence.note_slot_activity(req.slot_id)
        return {
            "ok": res["ok"],
            "slot_id": req.slot_id,
            "pid": eff_pid,
            "window_id": eff_wid,
            "rebound_from_window_id": rebound_from,
            "snapshot_id": sc.get("snapshot_id"),
            "degraded": bool(sc.get("degraded", False)),
            "elements_count": len(elements),
            "elements": elements,
            "text": res["text"],
            "capability_profile": prof.model_dump(),
            "modal_panels": self.window_fence.get_modal_panels_for_slot(req.slot_id),
        }

    async def dispatch_action(self, req: ActRequest) -> dict[str, Any]:
        """Route a single GUI action through Tier 0 -> Tier 1 -> Tier 2.

        Includes:
          - Automatic stale `window_not_found` rebind + token remap + retry
          - PGO-level visual-diff click verification (bypassing upstream `effect: unverifiable`)
        """
        slot = self.slot_pool.get_slot(req.slot_id)
        if slot.state != SlotState.BOUND or not slot.task_session:
            raise RuntimeError(f"Slot {req.slot_id} is not BOUND")

        session = slot.task_session
        eff_pid, eff_wid, rebound_from = self.window_fence.resolve_window(
            req.slot_id, req.pid, req.window_id
        )
        eff_token = req.element_token
        shared_pid = self.window_fence.is_shared_pid(eff_pid)
        prof = self.get_profile(eff_pid, eff_wid)
        self.window_fence.note_slot_activity(req.slot_id)

        # Non-ASCII text (e.g. Chinese / IME) routes cleanly via atomic clipboard_paste
        if req.intent == "type_text" and req.text and _has_non_ascii(req.text):
            if not req.allow_slow_path:
                return {
                    "ok": False,
                    "tier_used": "T2_BLOCKED",
                    "reason": "non_ascii_requires_clipboard_paste",
                }
            return await self.run_critical_tx(
                CriticalTxRequest(
                    slot_id=req.slot_id,
                    tx_type="clipboard_paste",
                    pid=eff_pid,
                    window_id=eff_wid,
                    params={"text": req.text, "x": req.x, "y": req.y},
                    human_idle_threshold_ms=req.human_idle_threshold_ms,
                    max_human_defer_ms=req.max_human_defer_ms,
                )
            )

        # Pixel right-click on web/Electron surfaces coerces to left-click in background -> Tier 2
        if req.intent == "right_click" and eff_token is None and prof.detected_electron:
            if not req.allow_slow_path:
                return {
                    "ok": False,
                    "tier_used": "T2_BLOCKED",
                    "reason": "chromium_pixel_right_click_coerces_to_left",
                }
            return await self.run_critical_tx(
                CriticalTxRequest(
                    slot_id=req.slot_id,
                    tx_type="context_menu_select",
                    pid=eff_pid,
                    window_id=eff_wid,
                    params={"x": req.x, "y": req.y, "dismiss": False},
                    human_idle_threshold_ms=req.human_idle_threshold_ms,
                    max_human_defer_ms=req.max_human_defer_ms,
                )
            )

        def _resolve_local_xy(cur_wid: int, raw_x: float | None, raw_y: float | None) -> tuple[float | None, float | None]:
            """Convert screen-absolute virtual-display coordinates into cua-driver screenshot pixels.

            Automatically accounts for `cua-driver` `max_image_dimension` (1366px) downscaling on wide windows.
            """
            if raw_x is None or raw_y is None or slot.bounds is None:
                return raw_x, raw_y
            if slot.bounds.x > 0 and raw_x >= slot.bounds.x:
                geom = self.window_fence._window_geometry.get(int(cur_wid))
                if geom is not None:
                    win_x = slot.bounds.x + geom[0]
                    win_y = slot.bounds.y + geom[1]
                    win_w, win_h = geom[2], geom[3]
                    lx = max(1.0, raw_x - win_x)
                    ly = max(1.0, raw_y - win_y)
                    max_dim = max(win_w, win_h)
                    if max_dim > 1366.0:
                        scale = 1366.0 / max_dim
                        lx *= scale
                        ly *= scale
                    return lx, ly
                return max(1.0, raw_x - slot.bounds.x), max(1.0, raw_y - slot.bounds.y)
            return raw_x, raw_y

        async def _call_with_screenshot_prime(tool_name: str, tool_args: dict[str, Any], cur_pid: int, cur_wid: int) -> dict[str, Any]:
            res = await self.cua.call_tool(tool_name, tool_args)
            if not res["ok"]:
                sc = res.get("structured") if isinstance(res.get("structured"), dict) else {}
                code = sc.get("code")
                txt = str(res.get("text") or "")
                if code == "screenshot_context_missing" or "No screenshot of window" in txt:
                    await self.cua.call_tool(
                        "get_window_state",
                        {
                            "pid": cur_pid,
                            "window_id": cur_wid,
                            "include_screenshot": True,
                            "max_elements": 1,
                            "session": session,
                        },
                    )
                    res = await self.cua.call_tool(tool_name, tool_args)
            return res

        async def _execute_fast_path(
            cur_pid: int, cur_wid: int, cur_token: str | None
        ) -> dict[str, Any]:
            target = {"kind": "window", "pid": cur_pid, "window_id": cur_wid}
            lx, ly = _resolve_local_xy(cur_wid, req.x, req.y)

            if req.intent in ("click", "double_click"):
                args: dict[str, Any] = {"target": target, "session": session}
                if req.verify_effect is False:
                    args["post_action_wait"] = "none"
                tier = "T0"
                if cur_token:
                    args["element_token"] = cur_token
                else:
                    tier = "T1"
                    args["x"] = lx
                    args["y"] = ly
                res = await _call_with_screenshot_prime(req.intent, args, cur_pid, cur_wid)
                return {"tier": tier, "res": res}

            if req.intent == "right_click":
                args = {"session": session}
                tier = "T0" if cur_token else "T1"
                if cur_token:
                    args["element_token"] = cur_token
                else:
                    args["pid"] = cur_pid
                    args["window_id"] = cur_wid
                    args["x"] = lx
                    args["y"] = ly
                res = await _call_with_screenshot_prime("right_click", args, cur_pid, cur_wid)
                return {"tier": tier, "res": res}

            if req.intent == "set_value":
                res = await self.cua.call_tool(
                    "set_value",
                    {
                        "pid": cur_pid,
                        "element_token": cur_token,
                        "value": req.text or "",
                        "session": session,
                    },
                )
                return {"tier": "T0", "res": res}

            if req.intent == "type_text":
                # Verified Phase 0 pattern: when pixel coordinates are given, focus-click
                # + brief 120ms settle ensures Chromium/Electron renderer focus before typing.
                if req.x is not None and req.y is not None:
                    await self.cua.call_tool(
                        "click",
                        {"target": target, "x": req.x, "y": req.y, "session": session},
                    )
                    await asyncio.sleep(0.12)
                    res = await self.cua.call_tool(
                        "type_text",
                        {
                            "target": target,
                            "x": req.x,
                            "y": req.y,
                            "text": req.text or "",
                            "delay_ms": 8,
                            "session": session,
                        },
                    )
                    return {"tier": "T1", "res": res}
                args = {"target": target, "text": req.text or "", "session": session}
                if cur_token:
                    args["element_token"] = cur_token
                res = await self.cua.call_tool("type_text", args)
                return {"tier": "T0" if cur_token else "T1", "res": res}

            if req.intent == "press_key":
                res = await self.cua.call_tool(
                    "press_key",
                    {"pid": cur_pid, "window_id": cur_wid, "key": req.key, "session": session},
                )
                return {"tier": "T1", "res": res}

            if req.intent == "hotkey":
                res = await self.cua.call_tool(
                    "hotkey",
                    {"pid": cur_pid, "window_id": cur_wid, "keys": req.keys or [], "session": session},
                )
                return {"tier": "T1", "res": res}

            if req.intent == "scroll":
                args = {
                    "target": target,
                    "direction": req.direction or "down",
                    "amount": req.amount or 3,
                    "session": session,
                }
                if req.verify_effect is False:
                    args["post_action_wait"] = "none"
                if lx is not None and ly is not None:
                    args["x"] = lx
                    args["y"] = ly
                res = await _call_with_screenshot_prime("scroll", args, cur_pid, cur_wid)
                return {"tier": "T1", "res": res}

            if req.intent == "drag":
                res = await self.cua.call_tool(
                    "drag",
                    {
                        "pid": cur_pid,
                        "window_id": cur_wid,
                        "from_x": req.x,
                        "from_y": req.y,
                        "to_x": req.to_x,
                        "to_y": req.to_y,
                        "delivery_mode": "background",
                        "session": session,
                    },
                )
                return {"tier": "T1", "res": res}

            raise ValueError(f"Unsupported intent: {req.intent}")

        async def _try_rebind_and_remap(cur_pid: int, cur_wid: int, cur_tok: str | None) -> tuple[int, int, str | None, bool]:
            rebound = await self.window_fence.rebind_stale_window(req.slot_id, cur_pid, cur_wid)
            if rebound is None:
                return cur_pid, cur_wid, cur_tok, False
            new_pid = int(rebound["pid"])
            new_wid = int(rebound["window_id"])
            new_tok = cur_tok
            if cur_tok:
                meta = (self._token_meta.get(req.slot_id) or {}).get(cur_tok)
                fresh_obs = await self.observe(
                    ObserveRequest(
                        slot_id=req.slot_id,
                        pid=new_pid,
                        window_id=new_wid,
                        include_screenshot=False,
                    )
                )
                if meta and fresh_obs.get("ok"):
                    matched = _find_matching_element(meta, fresh_obs.get("elements") or [])
                    if matched and matched.get("element_token"):
                        new_tok = str(matched["element_token"])
                    else:
                        new_tok = None
                else:
                    new_tok = None
            return new_pid, new_wid, new_tok, True

        should_verify = (
            req.verify_effect
            if req.verify_effect is not None
            else (req.intent in ("click", "double_click"))
        )

        # Optional pre-action non-intrusive visual baseline (display_only=True preserves tokens)
        before_hash: str | None = None
        before_bytes = 0
        if should_verify:
            before_hash, before_bytes, pre_wnf = await self._capture_visual_hash(
                eff_pid, eff_wid, session
            )
            if pre_wnf:
                new_p, new_w, new_t, ok_rb = await _try_rebind_and_remap(eff_pid, eff_wid, eff_token)
                if ok_rb:
                    rebound_from = rebound_from or req.window_id
                    eff_pid, eff_wid, eff_token = new_p, new_w, new_t
                    before_hash, before_bytes, _ = await self._capture_visual_hash(
                        eff_pid, eff_wid, session
                    )

        async def _run_with_pid_lock(p: int, w: int, tok: str | None) -> tuple[dict[str, Any], float]:
            if shared_pid:
                async with self.lease_manager.app_instance_lease(
                    p, owner=req.slot_id, priority=slot.priority
                ) as w_ms:
                    return await _execute_fast_path(p, w, tok), w_ms
            return await _execute_fast_path(p, w, tok), 0.0

        # Run Fast Path (zero global lock; only Per-PID lock if PID is shared across slots)
        out, wait_ms = await _run_with_pid_lock(eff_pid, eff_wid, eff_token)
        res = out["res"]

        # Automatic recovery if window_id went stale mid-session (`window_not_found`)
        if _is_window_not_found(res):
            new_p, new_w, new_t, ok_rb = await _try_rebind_and_remap(eff_pid, eff_wid, eff_token)
            if ok_rb and (req.element_token is None or new_t is not None):
                rebound_from = rebound_from or req.window_id
                eff_pid, eff_wid, eff_token = new_p, new_w, new_t
                if should_verify:
                    before_hash, before_bytes, _ = await self._capture_visual_hash(
                        eff_pid, eff_wid, session
                    )
                out, w2 = await _run_with_pid_lock(eff_pid, eff_wid, eff_token)
                wait_ms += w2
                res = out["res"]

        sc = res["structured"]
        code = sc.get("code")

        # Deterministic escalation from Tier 1 -> Tier 2 when background is refused
        if not res["ok"] and code in ("background_unavailable", "drag_and_drop_session") and req.allow_slow_path:
            if req.intent == "drag":
                prof.drag_background_supported = False
                return await self.run_critical_tx(
                    CriticalTxRequest(
                        slot_id=req.slot_id,
                        tx_type="foreground_drag",
                        pid=eff_pid,
                        window_id=eff_wid,
                        params={"from_x": req.x, "from_y": req.y, "to_x": req.to_x, "to_y": req.to_y},
                        human_idle_threshold_ms=req.human_idle_threshold_ms,
                        max_human_defer_ms=req.max_human_defer_ms,
                    )
                )
            if req.intent == "click" and req.x is not None and req.y is not None:
                return await self.run_critical_tx(
                    CriticalTxRequest(
                        slot_id=req.slot_id,
                        tx_type="foreground_click",
                        pid=eff_pid,
                        window_id=eff_wid,
                        params={"x": req.x, "y": req.y},
                        human_idle_threshold_ms=req.human_idle_threshold_ms,
                        max_human_defer_ms=req.max_human_defer_ms,
                    )
                )

        # Post-action PGO visual verification when upstream cua-driver reports `unverifiable`
        driver_effect = sc.get("effect")
        effective_effect = driver_effect
        verified: bool | None = True if driver_effect == "verified" else (False if driver_effect == "refused" else None)
        verification: dict[str, Any] | None = None

        if res["ok"] and should_verify and before_hash is not None and driver_effect in (None, "unverifiable"):
            settle_s = max(0.02, min(1.0, req.verify_settle_ms / 1000.0))
            await asyncio.sleep(settle_s)
            after_hash, after_bytes, _ = await self._capture_visual_hash(eff_pid, eff_wid, session)
            if after_hash is not None and after_hash == before_hash:
                await asyncio.sleep(0.14)
                after_hash, after_bytes, _ = await self._capture_visual_hash(eff_pid, eff_wid, session)
            changed = after_hash is not None and after_hash != before_hash
            effective_effect = "verified_visual" if changed else "no_visual_change"
            verified = changed
            verification = {
                "method": "visual_diff",
                "changed": changed,
                "before_sha256": before_hash,
                "after_sha256": after_hash,
                "before_bytes": before_bytes,
                "after_bytes": after_bytes,
            }

        if res["ok"] and req.intent in ("click", "double_click", "hotkey", "press_key"):
            self.window_fence.schedule_post_action_fence(req.slot_id, eff_pid)

        return {
            "ok": res["ok"],
            "pid": eff_pid,
            "window_id": eff_wid,
            "rebound_from_window_id": rebound_from,
            "tier_used": out["tier"],
            "route": sc.get("route"),
            "effect": effective_effect,
            "driver_effect": driver_effect,
            "verified": verified,
            "verification": verification,
            "code": code,
            "lock_wait_ms": round(wait_ms, 1),
            "text": res["text"],
            "structured": sc,
        }

    async def run_critical_tx(self, req: CriticalTxRequest) -> dict[str, Any]:
        """L3 Atomic critical-section transactions managed inside the orchestrator."""
        slot = self.slot_pool.get_slot(req.slot_id)
        if slot.state != SlotState.BOUND or not slot.task_session:
            raise RuntimeError(f"Slot {req.slot_id} is not BOUND")

        eff_pid, eff_wid, _ = self.window_fence.resolve_window(req.slot_id, req.pid, req.window_id)
        if eff_pid != req.pid or eff_wid != req.window_id:
            req = req.model_copy(update={"pid": eff_pid, "window_id": eff_wid})

        session = slot.task_session
        shared_pid = self.window_fence.is_shared_pid(req.pid)
        self.window_fence.note_slot_activity(req.slot_id)
        params = req.params

        default_ttls = {
            "clipboard_paste": 2000,
            "context_menu_select": 5000,
            "app_menu_select": 3500,
            "foreground_drag": 4500,
            "cross_window_drag": 5000,
            "native_file_dialog": 8000,
            "foreground_click": 3000,
            "foreground_steps": 8000,
        }
        ttl_ms = req.ttl_ms or default_ttls.get(req.tx_type, 3000)

        async def _assert_window_fenced(target_pid: int, target_wid: int) -> tuple[bool, dict[str, Any] | None]:
            return await self.window_fence.ensure_window_in_slot(req.slot_id, target_pid, target_wid)

        # ---- Transaction A: clipboard_paste (focus runs under FG coordination BEFORE CLIPBOARD_LOCK) ----
        if req.tx_type == "clipboard_paste":
            text = str(params.get("text", ""))
            use_fg = bool(params.get("foreground", False))
            px, py = params.get("x"), params.get("y")
            target = {"kind": "window", "pid": req.pid, "window_id": req.window_id}

            async def _pre_cb_focus() -> None:
                if use_fg:
                    await _assert_window_fenced(req.pid, req.window_id)
                if px is not None and py is not None:
                    click_args: dict[str, Any] = {
                        "target": target,
                        "x": px,
                        "y": py,
                        "post_action_wait": "none",
                        "session": session,
                    }
                    if use_fg:
                        click_args["delivery_mode"] = "foreground"
                    await self.cua.call_tool("click", click_args)
                    await asyncio.sleep(0.08)

            async def _body_paste() -> dict[str, Any]:
                w_res = await self.cua.call_tool(
                    "clipboard_write", {"text": text, "session": session}, raise_on_tool_error=True
                )
                hk_args: dict[str, Any] = {
                    "pid": req.pid,
                    "window_id": req.window_id,
                    "keys": ["cmd", "v"],
                    "post_action_wait": "none",
                    "session": session,
                }
                if use_fg:
                    hk_args["delivery_mode"] = "foreground"
                p_res = await self.cua.call_tool("hotkey", hk_args)
                # Brief settle so target renderer reads NSPasteboard before restore
                await asyncio.sleep(0.08)
                return {"write_ok": w_res["ok"], "paste_ok": p_res["ok"], "paste_text": p_res["text"]}

            # Coordinate with FOREGROUND_INPUT_LOCK so background Cmd+V never collides with
            # an open AppKit NSMenu / NSOpenPanel tracking session (which stalls hotkey by >1.5s).
            # Focus runs in pre_clipboard_hook BEFORE CLIPBOARD_LOCK is acquired, keeping
            # CLIPBOARD_LOCK hold time <= 400-600ms!
            body_res, metrics = await self.lease_manager.run_with_locks(
                owner=f"{req.slot_id}:clipboard_paste",
                session=session,
                pid=req.pid,
                window_id=req.window_id,
                need_app_lock=shared_pid,
                need_foreground=True,
                need_clipboard=True,
                priority=slot.priority,
                ttl_ms=ttl_ms,
                human_idle_threshold_ms=req.human_idle_threshold_ms if use_fg else 0.0,
                max_human_defer_ms=req.max_human_defer_ms if use_fg else 0.0,
                restore_frontmost=use_fg,
                pre_clipboard_hook=_pre_cb_focus,
                body=_body_paste,
            )
            return {
                "ok": bool(body_res["write_ok"] and body_res["paste_ok"]),
                "tier_used": "T2",
                "tx_type": req.tx_type,
                "result": body_res,
                "metrics": metrics.__dict__,
            }

        # ---- Transaction B: context_menu_select (native Menu.popup / right-click / DOM menu) ----
        if req.tx_type == "context_menu_select":
            px, py = params.get("x"), params.get("y")
            token = params.get("element_token")
            trigger = str(params.get("trigger", "right_click"))  # "right_click" | "click" (e.g. Menu.popup button)
            item_label = params.get("item_label")
            dismiss = bool(params.get("dismiss", False))

            async def _body_ctx() -> dict[str, Any]:
                fenced_ok, live_b = await _assert_window_fenced(req.pid, req.window_id)
                if not fenced_ok:
                    return {
                        "menu_opened": False,
                        "item_found": False,
                        "selected": False,
                        "cleaned_up": False,
                        "reason": "window_outside_slot_refused",
                        "bounds": live_b,
                    }
                # Keep target app frontmost for the duration of menu tracking so NSMenu stays open
                await self.cua.call_tool("bring_to_front", {"pid": req.pid, "session": session})
                await asyncio.sleep(0.18)

                target = {"kind": "window", "pid": req.pid, "window_id": req.window_id}
                if trigger == "click":
                    c_args: dict[str, Any] = {"target": target, "post_action_wait": "none", "session": session}
                    if px is not None and py is not None:
                        c_args["x"] = px
                        c_args["y"] = py
                    elif token:
                        c_args["element_token"] = token
                    open_res = await self.cua.call_tool("click", c_args)
                else:
                    rc_args: dict[str, Any] = {"session": session, "post_action_wait": "none"}
                    if token:
                        rc_args["element_token"] = token
                    else:
                        rc_args["pid"] = req.pid
                        rc_args["window_id"] = req.window_id
                        rc_args["x"] = px
                        rc_args["y"] = py
                        rc_args["delivery_mode"] = "foreground"
                    open_res = await self.cua.call_tool("right_click", rc_args)

                selected = False
                cleaned_up = False
                item_found = False
                if item_label:
                    await asyncio.sleep(0.22)
                    obs = await self.cua.call_tool(
                        "get_window_state",
                        {
                            "pid": req.pid,
                            "window_id": req.window_id,
                            "query": str(item_label),
                            "include_screenshot": False,
                            "tree_format": "elements",
                            "session": session,
                        },
                    )
                    # Prefer AXMenuItem match first, then any element matching item_label
                    elems = obs["structured"].get("elements", [])
                    item_tok = None
                    for el in elems:
                        lbl = str(el.get("label") or el.get("title") or el.get("name") or "")
                        role = str(el.get("role") or "")
                        if str(item_label).lower() in lbl.lower() and "menuitem" in role.lower():
                            item_tok = el.get("element_token")
                            break
                    if item_tok is None:
                        for el in elems:
                            lbl = str(el.get("label") or el.get("title") or el.get("name") or "")
                            if str(item_label).lower() in lbl.lower():
                                item_tok = el.get("element_token")
                                break

                    if item_tok:
                        item_found = True
                        sel_res = await self.cua.call_tool(
                            "click",
                            {"target": target, "element_token": item_tok, "post_action_wait": "none", "session": session},
                        )
                        selected = sel_res["ok"]
                        await asyncio.sleep(0.08)
                    else:
                        # Clean up dangling NSMenu immediately on missing item
                        await self.cua.call_tool(
                            "press_key",
                            {"scope": "desktop", "key": "escape", "post_action_wait": "none", "session": session},
                        )
                        await asyncio.sleep(0.08)
                        cleaned_up = True
                elif dismiss:
                    await asyncio.sleep(0.15)
                    await self.cua.call_tool(
                        "press_key",
                        {"scope": "desktop", "key": "escape", "post_action_wait": "none", "session": session},
                    )
                    cleaned_up = True

                return {
                    "menu_opened": open_res["ok"],
                    "item_found": item_found,
                    "selected": selected,
                    "cleaned_up": cleaned_up,
                    "reason": None if (not item_label or selected) else "menu_item_not_found",
                }

            body_res, metrics = await self.lease_manager.run_with_locks(
                owner=f"{req.slot_id}:context_menu_select",
                session=session,
                pid=req.pid,
                window_id=req.window_id,
                need_app_lock=shared_pid,
                need_foreground=True,
                need_clipboard=False,
                priority=slot.priority,
                ttl_ms=ttl_ms,
                human_idle_threshold_ms=req.human_idle_threshold_ms,
                max_human_defer_ms=req.max_human_defer_ms,
                body=_body_ctx,
            )
            return {
                "ok": bool(body_res["menu_opened"] and (not item_label or body_res["selected"])),
                "tier_used": "T2",
                "tx_type": req.tx_type,
                "result": body_res,
                "metrics": metrics.__dict__,
            }

        # ---- Transaction B2: app_menu_select (macOS Application Menu Bar via invoke_menu) ----
        if req.tx_type == "app_menu_select":
            menu_path = list(params.get("path", []))

            async def _body_app_menu() -> dict[str, Any]:
                res = await self.cua.call_tool(
                    "invoke_menu",
                    {"pid": req.pid, "window_id": req.window_id, "path": menu_path, "session": session},
                )
                if not res["ok"]:
                    await self.cua.call_tool(
                        "press_key",
                        {"pid": req.pid, "window_id": req.window_id, "key": "escape", "post_action_wait": "none", "session": session},
                    )
                return {"ok": res["ok"], "text": res["text"], "structured": res["structured"]}

            body_res, metrics = await self.lease_manager.run_with_locks(
                owner=f"{req.slot_id}:app_menu_select",
                session=session,
                pid=req.pid,
                window_id=req.window_id,
                need_app_lock=shared_pid,
                need_foreground=True,
                need_clipboard=False,
                priority=slot.priority,
                ttl_ms=ttl_ms,
                human_idle_threshold_ms=req.human_idle_threshold_ms,
                max_human_defer_ms=req.max_human_defer_ms,
                body=_body_app_menu,
            )
            return {
                "ok": bool(body_res["ok"]),
                "tier_used": "T2",
                "tx_type": req.tx_type,
                "result": body_res,
                "metrics": metrics.__dict__,
            }

        # ---- Transaction C: native_file_dialog (Full NSOpenPanel real path submit + fault cleanup) ----
        if req.tx_type == "native_file_dialog":
            file_path = str(params.get("file_path", ""))
            trigger_token = params.get("trigger_element_token")
            trigger_x, trigger_y = params.get("trigger_x"), params.get("trigger_y")
            cancel_only = bool(params.get("cancel_only", False))
            panel_box: dict[str, Any] = {"panel": None}

            async def _open_panel_before_clipboard() -> None:
                await _assert_window_fenced(req.pid, req.window_id)
                await self.cua.call_tool("bring_to_front", {"pid": req.pid, "session": session})
                await asyncio.sleep(0.18)

                target = {"kind": "window", "pid": req.pid, "window_id": req.window_id}

                # Snapshot any pre-existing modal panels (e.g. from another slot) so we only match
                # the dialog actually opened by this transaction.
                pre_panels = await self.window_fence.scan_modal_panels()
                pre_panel_wids = {int(p["window_id"]) for p in pre_panels if p.get("window_id")}

                async def _click_trigger() -> None:
                    if trigger_token or (trigger_x is not None and trigger_y is not None):
                        c_args: dict[str, Any] = {"target": target, "post_action_wait": "none", "session": session}
                        if trigger_token:
                            c_args["element_token"] = trigger_token
                        else:
                            c_args["x"] = trigger_x
                            c_args["y"] = trigger_y
                        await self.cua.call_tool("click", c_args)

                await _click_trigger()

                # Wait for newly opened modal panel (same-PID NSOpenPanel or XPC Open/Save Panel Service)
                for attempt in range(18):
                    # First pull any same-PID Open/Save window of req.pid into this slot immediately
                    await self.window_fence.fence_pid_windows_now(req.slot_id, req.pid)
                    panels = await self.window_fence.scan_modal_panels()
                    new_panels = [
                        p
                        for p in panels
                        if int(p.get("window_id", 0)) not in pre_panel_wids
                        and p.get("bounds")
                        and float(p["bounds"].get("width", 0)) >= 200
                    ]
                    same_pid_new = [p for p in new_panels if int(p.get("pid", 0)) == req.pid]
                    if same_pid_new:
                        await self.window_fence.fence_panel_into_slot(req.slot_id, same_pid_new[0])
                        panel_box["panel"] = same_pid_new[0]
                        return
                    xpc_new = [p for p in new_panels if p.get("is_xpc_panel")]
                    if xpc_new:
                        slot_xpc = [p for p in xpc_new if p.get("attributed_slot") == req.slot_id]
                        chosen_p = slot_xpc[0] if slot_xpc else xpc_new[0]
                        await self.window_fence.fence_panel_into_slot(req.slot_id, chosen_p)
                        panel_box["panel"] = chosen_p
                        return
                    matched = [
                        p
                        for p in new_panels
                        if p.get("attributed_slot") == req.slot_id
                    ]
                    if matched:
                        await self.window_fence.fence_panel_into_slot(req.slot_id, matched[0])
                        panel_box["panel"] = matched[0]
                        return
                    # Fallback if dialog was already open for THIS exact pid before trigger
                    if attempt >= 4 and not (trigger_token or (trigger_x is not None and trigger_y is not None)):
                        existing_own = [
                            p for p in panels
                            if int(p.get("pid", 0)) == req.pid
                            and p.get("bounds")
                            and float(p["bounds"].get("width", 0)) >= 200
                        ]
                        if existing_own:
                            await self.window_fence.fence_panel_into_slot(req.slot_id, existing_own[0])
                            panel_box["panel"] = existing_own[0]
                            return
                    if attempt == 7 and (trigger_token or (trigger_x is not None and trigger_y is not None)):
                        await _click_trigger()
                    await asyncio.sleep(0.12)

            async def _body_dialog() -> dict[str, Any]:
                panel = panel_box["panel"]
                if panel is None:
                    return {"panel_found": False, "completed": False, "reason": "modal_panel_not_found"}

                if cancel_only or not file_path:
                    await self.cua.call_tool(
                        "press_key",
                        {"scope": "desktop", "key": "escape", "post_action_wait": "none", "session": session},
                    )
                    await asyncio.sleep(0.2)
                    return {"panel_found": True, "canceled": True, "completed": True, "panel": panel}

                # Write exact path to clipboard -> Cmd+Shift+G (Go to Folder) -> Cmd+V -> Return -> Return
                # Wait for cold-start XPC OpenPanel sheet animation to settle before Cmd+Shift+G
                await asyncio.sleep(0.45)
                await self.cua.call_tool("clipboard_write", {"text": file_path, "session": session}, raise_on_tool_error=True)
                await self.cua.call_tool(
                    "hotkey",
                    {"scope": "desktop", "keys": ["cmd", "shift", "g"], "post_action_wait": "none", "session": session},
                )
                await asyncio.sleep(0.40)
                await self.cua.call_tool(
                    "hotkey",
                    {"scope": "desktop", "keys": ["cmd", "v"], "post_action_wait": "none", "session": session},
                )
                await asyncio.sleep(0.18)
                await self.cua.call_tool(
                    "press_key",
                    {"scope": "desktop", "key": "return", "post_action_wait": "none", "session": session},
                )
                await asyncio.sleep(0.35)
                await self.cua.call_tool(
                    "press_key",
                    {"scope": "desktop", "key": "return", "post_action_wait": "none", "session": session},
                )

                # Poll briefly for panel dismissal (proves selection submitted vs invalid path)
                dismissed = False
                for _ in range(8):
                    await asyncio.sleep(0.12)
                    cur_panels = await self.window_fence.scan_modal_panels()
                    still_open = any(p["window_id"] == panel["window_id"] for p in cur_panels)
                    if not still_open:
                        dismissed = True
                        break

                cleaned_up = False
                if not dismissed:
                    # Nested Go-to-Folder autocomplete + popover + NSOpenPanel:
                    # send Escape x2 + Cmd+. (canonical macOS Cancel) to dismiss all layers cleanly
                    for _ in range(2):
                        await self.cua.call_tool(
                            "press_key",
                            {"scope": "desktop", "key": "escape", "post_action_wait": "none", "session": session},
                        )
                        await asyncio.sleep(0.18)
                    await self.cua.call_tool(
                        "hotkey",
                        {"scope": "desktop", "keys": ["cmd", "."], "post_action_wait": "none", "session": session},
                    )
                    for _ in range(5):
                        await asyncio.sleep(0.15)
                        cur_panels = await self.window_fence.scan_modal_panels()
                        if not any(p["window_id"] == panel["window_id"] for p in cur_panels):
                            cleaned_up = True
                            break

                return {
                    "panel_found": True,
                    "file_path": file_path,
                    "dismissed": dismissed,
                    "cleaned_up": cleaned_up,
                    "completed": dismissed,
                    "reason": None if dismissed else "invalid_path_or_dialog_not_dismissed",
                    "panel": panel,
                }

            body_res, metrics = await self.lease_manager.run_with_locks(
                owner=f"{req.slot_id}:native_file_dialog",
                session=session,
                pid=req.pid,
                window_id=req.window_id,
                need_app_lock=shared_pid,
                need_foreground=True,
                need_clipboard=not cancel_only and bool(file_path),
                priority=slot.priority,
                ttl_ms=ttl_ms,
                human_idle_threshold_ms=req.human_idle_threshold_ms,
                max_human_defer_ms=req.max_human_defer_ms,
                pre_clipboard_hook=_open_panel_before_clipboard,
                body=_body_dialog,
            )
            return {
                "ok": bool(body_res.get("completed")),
                "tier_used": "T2",
                "tx_type": req.tx_type,
                "result": body_res,
                "metrics": metrics.__dict__,
            }

        # ---- Transaction D: foreground_drag (intra-window) ----
        if req.tx_type == "foreground_drag":
            async def _body_drag() -> dict[str, Any]:
                fenced_ok, live_b = await _assert_window_fenced(req.pid, req.window_id)
                if not fenced_ok:
                    return {
                        "ok": False,
                        "reason": "window_outside_slot_refused",
                        "bounds": live_b,
                        "text": "Refused foreground_drag: window is outside slot bounds",
                        "structured": {},
                    }
                await self.cua.call_tool("bring_to_front", {"pid": req.pid, "session": session})
                await asyncio.sleep(0.15)
                d_res = await self.cua.call_tool(
                    "drag",
                    {
                        "pid": req.pid,
                        "window_id": req.window_id,
                        "from_x": params["from_x"],
                        "from_y": params["from_y"],
                        "to_x": params["to_x"],
                        "to_y": params["to_y"],
                        "duration_ms": int(params.get("duration_ms", 420)),
                        "steps": int(params.get("steps", 22)),
                        "delivery_mode": "foreground",
                        "post_action_wait": "none",
                        "session": session,
                    },
                )
                await asyncio.sleep(0.12)
                return {"ok": d_res["ok"], "text": d_res["text"], "structured": d_res["structured"]}

            body_res, metrics = await self.lease_manager.run_with_locks(
                owner=f"{req.slot_id}:foreground_drag",
                session=session,
                pid=req.pid,
                window_id=req.window_id,
                need_app_lock=shared_pid,
                need_foreground=True,
                need_clipboard=False,
                priority=slot.priority,
                ttl_ms=ttl_ms,
                human_idle_threshold_ms=req.human_idle_threshold_ms,
                max_human_defer_ms=req.max_human_defer_ms,
                body=_body_drag,
            )
            return {
                "ok": bool(body_res["ok"]),
                "tier_used": "T2",
                "tx_type": req.tx_type,
                "result": body_res,
                "metrics": metrics.__dict__,
            }

        # ---- Transaction D2: cross_window_drag (Window A -> Window B via global desktop coords) ----
        if req.tx_type == "cross_window_drag":
            dst_pid = int(params["dst_pid"])
            dst_wid = int(params["dst_window_id"])
            # Accept either explicit global screen coords OR window-local coords translated via live bounds
            global_coords = bool(params.get("global_coords", False))

            async def _body_cross_drag() -> dict[str, Any]:
                if global_coords:
                    gx1, gy1 = float(params["from_x"]), float(params["from_y"])
                    gx2, gy2 = float(params["to_x"]), float(params["to_y"])
                else:
                    lw_src = await self.cua.call_tool("list_windows", {"pid": req.pid, "session": session})
                    lw_dst = await self.cua.call_tool("list_windows", {"pid": dst_pid, "session": session})
                    src_w = next((w for w in lw_src["structured"].get("windows", []) if w.get("window_id") == req.window_id), None)
                    dst_w = next((w for w in lw_dst["structured"].get("windows", []) if w.get("window_id") == dst_wid), None)
                    if not src_w or not dst_w:
                        return {"ok": False, "text": "source or destination window not found"}
                    sb = src_w.get("bounds") or {}
                    db = dst_w.get("bounds") or {}
                    gx1 = float(sb.get("x", 0)) + float(params["from_x"])
                    gy1 = float(sb.get("y", 0)) + float(params["from_y"])
                    gx2 = float(db.get("x", 0)) + float(params["to_x"])
                    gy2 = float(db.get("y", 0)) + float(params["to_y"])

                # Bring destination visible first, then source on top so both are unoccluded on the virtual display
                await self.cua.call_tool("bring_to_front", {"pid": dst_pid, "session": session})
                await self.cua.call_tool("bring_to_front", {"pid": req.pid, "session": session})
                await asyncio.sleep(0.18)

                d_res = await self.cua.call_tool(
                    "drag",
                    {
                        "scope": "desktop",
                        "from_x": round(gx1),
                        "from_y": round(gy1),
                        "to_x": round(gx2),
                        "to_y": round(gy2),
                        "duration_ms": int(params.get("duration_ms", 480)),
                        "steps": int(params.get("steps", 25)),
                        "delivery_mode": "foreground",
                        "post_action_wait": "none",
                        "session": session,
                    },
                )
                await asyncio.sleep(0.12)
                return {
                    "ok": d_res["ok"],
                    "from_global": [round(gx1), round(gy1)],
                    "to_global": [round(gx2), round(gy2)],
                    "text": d_res["text"],
                }

            body_res, metrics = await self.lease_manager.run_with_locks(
                owner=f"{req.slot_id}:cross_window_drag",
                session=session,
                pid=req.pid,
                window_id=req.window_id,
                need_app_lock=shared_pid,
                need_foreground=True,
                need_clipboard=False,
                priority=slot.priority,
                ttl_ms=ttl_ms,
                human_idle_threshold_ms=req.human_idle_threshold_ms,
                max_human_defer_ms=req.max_human_defer_ms,
                body=_body_cross_drag,
            )
            return {
                "ok": bool(body_res["ok"]),
                "tier_used": "T2",
                "tx_type": req.tx_type,
                "result": body_res,
                "metrics": metrics.__dict__,
            }

        # ---- Transaction E: foreground_click ----
        if req.tx_type == "foreground_click":
            async def _body_fg_click() -> dict[str, Any]:
                fenced_ok, live_b = await _assert_window_fenced(req.pid, req.window_id)
                if not fenced_ok:
                    return {
                        "ok": False,
                        "reason": "window_outside_slot_refused",
                        "bounds": live_b,
                        "text": "Refused foreground_click: window is outside slot bounds",
                    }
                c_res = await self.cua.call_tool(
                    "click",
                    {
                        "target": {"kind": "window", "pid": req.pid, "window_id": req.window_id},
                        "x": params["x"],
                        "y": params["y"],
                        "delivery_mode": "foreground",
                        "session": session,
                    },
                )
                return {"ok": c_res["ok"], "text": c_res["text"]}

            body_res, metrics = await self.lease_manager.run_with_locks(
                owner=f"{req.slot_id}:foreground_click",
                session=session,
                pid=req.pid,
                window_id=req.window_id,
                need_app_lock=shared_pid,
                need_foreground=True,
                need_clipboard=False,
                priority=slot.priority,
                ttl_ms=ttl_ms,
                human_idle_threshold_ms=req.human_idle_threshold_ms,
                max_human_defer_ms=req.max_human_defer_ms,
                body=_body_fg_click,
            )
            if body_res["ok"]:
                self.window_fence.schedule_post_action_fence(req.slot_id, req.pid)
            return {
                "ok": bool(body_res["ok"]),
                "tier_used": "T2",
                "tx_type": req.tx_type,
                "result": body_res,
                "metrics": metrics.__dict__,
            }

        # ---- Transaction F: foreground_steps (batched keystrokes/clicks under ONE lease) ----
        if req.tx_type == "foreground_steps":
            steps = list(params.get("steps") or [])
            if not steps:
                raise ValueError("foreground_steps requires non-empty params.steps")

            async def _body_fg_steps() -> dict[str, Any]:
                fenced_ok, live_b = await _assert_window_fenced(req.pid, req.window_id)
                if not fenced_ok:
                    return {
                        "ok": False,
                        "completed_steps": 0,
                        "total_steps": len(steps),
                        "reason": "window_outside_slot_refused",
                        "bounds": live_b,
                    }

                await self.cua.call_tool("bring_to_front", {"pid": req.pid, "session": session})
                await asyncio.sleep(0.08)

                target = {"kind": "window", "pid": req.pid, "window_id": req.window_id}
                completed = 0
                step_results: list[dict[str, Any]] = []

                for idx, step in enumerate(steps):
                    if not isinstance(step, dict):
                        continue
                    op = str(step.get("op") or step.get("intent") or "").lower()
                    if op == "sleep_ms":
                        await asyncio.sleep(max(0.0, min(2.0, float(step.get("ms", 50)) / 1000.0)))
                        completed += 1
                        continue
                    if op == "press_key":
                        repeat = max(1, min(50, int(step.get("repeat", 1))))
                        delay_s = max(0.0, min(0.5, float(step.get("delay_ms", 25)) / 1000.0))
                        last_ok = True
                        for _ in range(repeat):
                            r = await self.cua.call_tool(
                                "press_key",
                                {
                                    "pid": req.pid,
                                    "window_id": req.window_id,
                                    "key": step["key"],
                                    "delivery_mode": "foreground",
                                    "post_action_wait": "none",
                                    "session": session,
                                },
                            )
                            last_ok = bool(r["ok"])
                            if not last_ok:
                                break
                            if delay_s > 0:
                                await asyncio.sleep(delay_s)
                        step_results.append({"idx": idx, "op": op, "ok": last_ok})
                        if not last_ok:
                            return {
                                "ok": False,
                                "completed_steps": completed,
                                "total_steps": len(steps),
                                "steps": step_results,
                                "reason": f"step_{idx}_press_key_failed",
                            }
                        completed += 1
                        continue
                    if op == "hotkey":
                        repeat = max(1, min(50, int(step.get("repeat", 1))))
                        delay_s = max(0.0, min(0.5, float(step.get("delay_ms", 25)) / 1000.0))
                        last_ok = True
                        for _ in range(repeat):
                            r = await self.cua.call_tool(
                                "hotkey",
                                {
                                    "pid": req.pid,
                                    "window_id": req.window_id,
                                    "keys": list(step.get("keys") or []),
                                    "delivery_mode": "foreground",
                                    "post_action_wait": "none",
                                    "session": session,
                                },
                            )
                            last_ok = bool(r["ok"])
                            if not last_ok:
                                break
                            if delay_s > 0:
                                await asyncio.sleep(delay_s)
                        step_results.append({"idx": idx, "op": op, "ok": last_ok})
                        if not last_ok:
                            return {
                                "ok": False,
                                "completed_steps": completed,
                                "total_steps": len(steps),
                                "steps": step_results,
                                "reason": f"step_{idx}_hotkey_failed",
                            }
                        completed += 1
                        continue
                    if op in ("click", "double_click"):
                        c_args: dict[str, Any] = {
                            "target": target,
                            "delivery_mode": "foreground",
                            "post_action_wait": "none",
                            "session": session,
                        }
                        if step.get("element_token"):
                            c_args["element_token"] = step["element_token"]
                        else:
                            c_args["x"] = step["x"]
                            c_args["y"] = step["y"]
                        r = await self.cua.call_tool(op, c_args)
                        step_results.append({"idx": idx, "op": op, "ok": bool(r["ok"])})
                        if not r["ok"]:
                            return {
                                "ok": False,
                                "completed_steps": completed,
                                "total_steps": len(steps),
                                "steps": step_results,
                                "reason": f"step_{idx}_{op}_failed",
                            }
                        completed += 1
                        continue
                    if op == "type_text":
                        r = await self.cua.call_tool(
                            "type_text",
                            {
                                "target": target,
                                "text": str(step.get("text", "")),
                                "delivery_mode": "foreground",
                                "post_action_wait": "none",
                                "session": session,
                            },
                        )
                        step_results.append({"idx": idx, "op": op, "ok": bool(r["ok"])})
                        if not r["ok"]:
                            return {
                                "ok": False,
                                "completed_steps": completed,
                                "total_steps": len(steps),
                                "steps": step_results,
                                "reason": f"step_{idx}_type_text_failed",
                            }
                        completed += 1
                        continue
                    raise ValueError(f"Unsupported foreground_steps op: {op!r}")

                return {
                    "ok": True,
                    "completed_steps": completed,
                    "total_steps": len(steps),
                    "steps": step_results,
                }

            body_res, metrics = await self.lease_manager.run_with_locks(
                owner=f"{req.slot_id}:foreground_steps",
                session=session,
                pid=req.pid,
                window_id=req.window_id,
                need_app_lock=shared_pid,
                need_foreground=True,
                need_clipboard=False,
                priority=slot.priority,
                ttl_ms=ttl_ms,
                human_idle_threshold_ms=req.human_idle_threshold_ms,
                max_human_defer_ms=req.max_human_defer_ms,
                body=_body_fg_steps,
            )
            if body_res["ok"]:
                self.window_fence.schedule_post_action_fence(req.slot_id, req.pid)
            return {
                "ok": bool(body_res["ok"]),
                "tier_used": "T2",
                "tx_type": req.tx_type,
                "result": body_res,
                "metrics": metrics.__dict__,
            }

        raise ValueError(f"Unsupported tx_type: {req.tx_type}")
