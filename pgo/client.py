"""Async Python HTTP Client for Parallel GUI Orchestrator (PGO)."""

from __future__ import annotations

from typing import Any
import httpx


class PGOClient:
    """Thin async client for the PGO FastAPI server (default http://127.0.0.1:18765)."""

    def __init__(self, base_url: str = "http://127.0.0.1:18765", *, timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self._http = httpx.AsyncClient(base_url=self.base_url, timeout=timeout)

    async def close(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> "PGOClient":
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()

    async def health(self) -> dict[str, Any]:
        r = await self._http.get("/health")
        r.raise_for_status()
        return r.json()

    async def metrics(self) -> dict[str, Any]:
        r = await self._http.get("/metrics")
        r.raise_for_status()
        return r.json()

    async def get_slot_thumbnail(self, slot_id: str) -> bytes:
        r = await self._http.get(f"/slots/{slot_id}/thumbnail")
        r.raise_for_status()
        return r.content

    async def escalate_slot(
        self,
        slot_id: str,
        reason: str,
        *,
        detail: str | None = None,
        pid: int | None = None,
        window_id: int | None = None,
    ) -> dict[str, Any]:
        r = await self._http.post(
            "/slots/escalate",
            json={"slot_id": slot_id, "reason": reason, "detail": detail, "pid": pid, "window_id": window_id},
        )
        r.raise_for_status()
        return r.json()

    async def list_takeovers(self, *, pending_only: bool = False) -> list[dict[str, Any]]:
        r = await self._http.get("/takeovers", params={"pending_only": str(pending_only).lower()})
        r.raise_for_status()
        return r.json()["tickets"]

    async def resolve_takeover(
        self,
        ticket_id: str,
        *,
        action: str = "resume",
        note: str | None = None,
        close_apps: bool = False,
    ) -> dict[str, Any]:
        r = await self._http.post(
            f"/takeovers/{ticket_id}/resolve",
            json={"action": action, "note": note, "close_apps": close_apps},
        )
        r.raise_for_status()
        return r.json()

    async def wait_for_takeover(self, ticket_id: str, *, timeout_s: float = 30.0) -> dict[str, Any]:
        r = await self._http.get(f"/takeovers/{ticket_id}/wait", params={"timeout_s": timeout_s})
        r.raise_for_status()
        return r.json()

    async def list_slots(self) -> list[dict[str, Any]]:
        r = await self._http.get("/slots")
        r.raise_for_status()
        return r.json()["slots"]

    async def allocate_slot(
        self,
        task_id: str,
        *,
        priority: int = 0,
        preferred_slot_id: str | None = None,
        width: int | None = None,
        height: int | None = None,
        keep_alive: bool = False,
        idle_timeout_s: float | None = None,
        close_apps_on_reclaim: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "task_id": task_id,
            "priority": priority,
            "preferred_slot_id": preferred_slot_id,
            "keep_alive": keep_alive,
            "close_apps_on_reclaim": close_apps_on_reclaim,
        }
        if width is not None:
            payload["width"] = width
        if height is not None:
            payload["height"] = height
        if idle_timeout_s is not None:
            payload["idle_timeout_s"] = idle_timeout_s
        r = await self._http.post("/slots/allocate", json=payload)
        r.raise_for_status()
        return r.json()

    async def heartbeat_slot(self, slot_id: str) -> dict[str, Any]:
        r = await self._http.post(f"/slots/{slot_id}/heartbeat")
        r.raise_for_status()
        return r.json()

    async def set_keep_alive(
        self,
        slot_id: str,
        *,
        keep_alive: bool | None = None,
        idle_timeout_s: float | None = None,
        close_apps_on_reclaim: bool | None = None,
    ) -> dict[str, Any]:
        r = await self._http.post(
            f"/slots/{slot_id}/keep_alive",
            json={
                "keep_alive": keep_alive,
                "idle_timeout_s": idle_timeout_s,
                "close_apps_on_reclaim": close_apps_on_reclaim,
            },
        )
        r.raise_for_status()
        return r.json()

    async def reap_slots(self) -> dict[str, Any]:
        r = await self._http.post("/slots/reap")
        r.raise_for_status()
        return r.json()

    async def release_slot(
        self,
        slot_id: str,
        *,
        close_apps: bool = False,
        stow_windows: bool = True,
        handoff_to_main: bool = False,
    ) -> dict[str, Any]:
        r = await self._http.post(
            "/slots/release",
            json={
                "slot_id": slot_id,
                "close_apps": close_apps,
                "stow_windows": stow_windows,
                "handoff_to_main": handoff_to_main,
            },
        )
        r.raise_for_status()
        return r.json()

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
    ) -> dict[str, Any]:
        r = await self._http.post(
            "/slots/bind_app",
            json={
                "slot_id": slot_id,
                "bundle_id": bundle_id,
                "name": name,
                "pid": pid,
                "additional_arguments": additional_arguments or [],
                "creates_new_application_instance": creates_new_application_instance,
                "window_width": window_width,
                "window_height": window_height,
            },
        )
        r.raise_for_status()
        return r.json()

    async def observe(
        self,
        slot_id: str,
        pid: int,
        window_id: int,
        *,
        query: str | None = None,
        since: str | None = None,
        max_elements: int = 250,
        include_screenshot: bool = True,
        screenshot_out_file: str | None = None,
    ) -> dict[str, Any]:
        r = await self._http.post(
            "/slots/observe",
            json={
                "slot_id": slot_id,
                "pid": pid,
                "window_id": window_id,
                "query": query,
                "since": since,
                "max_elements": max_elements,
                "include_screenshot": include_screenshot,
                "screenshot_out_file": screenshot_out_file,
            },
        )
        r.raise_for_status()
        return r.json()

    async def act(
        self,
        slot_id: str,
        pid: int,
        window_id: int,
        intent: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        payload = {"slot_id": slot_id, "pid": pid, "window_id": window_id, "intent": intent, **kwargs}
        r = await self._http.post("/slots/act", json=payload)
        r.raise_for_status()
        return r.json()

    async def run_critical_tx(
        self,
        slot_id: str,
        tx_type: str,
        pid: int,
        window_id: int,
        params: dict[str, Any] | None = None,
        *,
        ttl_ms: int | None = None,
        human_idle_threshold_ms: float | None = None,
        max_human_defer_ms: float | None = None,
    ) -> dict[str, Any]:
        r = await self._http.post(
            "/slots/critical_tx",
            json={
                "slot_id": slot_id,
                "tx_type": tx_type,
                "pid": pid,
                "window_id": window_id,
                "params": params or {},
                "ttl_ms": ttl_ms,
                "human_idle_threshold_ms": human_idle_threshold_ms,
                "max_human_defer_ms": max_human_defer_ms,
            },
        )
        r.raise_for_status()
        return r.json()
