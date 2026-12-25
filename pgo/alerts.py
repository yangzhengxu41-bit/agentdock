"""Minimal Core alert dispatcher (macOS native notifications only; webhooks are in AgentDock Pro)."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

DEFAULT_ALERTS_PATH = Path.home() / ".agentdock" / "alerts.json"


class AlertDispatcher:
    def __init__(self, config_path: Path | None = None) -> None:
        self.config_path = config_path or DEFAULT_ALERTS_PATH
        self._config: dict[str, Any] = {"enabled": True, "macos_notification": True}
        self._recent: list[dict[str, Any]] = []
        if self.config_path.is_file():
            try:
                raw = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._config.update(raw)
            except Exception:
                pass

    def get_config(self) -> dict[str, Any]:
        return dict(self._config)

    def update_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        self._config.update(updates)
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(json.dumps(self._config, indent=2), encoding="utf-8")
        return dict(self._config)

    def recent_alerts(self, limit: int = 20) -> list[dict[str, Any]]:
        return list(self._recent[-limit:])

    async def notify(self, *, title: str, message: str, level: str = "info", slot_id: str | None = None) -> dict[str, Any]:
        if not self._config.get("enabled", True):
            return {"sent": False, "reason": "alerts_disabled", "channels": {}}
        channels: dict[str, str] = {}
        if self._config.get("macos_notification", True):
            try:
                t = title.replace('"', "'")
                m = message.replace('"', "'")
                subprocess.run(["osascript", "-e", f'display notification "{m}" with title "{t}"'], check=False, timeout=3)
                channels["macos"] = "ok"
            except Exception as exc:
                channels["macos"] = f"err:{exc}"
        ev = {"ts": time.time(), "title": title, "message": message, "level": level, "slot_id": slot_id, "channels": channels}
        self._recent.append(ev)
        self._recent = self._recent[-50:]
        return {"sent": bool(channels), "channels": channels}
