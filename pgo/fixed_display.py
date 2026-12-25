"""Fixed-identity macOS virtual display manager backed by `pgo/native/pgo_vdisplay`.

Assigns a deterministic (vendorID, productID, serialNum) tuple per PGO slot index so
macOS WindowServer, ColorSync, and BetterDisplay always resolve each slot to the exact
same display UUID across on-demand create/remove cycles and machine reboots.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

PGO_DISPLAY_VENDOR_ID = 0x5047  # "PG"
PGO_DISPLAY_SERIAL_BASE = 0x50474F00  # "PGO\0" + slot_index


def slot_hardware_identity(slot_index: int) -> tuple[int, int, int]:
    """Return deterministic (vendor_id, product_id, serial_num) for a 1-based slot index."""
    idx = max(1, int(slot_index))
    return (PGO_DISPLAY_VENDOR_ID, idx, PGO_DISPLAY_SERIAL_BASE + idx)


def default_helper_path() -> Path:
    return Path(__file__).resolve().parent / "native" / "pgo_vdisplay"


class FixedDisplayError(RuntimeError):
    """Raised when the fixed-serial virtual display helper fails."""


class FixedSerialDisplayManager:
    """Async JSON-line client for the long-lived `pgo_vdisplay` native helper."""

    def __init__(self, helper_path: str | Path | None = None, *, rpc_timeout_s: float = 10.0) -> None:
        self.helper_path = Path(helper_path) if helper_path else default_helper_path()
        self.rpc_timeout_s = max(1.0, float(rpc_timeout_s))
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()

    @property
    def is_available(self) -> bool:
        return sys.platform == "darwin" and self.helper_path.is_file()

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def start(self) -> None:
        async with self._lock:
            await self._ensure_started_locked()

    async def _ensure_started_locked(self) -> None:
        if self.is_running:
            return
        if not self.is_available:
            raise FixedDisplayError(f"pgo_vdisplay helper not available at {self.helper_path}")
        self._proc = await asyncio.create_subprocess_exec(
            str(self.helper_path),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        res = await self._rpc_locked({"cmd": "ping"})
        if not res.get("ok"):
            raise FixedDisplayError(f"pgo_vdisplay ping failed: {res}")
        logger.info("FixedSerialDisplayManager started (%s, pid=%s)", self.helper_path, self._proc.pid)

    async def _rpc_locked(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            raise FixedDisplayError("pgo_vdisplay process is not running")
        line = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        self._proc.stdin.write(line)
        await self._proc.stdin.drain()
        raw = await asyncio.wait_for(self._proc.stdout.readline(), timeout=self.rpc_timeout_s)
        if not raw:
            rc = self._proc.returncode
            raise FixedDisplayError(f"pgo_vdisplay exited unexpectedly (rc={rc})")
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise FixedDisplayError(f"Invalid JSON from pgo_vdisplay: {raw!r}") from exc
        if not isinstance(data, dict):
            raise FixedDisplayError(f"Unexpected response from pgo_vdisplay: {data!r}")
        return data

    async def _call(self, payload: dict[str, Any]) -> dict[str, Any]:
        async with self._lock:
            await self._ensure_started_locked()
            res = await self._rpc_locked(payload)
            if not res.get("ok"):
                raise FixedDisplayError(str(res.get("error") or res))
            return res

    async def create_display(
        self,
        *,
        slot_index: int,
        name: str,
        width: int,
        height: int,
    ) -> dict[str, Any]:
        vendor_id, product_id, serial_num = slot_hardware_identity(slot_index)
        return await self._call(
            {
                "cmd": "create",
                "name": name,
                "width": int(width),
                "height": int(height),
                "vendor_id": vendor_id,
                "product_id": product_id,
                "serial_num": serial_num,
                "hi_dpi": 0,
            }
        )

    async def remove_display(self, display_id: int) -> dict[str, Any]:
        return await self._call({"cmd": "remove", "display_id": int(display_id)})

    async def list_displays(self) -> list[dict[str, Any]]:
        res = await self._call({"cmd": "list"})
        displays = res.get("displays", [])
        return displays if isinstance(displays, list) else []

    async def close(self) -> None:
        async with self._lock:
            proc = self._proc
            self._proc = None
            if proc is None:
                return
            try:
                if proc.stdin and not proc.stdin.is_closing():
                    proc.stdin.close()
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except Exception:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
