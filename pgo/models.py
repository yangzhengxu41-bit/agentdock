"""Shared Pydantic v2 data models for Parallel GUI Orchestrator (PGO)."""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal
from pydantic import BaseModel, Field


class SlotState(str, Enum):
    PROVISIONING = "PROVISIONING"
    IDLE = "IDLE"
    BOUND = "BOUND"
    WAITING_HUMAN = "WAITING_HUMAN"
    DRAINING = "DRAINING"
    FAULTED = "FAULTED"


class DisplayBounds(BaseModel):
    x: float
    y: float
    width: float
    height: float

    def contains_rect(
        self, rx: float, ry: float, rw: float, rh: float, tolerance: float = 8.0
    ) -> bool:
        """Return True ONLY if the entire window rectangle stays inside this display.

        Previously checked only the center point, which allowed a wide modal (e.g. 880px)
        at x=1731 to spill 189px onto the primary display (x<1920) or a tall main window
        at y=323 to spill off-screen without triggering WindowFence recall.
        Left edge uses zero tolerance when `self.x > 0` so not even 1px spills onto the
        primary screen.
        """
        left_tol = 0.0 if self.x > 0 else tolerance
        return (
            rx >= self.x - left_tol
            and ry >= self.y - tolerance
            and (rx + rw) <= self.x + self.width + tolerance
            and (ry + rh) <= self.y + self.height + tolerance
        )


class WindowCapabilityProfile(BaseModel):
    pid: int
    window_id: int
    cdp_bound: bool = False
    cdp_target_id: str | None = None
    cdp_tab_id: str | None = None
    ax_mode: Literal["unknown", "rich", "sparse", "degraded"] = "unknown"
    text_echo_trusted: bool = True
    drag_background_supported: bool = True
    detected_electron: bool = False
    last_probed_ts: float = 0.0


class SlotInfo(BaseModel):
    slot_id: str
    index: int
    display_id: int | None = None
    display_uuid: str | None = None
    display_name: str
    bounds: DisplayBounds | None = None
    state: SlotState = SlotState.PROVISIONING
    task_id: str | None = None
    owner: str | None = None
    app_name: str | None = None
    task_session: str | None = None
    priority: int = 0
    bound_pids: list[int] = Field(default_factory=list)
    bound_windows: dict[int, list[int]] = Field(default_factory=dict)  # pid -> [window_ids]
    keep_alive: bool = False
    idle_timeout_s: float | None = None
    close_apps_on_reclaim: bool = False
    created_ts: float = 0.0
    last_activity_ts: float = 0.0
    empty_since_ts: float | None = None
    last_heartbeat_ts: float = 0.0
    heal_count: int = 0
    last_error: str | None = None


class AllocateSlotRequest(BaseModel):
    task_id: str = Field(..., min_length=1, max_length=64)
    owner: str | None = None
    priority: int = 0
    preferred_slot_id: str | None = None
    width: int | None = None
    height: int | None = None
    keep_alive: bool = False
    idle_timeout_s: float | None = None
    close_apps_on_reclaim: bool = False


class SlotKeepAliveRequest(BaseModel):
    keep_alive: bool | None = None
    idle_timeout_s: float | None = None
    close_apps_on_reclaim: bool | None = None


class ReleaseSlotRequest(BaseModel):
    slot_id: str
    close_apps: bool = False
    stow_windows: bool = True
    handoff_to_main: bool = False


class BindAppRequest(BaseModel):
    slot_id: str
    bundle_id: str | None = None
    name: str | None = None
    pid: int | None = None
    additional_arguments: list[str] = Field(default_factory=list)
    creates_new_application_instance: bool = False
    window_width: int | None = None
    window_height: int | None = None
    wait_window_timeout_s: float = 8.0


class ObserveRequest(BaseModel):
    slot_id: str
    pid: int
    window_id: int
    query: str | None = None
    since: str | None = None
    max_elements: int = 250
    include_screenshot: bool = True
    screenshot_out_file: str | None = None


class ActRequest(BaseModel):
    slot_id: str
    pid: int
    window_id: int
    intent: Literal["click", "double_click", "right_click", "type_text", "press_key", "hotkey", "scroll", "drag", "set_value"]
    element_token: str | None = None
    x: float | None = None
    y: float | None = None
    to_x: float | None = None
    to_y: float | None = None
    text: str | None = None
    key: str | None = None
    keys: list[str] | None = None
    direction: Literal["up", "down", "left", "right"] | None = None
    amount: int | None = None
    allow_slow_path: bool = True
    verify_effect: bool | None = None
    verify_settle_ms: int = 120
    human_idle_threshold_ms: float | None = None
    max_human_defer_ms: float | None = None


class CriticalTxRequest(BaseModel):
    slot_id: str
    tx_type: Literal[
        "clipboard_paste",
        "context_menu_select",
        "app_menu_select",
        "native_file_dialog",
        "foreground_drag",
        "cross_window_drag",
        "foreground_click",
        "foreground_steps",
    ]
    pid: int
    window_id: int
    params: dict[str, Any] = Field(default_factory=dict)
    ttl_ms: int | None = None
    human_idle_threshold_ms: float | None = None
    max_human_defer_ms: float | None = None


class EscalateSlotRequest(BaseModel):
    slot_id: str
    reason: str = Field(..., min_length=1, max_length=120)
    detail: str | None = None
    pid: int | None = None
    window_id: int | None = None


class ResolveTakeoverRequest(BaseModel):
    action: Literal["resume", "abort"] = "resume"
    note: str | None = None
    close_apps: bool = False


class TakeoverTicket(BaseModel):
    ticket_id: str
    slot_id: str
    task_id: str | None = None
    pid: int | None = None
    window_id: int | None = None
    reason: str
    detail: str | None = None
    screenshot_path: str | None = None
    status: Literal["PENDING", "RESUMED", "ABORTED"] = "PENDING"
    created_ts: float
    resolved_ts: float | None = None
    resolution_note: str | None = None
    webhook_dispatched: bool = False
