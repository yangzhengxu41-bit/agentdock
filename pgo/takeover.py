"""Tier 3: Human Takeover & Circuit Breaker Manager.

Design invariants:
  - NEVER holds any global lock (`FOREGROUND_INPUT_LOCK`, `CLIPBOARD_LOCK`, or
    `APP_INSTANCE_LOCK`) while waiting for a human!
  - Escalates a slot to `WAITING_HUMAN` either explicitly (CAPTCHA, login,
    unrecognized modal) or automatically after `circuit_breaker_threshold`
    (default 2) consecutive critical-section failures/timeouts on that slot.
  - Captures a non-intrusive diagnostic screenshot (`display_only=True`,
    `include_accessibility_tree=False`) so existing AX tokens are preserved.
  - Fires pluggable async notification hooks (local JSONL audit log, optional
    HTTP webhook via `PGO_TAKEOVER_WEBHOOK_URL`, and registered Python hooks).
  - Unblocks peer slots completely; resumes or aborts cleanly when resolved.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal

import httpx

from pgo.cua_client import CuaMCPClient
from pgo.models import SlotState, TakeoverTicket
from pgo.slot_pool import VirtualDisplaySlotPool

logger = logging.getLogger(__name__)

TakeoverHook = Callable[[TakeoverTicket], Awaitable[None]]


class TakeoverNotFoundError(KeyError):
    """Raised when a ticket_id does not exist."""


class TakeoverManager:
    """Manages Tier 3 circuit breaker, human escalation tickets, and notification hooks."""

    def __init__(
        self,
        cua: CuaMCPClient,
        slot_pool: VirtualDisplaySlotPool,
        *,
        artifacts_dir: Path | None = None,
        circuit_breaker_threshold: int = 2,
        webhook_url: str | None = None,
    ) -> None:
        self.cua = cua
        self.slot_pool = slot_pool
        self.artifacts_dir = artifacts_dir or (Path(__file__).resolve().parent.parent / "takeovers")
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.events_log = self.artifacts_dir / "events.jsonl"
        self.circuit_breaker_threshold = circuit_breaker_threshold
        self.webhook_url = webhook_url if webhook_url is not None else os.environ.get("PGO_TAKEOVER_WEBHOOK_URL")

        self._tickets: dict[str, TakeoverTicket] = {}
        self._slot_active_ticket: dict[str, str] = {}
        self._events: dict[str, asyncio.Event] = {}
        self._consecutive_failures: dict[str, int] = {}
        self._hooks: list[TakeoverHook] = []

    def register_hook(self, hook: TakeoverHook) -> None:
        self._hooks.append(hook)

    def record_success(self, slot_id: str) -> None:
        self._consecutive_failures[slot_id] = 0

    async def record_failure(
        self,
        slot_id: str,
        *,
        reason: str,
        detail: str | None = None,
        pid: int | None = None,
        window_id: int | None = None,
    ) -> TakeoverTicket | None:
        """Increment failure streak; auto-escalate to WAITING_HUMAN at circuit breaker threshold."""
        count = self._consecutive_failures.get(slot_id, 0) + 1
        self._consecutive_failures[slot_id] = count
        if count >= self.circuit_breaker_threshold:
            logger.warning(
                "Circuit breaker tripped for %s (%d consecutive failures): %s",
                slot_id,
                count,
                reason,
            )
            return await self.escalate(
                slot_id,
                reason=f"circuit_breaker:{reason}",
                detail=detail or f"{count} consecutive failures",
                pid=pid,
                window_id=window_id,
            )
        return None

    async def escalate(
        self,
        slot_id: str,
        *,
        reason: str,
        detail: str | None = None,
        pid: int | None = None,
        window_id: int | None = None,
    ) -> TakeoverTicket:
        """Transition a slot into WAITING_HUMAN (lock-free), snapshot screenshot, fire hooks."""
        # Idempotent: return existing PENDING ticket if this slot is already escalated
        existing_id = self._slot_active_ticket.get(slot_id)
        if existing_id and existing_id in self._tickets and self._tickets[existing_id].status == "PENDING":
            return self._tickets[existing_id].model_copy(deep=True)

        slot = self.slot_pool.get_slot(slot_id)
        eff_pid = pid if pid is not None else (slot.bound_pids[0] if slot.bound_pids else None)
        eff_wid = window_id
        if eff_wid is None and eff_pid is not None:
            wids = slot.bound_windows.get(eff_pid, [])
            if wids:
                eff_wid = wids[0]

        ticket_id = f"tk-{slot_id}-{uuid.uuid4().hex[:8]}"
        screenshot_path: str | None = None
        if eff_pid is not None and eff_wid is not None and slot.task_session:
            out_file = self.artifacts_dir / f"{ticket_id}.png"
            try:
                res = await self.cua.call_tool(
                    "get_window_state",
                    {
                        "pid": eff_pid,
                        "window_id": eff_wid,
                        "include_accessibility_tree": False,
                        "display_only": True,
                        "include_screenshot": True,
                        "screenshot_out_file": str(out_file),
                        "session": slot.task_session,
                    },
                    timeout=5.0,
                )
                if res["ok"] and out_file.exists():
                    screenshot_path = str(out_file)
            except Exception as exc:
                logger.debug("Takeover screenshot capture skipped for %s: %s", ticket_id, exc)

        await self.slot_pool.set_slot_state(
            slot_id,
            SlotState.WAITING_HUMAN,
            last_error=f"WAITING_HUMAN: {reason}",
        )

        ticket = TakeoverTicket(
            ticket_id=ticket_id,
            slot_id=slot_id,
            task_id=slot.task_id,
            pid=eff_pid,
            window_id=eff_wid,
            reason=reason,
            detail=detail,
            screenshot_path=screenshot_path,
            status="PENDING",
            created_ts=time.time(),
        )
        self._tickets[ticket_id] = ticket
        self._slot_active_ticket[slot_id] = ticket_id
        self._events[ticket_id] = asyncio.Event()
        self._append_event("escalated", ticket)

        # Fire notification hooks asynchronously (bounded timeout, never blocks callers)
        await self._dispatch_hooks(ticket)
        return ticket.model_copy(deep=True)

    async def resolve(
        self,
        ticket_id: str,
        *,
        action: Literal["resume", "abort"] = "resume",
        note: str | None = None,
    ) -> TakeoverTicket:
        ticket = self._tickets.get(ticket_id)
        if ticket is None:
            raise TakeoverNotFoundError(f"Unknown ticket_id: {ticket_id}")
        if ticket.status != "PENDING":
            return ticket.model_copy(deep=True)

        ticket.status = "RESUMED" if action == "resume" else "ABORTED"
        ticket.resolved_ts = time.time()
        ticket.resolution_note = note
        self._consecutive_failures[ticket.slot_id] = 0
        self._slot_active_ticket.pop(ticket.slot_id, None)

        if action == "resume":
            try:
                await self.slot_pool.set_slot_state(ticket.slot_id, SlotState.BOUND, last_error=None)
            except Exception as exc:
                logger.warning("Failed restoring slot %s to BOUND: %s", ticket.slot_id, exc)

        self._append_event(f"resolved_{action}", ticket)
        ev = self._events.get(ticket_id)
        if ev is not None:
            ev.set()
        return ticket.model_copy(deep=True)

    async def wait_for_resolution(
        self, ticket_id: str, *, timeout_s: float | None = None
    ) -> TakeoverTicket:
        ticket = self._tickets.get(ticket_id)
        if ticket is None:
            raise TakeoverNotFoundError(f"Unknown ticket_id: {ticket_id}")
        if ticket.status != "PENDING":
            return ticket.model_copy(deep=True)
        ev = self._events[ticket_id]
        if timeout_s is not None:
            await asyncio.wait_for(ev.wait(), timeout=timeout_s)
        else:
            await ev.wait()
        return self._tickets[ticket_id].model_copy(deep=True)

    def get_ticket(self, ticket_id: str) -> TakeoverTicket:
        ticket = self._tickets.get(ticket_id)
        if ticket is None:
            raise TakeoverNotFoundError(f"Unknown ticket_id: {ticket_id}")
        return ticket.model_copy(deep=True)

    def list_tickets(self, *, pending_only: bool = False) -> list[TakeoverTicket]:
        items = list(self._tickets.values())
        if pending_only:
            items = [t for t in items if t.status == "PENDING"]
        items.sort(key=lambda t: t.created_ts, reverse=True)
        return [t.model_copy(deep=True) for t in items]

    def stats(self) -> dict[str, Any]:
        pending = [t for t in self._tickets.values() if t.status == "PENDING"]
        return {
            "circuit_breaker_threshold": self.circuit_breaker_threshold,
            "webhook_configured": bool(self.webhook_url),
            "registered_hooks": len(self._hooks),
            "pending_count": len(pending),
            "total_tickets": len(self._tickets),
            "consecutive_failures": dict(self._consecutive_failures),
            "pending_tickets": [t.model_dump() for t in pending],
        }

    async def _dispatch_hooks(self, ticket: TakeoverTicket) -> None:
        if self.webhook_url:
            try:
                async with httpx.AsyncClient(timeout=3.0) as client:
                    r = await client.post(self.webhook_url, json=ticket.model_dump())
                    ticket.webhook_dispatched = r.status_code < 400
            except Exception as exc:
                logger.warning("Takeover webhook POST failed (%s): %s", self.webhook_url, exc)

        for hook in list(self._hooks):
            try:
                await asyncio.wait_for(hook(ticket.model_copy(deep=True)), timeout=3.0)
            except Exception as exc:
                logger.warning("Takeover hook failed: %s", exc)

    def _append_event(self, kind: str, ticket: TakeoverTicket) -> None:
        try:
            with self.events_log.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"event": kind, "ts": time.time(), "ticket": ticket.model_dump()}, ensure_ascii=False) + "\n")
        except Exception as exc:
            logger.debug("Takeover JSONL write failed: %s", exc)
