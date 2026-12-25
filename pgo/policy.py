"""Zero-Trust Agent Leasing Policy Engine for AgentDock.

Prevents external AI agents (Claude, GPT, Cursor, Antigravity, Muse, etc.) from
silently granting themselves permanent `keep_alive=True` virtual displays.

Rules:
- By default (`allow_agent_keep_alive=False`), any AI calling `/slots/allocate`
  with `keep_alive=True` is downgraded to a temporary auto-reclaimable lease
  UNLESS its `task_id` is explicitly in the human owner's `pinned_task_ids` whitelist.
- Only the human owner (via AgentDock Pro UI / menu bar with `human_override=True`
  or by editing `~/.agentdock/policy.json`) can pin a slot as resident.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_POLICY_PATH = Path.home() / ".agentdock" / "policy.json"


class LeasePolicyEngine:
    """Enforces human-controlled resident pinning and temporary AI slot leases."""

    def __init__(
        self,
        policy_path: Path | None = None,
        *,
        allow_agent_keep_alive: bool = False,
        pinned_task_ids: list[str] | None = None,
        max_agent_idle_timeout_s: float = 3600.0,
    ) -> None:
        self.policy_path = policy_path or Path(
            os.environ.get("AGENTDOCK_POLICY_PATH", str(DEFAULT_POLICY_PATH))
        )
        self._config: dict[str, Any] = {
            "allow_agent_keep_alive": bool(allow_agent_keep_alive),
            "pinned_task_ids": list(
                pinned_task_ids if pinned_task_ids is not None else []
            ),
            "max_agent_idle_timeout_s": max(60.0, float(max_agent_idle_timeout_s)),
        }
        self._load()

    def _load(self) -> None:
        if not self.policy_path.is_file():
            return
        try:
            raw = json.loads(self.policy_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if "allow_agent_keep_alive" in raw:
                    self._config["allow_agent_keep_alive"] = bool(raw["allow_agent_keep_alive"])
                if isinstance(raw.get("pinned_task_ids"), list):
                    self._config["pinned_task_ids"] = [
                        str(x).strip() for x in raw["pinned_task_ids"] if str(x).strip()
                    ]
        except Exception as exc:
            logger.warning("Failed loading lease policy from %s: %s", self.policy_path, exc)

    def _save(self) -> None:
        try:
            self.policy_path.parent.mkdir(parents=True, exist_ok=True)
            self.policy_path.write_text(
                json.dumps(self._config, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.warning("Failed saving lease policy to %s: %s", self.policy_path, exc)

    def get_config(self) -> dict[str, Any]:
        return {
            "allow_agent_keep_alive": bool(self._config["allow_agent_keep_alive"]),
            "pinned_task_ids": list(self._config["pinned_task_ids"]),
            "max_agent_idle_timeout_s": float(self._config.get("max_agent_idle_timeout_s", 3600.0)),
        }

    def update_config(
        self,
        *,
        allow_agent_keep_alive: bool | None = None,
        pinned_task_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        if allow_agent_keep_alive is not None:
            self._config["allow_agent_keep_alive"] = bool(allow_agent_keep_alive)
        if pinned_task_ids is not None:
            self._config["pinned_task_ids"] = [str(x).strip() for x in pinned_task_ids if str(x).strip()]
        self._save()
        return self.get_config()

    def is_task_whitelisted(self, task_id: str | None) -> bool:
        if not task_id:
            return False
        return task_id.strip() in self._config["pinned_task_ids"]

    def resolve_allocate_keep_alive(
        self,
        task_id: str,
        requested_keep_alive: bool,
        *,
        human_override: bool = False,
    ) -> tuple[bool, bool]:
        """Return `(effective_keep_alive, was_downgraded)` for an allocation request."""
        if not requested_keep_alive:
            return False, False
        if human_override or self._config["allow_agent_keep_alive"] or self.is_task_whitelisted(task_id):
            return True, False
        logger.warning(
            "LeasePolicy downgraded agent keep_alive=True to temporary lease for task=%r (not in pinned_task_ids)",
            task_id,
        )
        return False, True

    def can_set_keep_alive(
        self,
        task_id: str | None,
        desired_keep_alive: bool,
        *,
        human_override: bool = False,
    ) -> bool:
        """Unpinning (`False`) is always allowed; pinning (`True`) requires human owner or whitelist."""
        if not desired_keep_alive:
            return True
        return bool(
            human_override
            or self._config["allow_agent_keep_alive"]
            or self.is_task_whitelisted(task_id)
        )

    def resolve_idle_timeout(
        self,
        requested_timeout_s: float | None,
        *,
        task_id: str | None = None,
        default_timeout_s: float = 1800.0,
        human_override: bool = False,
    ) -> float | None:
        """Prevent unauthenticated AI agents from disabling auto-reclaim via `idle_timeout_s <= 0` or huge values."""
        if requested_timeout_s is None:
            return None
        val = float(requested_timeout_s)
        if human_override or self._config["allow_agent_keep_alive"] or self.is_task_whitelisted(task_id):
            return max(0.0, val)
        max_cap = float(self._config.get("max_agent_idle_timeout_s", 3600.0))
        if val <= 0:
            logger.warning(
                "LeasePolicy rejected non-positive idle_timeout_s=%s for task=%r; using default %.0fs",
                val,
                task_id,
                default_timeout_s,
            )
            return float(default_timeout_s)
        if val > max_cap:
            logger.warning(
                "LeasePolicy clamped excessive idle_timeout_s=%s -> %.0fs for task=%r",
                val,
                max_cap,
                task_id,
            )
            return max_cap
        return val
