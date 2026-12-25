"""AgentDock Open-Core / Pro license & feature gate manager (Ed25519 Asymmetric).

Tiers:
- `free`: Open-source Apache-2.0 core (up to 2 concurrent virtual display slots).
- `pro`: Paid AgentDock Pro tier (up to 8 concurrent slots, native Liquid Glass
  menu-bar popover, Borrow/Peek + Auto-Return HUD, 30 FPS live zoom, multi-channel
  alerts, visual Zero-Trust policy editor).
- `pro_trial`: Local owner dogfooding mode (`AGENTDOCK_PRO_DEV=1` — default `0` in
  clean release builds, `1` only for explicit local preview).

Offline License Format (payment-processor independent, RFC 8032 Ed25519):
  `ADPRO-<base64url(canonical_json_payload)>.<base64url(ed25519_sig_64)>`

Only the 32-byte PUBLIC key is embedded here. The private signing seed lives
strictly outside all repositories (`~/.agentdock/keys/ed25519_private.hex`).
"""

from __future__ import annotations

import base64
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

from pgo import ed25519

DEFAULT_CONFIG_DIR = Path.home() / ".agentdock"
DEFAULT_LICENSE_PATH = DEFAULT_CONFIG_DIR / "license.json"
DEFAULT_PRIVATE_KEY_PATH = DEFAULT_CONFIG_DIR / "keys" / "ed25519_private.hex"

# Production Ed25519 public key (safe to ship publicly; cannot mint licenses)
DEFAULT_ED25519_PUBLIC_KEY_HEX = "3a9f4653d7c73a4f81e033b0213056a3e95e2b3de397a0d457904d71240dab42"

FREE_MAX_SLOTS = 2
PRO_MAX_SLOTS = 8
DEFAULT_PRO_FEATURES = [
    "menu_bar_popover",
    "human_peek",
    "live_zoom_30fps",
    "multi_channel_alerts",
    "policy_ui",
    "unlimited_slots_8",
]


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * ((4 - len(text) % 4) % 4)
    return base64.urlsafe_b64decode((text + pad).encode("ascii"))


def _load_private_seed(private_seed_hex: str | None = None) -> bytes:
    raw_hex = (
        private_seed_hex
        or os.environ.get("AGENTDOCK_ED25519_PRIVATE_KEY_HEX")
        or ""
    ).strip()
    if not raw_hex and DEFAULT_PRIVATE_KEY_PATH.is_file():
        raw_hex = DEFAULT_PRIVATE_KEY_PATH.read_text(encoding="ascii").strip()
    if not raw_hex:
        raise RuntimeError(
            f"Ed25519 private seed not configured (expected env AGENTDOCK_ED25519_PRIVATE_KEY_HEX or {DEFAULT_PRIVATE_KEY_PATH})"
        )
    seed = bytes.fromhex(raw_hex)
    if len(seed) != 32:
        raise ValueError("Ed25519 private seed must be 32 bytes (64 hex chars)")
    return seed


def _load_public_key(public_key_hex: str | None = None) -> bytes:
    raw_hex = (
        public_key_hex
        or os.environ.get("AGENTDOCK_ED25519_PUBLIC_KEY_HEX")
        or DEFAULT_ED25519_PUBLIC_KEY_HEX
    ).strip()
    pk = bytes.fromhex(raw_hex)
    if len(pk) != 32:
        raise ValueError("Ed25519 public key must be 32 bytes (64 hex chars)")
    return pk


def generate_pro_key(
    *,
    owner: str,
    edition: str = "pro",
    plan: str = "pro_lifetime",
    max_slots: int = PRO_MAX_SLOTS,
    max_devices: int = 3,
    features: list[str] | None = None,
    license_id: str | None = None,
    expires_ts: int | None = None,
    private_seed_hex: str | None = None,
) -> str:
    """Mint an Ed25519-signed offline-verifiable AgentDock Pro license key."""
    seed = _load_private_seed(private_seed_hex)
    now_ts = int(time.time())
    payload: dict[str, Any] = {
        "product": "agentdock-pro",
        "edition": edition,
        "license_id": license_id or f"AD-{uuid.uuid4().hex[:12].upper()}",
        "owner": owner.strip(),
        "plan": plan,
        "max_slots": max(FREE_MAX_SLOTS, int(max_slots)),
        "max_devices": max(1, int(max_devices)),
        "features": list(features if features is not None else DEFAULT_PRO_FEATURES),
        "issued_at": now_ts,
        "expires_at": int(expires_ts) if expires_ts is not None else None,
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode("utf-8")
    body = _b64url_encode(raw)
    sig = ed25519.sign(seed, body.encode("ascii"))
    return f"ADPRO-{body}.{_b64url_encode(sig)}"


def verify_pro_key(key: str, *, public_key_hex: str | None = None) -> tuple[bool, dict[str, Any], str]:
    """Verify an Ed25519-signed AgentDock Pro license key offline.

    Returns `(valid, payload, reason)`.
    """
    cleaned = (key or "").strip()
    if not cleaned.startswith("ADPRO-") or "." not in cleaned:
        return False, {}, "invalid_format"
    parts = cleaned[len("ADPRO-") :].rsplit(".", 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return False, {}, "invalid_format"
    body_part, sig_part = parts
    try:
        pk = _load_public_key(public_key_hex)
        sig = _b64url_decode(sig_part)
    except Exception:
        return False, {}, "invalid_signature"
    if not ed25519.verify(pk, body_part.encode("ascii"), sig):
        return False, {}, "invalid_signature"
    try:
        payload = json.loads(_b64url_decode(body_part).decode("utf-8"))
        if not isinstance(payload, dict):
            return False, {}, "invalid_payload"
    except Exception:
        return False, {}, "corrupt_payload"

    if payload.get("product") not in ("agentdock-pro", None):
        return False, payload, "wrong_product"

    exp = payload.get("expires_at")
    if exp is None:
        exp = payload.get("expires_ts")
    if exp is not None and time.time() > float(exp):
        return False, payload, "expired"
    return True, payload, "ok"


class LicenseManager:
    """Manages AgentDock Free vs Pro feature gating and local license persistence."""

    def __init__(
        self,
        license_path: Path | None = None,
        *,
        public_key_hex: str | None = None,
        dev_pro_enabled: bool | None = None,
    ) -> None:
        self.license_path = license_path or Path(
            os.environ.get("AGENTDOCK_LICENSE_PATH", str(DEFAULT_LICENSE_PATH))
        )
        self._public_key_hex = public_key_hex
        if dev_pro_enabled is None:
            env_val = os.environ.get("AGENTDOCK_PRO_DEV", "0").strip().lower()
            self._dev_pro_enabled = env_val in ("1", "true", "yes")
        else:
            self._dev_pro_enabled = bool(dev_pro_enabled)

        self._key: str | None = None
        self._payload: dict[str, Any] = {}
        self._valid: bool = False
        self._reason: str = "unlicensed"
        self.reload()

    def reload(self) -> dict[str, Any]:
        self._key = None
        self._payload = {}
        self._valid = False
        self._reason = "unlicensed"
        if self.license_path.is_file():
            try:
                data = json.loads(self.license_path.read_text(encoding="utf-8"))
                key = str(data.get("key") or "").strip()
                if key:
                    ok, payload, reason = verify_pro_key(key, public_key_hex=self._public_key_hex)
                    self._key = key
                    self._payload = payload
                    self._valid = ok
                    self._reason = reason
            except Exception as exc:
                self._reason = f"read_error:{exc}"
        return self.status()

    def activate(self, key: str) -> dict[str, Any]:
        ok, payload, reason = verify_pro_key(key, public_key_hex=self._public_key_hex)
        if not ok:
            return {"activated": False, "reason": reason, "status": self.status()}
        self.license_path.parent.mkdir(parents=True, exist_ok=True)
        self.license_path.write_text(
            json.dumps({"key": key.strip(), "activated_ts": int(time.time())}, indent=2),
            encoding="utf-8",
        )
        self._key = key.strip()
        self._payload = payload
        self._valid = True
        self._reason = "ok"
        return {"activated": True, "reason": "ok", "status": self.status()}

    def deactivate(self) -> dict[str, Any]:
        if self.license_path.is_file():
            try:
                self.license_path.unlink()
            except Exception:
                pass
        self._key = None
        self._payload = {}
        self._valid = False
        self._reason = "unlicensed"
        return self.status()

    @property
    def is_pro(self) -> bool:
        return self._valid or self._dev_pro_enabled

    @property
    def tier(self) -> str:
        if self._valid:
            return "pro"
        if self._dev_pro_enabled:
            return "pro_trial"
        return "free"

    @property
    def max_concurrent_slots(self) -> int:
        if self._valid:
            return int(self._payload.get("max_slots", PRO_MAX_SLOTS))
        if self._dev_pro_enabled:
            return PRO_MAX_SLOTS
        return FREE_MAX_SLOTS

    def status(self) -> dict[str, Any]:
        masked = None
        if self._key:
            masked = self._key[:14] + "..." + self._key[-6:] if len(self._key) > 24 else "***"
        return {
            "tier": self.tier,
            "is_pro": self.is_pro,
            "licensed": self._valid,
            "license_id": self._payload.get("license_id"),
            "owner": self._payload.get("owner") or ("Local Preview" if self._dev_pro_enabled else None),
            "plan": self._payload.get("plan") or ("local_preview" if self._dev_pro_enabled else "free"),
            "max_concurrent_slots": self.max_concurrent_slots,
            "max_devices": int(self._payload.get("max_devices", 3)) if self._valid else None,
            "expires_at": self._payload.get("expires_at"),
            "features": {
                "fixed_serial_displays": True,
                "mcp_server": True,
                "human_peek": self.is_pro,
                "multi_channel_alerts": self.is_pro,
                "pro_dashboard": self.is_pro,
            },
            "key_masked": masked,
            "reason": self._reason,
        }
