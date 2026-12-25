"""FastAPI HTTP JSON API & Real-Time Dashboard server for PGO (default 127.0.0.1:18765)."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel

from pgo.dashboard import DASHBOARD_HTML
from pgo.models import (
    ActRequest,
    AllocateSlotRequest,
    BindAppRequest,
    CriticalTxRequest,
    EscalateSlotRequest,
    ObserveRequest,
    ReleaseSlotRequest,
    ResolveTakeoverRequest,
    SlotKeepAliveRequest,
)
from pgo.orchestrator import (
    ParallelGUIOrchestrator,
    SlotWaitingHumanError,
    ThumbnailUnavailableError,
)
from pgo.slot_pool import SlotNotFoundError, SlotUnavailableError
from pgo.takeover import TakeoverNotFoundError

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
_log_file = os.environ.get("PGO_LOG_FILE")
if _log_file:
    _fh = RotatingFileHandler(_log_file, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8")
    _fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
    logging.getLogger().addHandler(_fh)


class ActivateLicenseRequest(BaseModel):
    key: str


class UpdateAlertsRequest(BaseModel):
    enabled: bool | None = None
    macos_notification: bool | None = None
    feishu_webhook: str | None = None
    wecom_webhook: str | None = None
    bark_url: str | None = None
    generic_webhook: str | None = None


class UpdatePolicyRequest(BaseModel):
    allow_agent_keep_alive: bool | None = None
    pinned_task_ids: list[str] | None = None


def create_app(orchestrator: ParallelGUIOrchestrator | None = None) -> FastAPI:
    protected_env = os.environ.get("PGO_PROTECTED_APPS")
    protected_apps = (
        {x.strip().lower() for x in protected_env.split(",") if x.strip()}
        if protected_env is not None
        else None
    )
    orch = orchestrator or ParallelGUIOrchestrator(
        slot_count=int(os.environ.get("PGO_SLOT_COUNT", "4")),
        width=int(os.environ.get("PGO_DISPLAY_WIDTH", "1920")),
        height=int(os.environ.get("PGO_DISPLAY_HEIGHT", "1080")),
        lock_resolution=os.environ.get("PGO_LOCK_RESOLUTION", "1").lower() not in ("0", "false", "no"),
        display_backend=os.environ.get("PGO_DISPLAY_BACKEND", "fixed_serial").strip().lower(),
        on_demand=os.environ.get("PGO_ON_DEMAND", "1").lower() not in ("0", "false", "no"),
        stagger_s=float(os.environ.get("PGO_STAGGER_S", "1.2")),
        display_op_spacing_s=float(os.environ.get("PGO_DISPLAY_OP_SPACING_S", "0.8")),
        heartbeat_interval_s=float(os.environ.get("PGO_HEARTBEAT_S", "60.0")),
        patrol_interval_s=float(os.environ.get("PGO_PATROL_S", "0.5")),
        human_idle_threshold_ms=float(os.environ.get("PGO_HUMAN_IDLE_MS", "800.0")),
        max_human_defer_ms=float(os.environ.get("PGO_MAX_HUMAN_DEFER_MS", "3000.0")),
        circuit_breaker_threshold=int(os.environ.get("PGO_CIRCUIT_BREAKER_THRESHOLD", "2")),
        reaper_interval_s=float(os.environ.get("PGO_REAPER_S", "30.0")),
        default_idle_timeout_s=float(os.environ.get("PGO_IDLE_RECLAIM_S", "1800.0")),
        unbound_timeout_s=float(os.environ.get("PGO_UNBOUND_RECLAIM_S", "300.0")),
        dead_pid_grace_s=float(os.environ.get("PGO_DEAD_PID_GRACE_S", "120.0")),
        empty_display_grace_s=float(os.environ.get("PGO_EMPTY_DISPLAY_GRACE_S", "180.0")),
        protected_close_apps=protected_apps,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await orch.start()
        try:
            yield
        finally:
            await orch.stop()

    app = FastAPI(title="Parallel GUI Orchestrator (PGO)", version="0.3.0", lifespan=lifespan)
    app.state.orchestrator = orch

    # ---- Observability & Dashboard ----
    @app.get("/dashboard", response_class=HTMLResponse)
    async def dashboard() -> HTMLResponse:
        return HTMLResponse(content=DASHBOARD_HTML)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return orch.health()

    @app.get("/doctor")
    async def doctor() -> dict[str, Any]:
        return orch.doctor()

    @app.get("/metrics")
    async def metrics() -> dict[str, Any]:
        return orch.metrics()

    # ---- AgentDock Pro: License, Alerts, Human Peek ----
    @app.get("/license")
    async def get_license() -> dict[str, Any]:
        return orch.license.status()

    @app.post("/license/activate")
    async def activate_license(req: ActivateLicenseRequest) -> dict[str, Any]:
        res = orch.license.activate(req.key)
        if not res["activated"]:
            raise HTTPException(status_code=400, detail=f"License activation failed: {res['reason']}")
        return res

    @app.post("/license/deactivate")
    async def deactivate_license() -> dict[str, Any]:
        return {"deactivated": True, "status": orch.license.deactivate()}

    @app.get("/alerts")
    async def get_alerts() -> dict[str, Any]:
        return {"config": orch.alerts.get_config(), "recent": orch.alerts.recent_alerts()}

    @app.post("/alerts")
    async def update_alerts(req: UpdateAlertsRequest) -> dict[str, Any]:
        cfg = orch.alerts.update_config(req.model_dump())
        return {"ok": True, "config": cfg}

    @app.post("/alerts/test")
    async def test_alerts() -> dict[str, Any]:
        return await orch.alerts.notify(
            title="测试通知",
            message="AgentDock Pro 告警通道工作正常！",
            level="info",
        )

    @app.post("/slots/{slot_id}/peek")
    async def peek_slot(slot_id: str) -> dict[str, Any]:
        if not orch.license.is_pro:
            raise HTTPException(status_code=402, detail="Human Peek requires AgentDock Pro")
        try:
            return await orch.peek_slot(slot_id)
        except SlotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/slots/{slot_id}/unpeek")
    async def unpeek_slot(slot_id: str) -> dict[str, Any]:
        try:
            return await orch.unpeek_slot(slot_id)
        except SlotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ---- Slot Pool & Window Fence ----
    @app.get("/slots")
    async def list_slots() -> dict[str, Any]:
        return {"slots": [s.model_dump() for s in orch.slot_pool.list_slots()]}

    @app.get("/slots/{slot_id}/thumbnail")
    async def slot_thumbnail(slot_id: str) -> Response:
        try:
            png = await orch.capture_slot_thumbnail(slot_id)
        except SlotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ThumbnailUnavailableError as exc:
            raise HTTPException(
                status_code=503,
                detail=str(exc),
                headers={"Retry-After": "2"},
            ) from exc
        if png is None:
            raise HTTPException(status_code=404, detail="No active window thumbnail available")
        return Response(content=png, media_type="image/png", headers={"Cache-Control": "no-store"})

    @app.get("/policy")
    async def get_policy() -> dict[str, Any]:
        return orch.policy.get_config()

    @app.post("/policy")
    async def update_policy(
        req: UpdatePolicyRequest,
        x_agentdock_human: str | None = Header(default=None),
    ) -> dict[str, Any]:
        if (x_agentdock_human or "").strip() != "1":
            raise HTTPException(
                status_code=403,
                detail="Updating lease policy requires human owner action (X-AgentDock-Human: 1)",
            )
        cfg = orch.policy.update_config(
            allow_agent_keep_alive=req.allow_agent_keep_alive,
            pinned_task_ids=req.pinned_task_ids,
        )
        return {"ok": True, "policy": cfg}

    @app.post("/slots/allocate")
    async def allocate_slot(
        req: AllocateSlotRequest,
        x_agentdock_human: str | None = Header(default=None),
    ) -> dict[str, Any]:
        try:
            human = (x_agentdock_human or "").strip() == "1"
            slot = await orch.allocate_slot(req, human_override=human)
            return slot.model_dump()
        except SlotUnavailableError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except SlotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/slots/release")
    async def release_slot(req: ReleaseSlotRequest) -> dict[str, Any]:
        try:
            slot = await orch.release_slot(req)
            return {"released": True, "slot": slot.model_dump()}
        except SlotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/slots/{slot_id}/heartbeat")
    async def heartbeat_slot(slot_id: str) -> dict[str, Any]:
        try:
            slot = await orch.heartbeat_slot(slot_id)
            return {"ok": True, "slot": slot.model_dump()}
        except SlotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/slots/{slot_id}/keep_alive")
    async def set_slot_keep_alive(
        slot_id: str,
        req: SlotKeepAliveRequest,
        x_agentdock_human: str | None = Header(default=None),
    ) -> dict[str, Any]:
        try:
            human = (x_agentdock_human or "").strip() == "1"
            slot = await orch.update_slot_keep_alive(slot_id, req, human_override=human)
            return {"ok": True, "slot": slot.model_dump()}
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except SlotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/slots/reap")
    async def reap_slots_now() -> dict[str, Any]:
        reclaimed = await orch.reap_stale_slots_once()
        return {"reclaimed": reclaimed, "count": len(reclaimed)}

    @app.post("/slots/bind_app")
    async def bind_app(req: BindAppRequest) -> dict[str, Any]:
        try:
            return await orch.bind_app(req)
        except SlotWaitingHumanError as exc:
            raise HTTPException(status_code=423, detail=str(exc)) from exc
        except SlotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    # ---- Input Router & Critical Transactions ----
    @app.post("/slots/observe")
    async def observe(req: ObserveRequest) -> dict[str, Any]:
        try:
            return await orch.observe(req)
        except SlotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/slots/act")
    async def act(req: ActRequest) -> dict[str, Any]:
        try:
            return await orch.act(req)
        except SlotWaitingHumanError as exc:
            raise HTTPException(status_code=423, detail=str(exc)) from exc
        except SlotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except TimeoutError as exc:
            raise HTTPException(status_code=504, detail=f"Action timed out: {exc}") from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/slots/critical_tx")
    async def critical_tx(req: CriticalTxRequest) -> dict[str, Any]:
        try:
            return await orch.run_critical_tx(req)
        except SlotWaitingHumanError as exc:
            raise HTTPException(status_code=423, detail=str(exc)) from exc
        except SlotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except TimeoutError as exc:
            raise HTTPException(status_code=504, detail=f"Critical tx timed out: {exc}") from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    # ---- Tier 3: Human Takeover Endpoints ----
    @app.post("/slots/escalate")
    async def escalate_slot(req: EscalateSlotRequest) -> dict[str, Any]:
        try:
            ticket = await orch.escalate_slot(req)
            return ticket.model_dump()
        except SlotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/takeovers")
    async def list_takeovers(pending_only: bool = False) -> dict[str, Any]:
        return {"tickets": [t.model_dump() for t in orch.takeover.list_tickets(pending_only=pending_only)]}

    @app.get("/takeovers/{ticket_id}")
    async def get_takeover(ticket_id: str) -> dict[str, Any]:
        try:
            return orch.takeover.get_ticket(ticket_id).model_dump()
        except TakeoverNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/takeovers/{ticket_id}/screenshot")
    async def get_takeover_screenshot(ticket_id: str) -> FileResponse:
        try:
            tk = orch.takeover.get_ticket(ticket_id)
        except TakeoverNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if not tk.screenshot_path or not Path(tk.screenshot_path).exists():
            raise HTTPException(status_code=404, detail="No takeover screenshot recorded")
        return FileResponse(tk.screenshot_path, media_type="image/png")

    @app.post("/takeovers/{ticket_id}/resolve")
    async def resolve_takeover(ticket_id: str, req: ResolveTakeoverRequest) -> dict[str, Any]:
        try:
            tk = await orch.resolve_takeover(ticket_id, req)
            return tk.model_dump()
        except TakeoverNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/takeovers/{ticket_id}/wait")
    async def wait_takeover(ticket_id: str, timeout_s: float = 30.0) -> dict[str, Any]:
        try:
            tk = await orch.takeover.wait_for_resolution(ticket_id, timeout_s=timeout_s)
            return tk.model_dump()
        except TakeoverNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except TimeoutError as exc:
            raise HTTPException(status_code=504, detail="Timed out waiting for human resolution") from exc

    return app


app = create_app()


def main() -> None:
    host = os.environ.get("PGO_HOST", "127.0.0.1")
    port = int(os.environ.get("PGO_PORT", "18765"))
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
