"""Real-time telemetry collector and macOS system resource sampler for PGO."""

from __future__ import annotations

import os
import re
import statistics
import subprocess
import time
from collections import deque
from typing import Any


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return round(s[idx], 1)


def sample_macos_resources() -> dict[str, Any]:
    """Sample WindowServer RSS/CPU, PGO RSS, Electron RSS, and macOS memory pressure."""
    out: dict[str, Any] = {
        "ts": time.time(),
        "windowserver_rss_mb": None,
        "windowserver_cpu_pct": None,
        "pgo_rss_mb": None,
        "electron_procs": 0,
        "electron_rss_mb": 0.0,
        "memory_pressure_level": "unknown",
        "memory_pressure_code": None,
        "host_ram_total_mb": None,
        "host_ram_compressed_mb": None,
        "host_ram_free_mb": None,
    }

    # 1. sysctl memory pressure level (1=Normal, 2=Warn, 4=Critical) & total RAM
    try:
        lvl = int(
            subprocess.check_output(
                ["sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
                stderr=subprocess.DEVNULL,
                timeout=1.0,
            ).decode().strip()
        )
        out["memory_pressure_code"] = lvl
        out["memory_pressure_level"] = {1: "Normal", 2: "Warn", 4: "Critical"}.get(lvl, f"Level-{lvl}")
    except Exception:
        pass

    try:
        mem_bytes = int(
            subprocess.check_output(
                ["sysctl", "-n", "hw.memsize"], stderr=subprocess.DEVNULL, timeout=1.0
            ).decode().strip()
        )
        out["host_ram_total_mb"] = round(mem_bytes / (1024 * 1024), 1)
    except Exception:
        pass

    # 2. vm_stat page summary
    try:
        vm = subprocess.check_output(["vm_stat"], stderr=subprocess.DEVNULL, timeout=1.0).decode("utf-8", errors="replace")
        pg_m = re.search(r"page size of (\d+) bytes", vm)
        page_sz = int(pg_m.group(1)) if pg_m else 16384

        def _pages(label: str) -> int:
            m = re.search(rf"{re.escape(label)}:\s+(\d+)\.", vm)
            return int(m.group(1)) if m else 0

        free_pages = _pages("Pages free") + _pages("Pages speculative")
        comp_pages = _pages("Pages occupied by compressor")
        out["host_ram_free_mb"] = round((free_pages * page_sz) / (1024 * 1024), 1)
        out["host_ram_compressed_mb"] = round((comp_pages * page_sz) / (1024 * 1024), 1)
    except Exception:
        pass

    # 3. Process RSS/CPU via `ps` (may be blocked inside strict sandbox, works cleanly on host)
    try:
        my_pid = os.getpid()
        ps_out = subprocess.check_output(
            ["ps", "-Ao", "pid=,rss=,pcpu=,comm="],
            stderr=subprocess.DEVNULL,
            timeout=1.5,
        ).decode("utf-8", errors="replace")
        e_rss_kb = 0
        e_cnt = 0
        for line in ps_out.splitlines():
            parts = line.strip().split(None, 3)
            if len(parts) < 4:
                continue
            pid_s, rss_s, cpu_s, comm = parts
            try:
                pid_i = int(pid_s)
                rss_kb = int(rss_s)
                cpu_f = float(cpu_s)
            except ValueError:
                continue
            base = os.path.basename(comm)
            if base == "WindowServer":
                out["windowserver_rss_mb"] = round(rss_kb / 1024.0, 1)
                out["windowserver_cpu_pct"] = round(cpu_f, 1)
            if pid_i == my_pid:
                out["pgo_rss_mb"] = round(rss_kb / 1024.0, 1)
            if "Electron" in base:
                e_cnt += 1
                e_rss_kb += rss_kb
        out["electron_procs"] = e_cnt
        out["electron_rss_mb"] = round(e_rss_kb / 1024.0, 1)
    except Exception:
        pass

    return out


class TelemetryCollector:
    """In-memory rolling latency, throughput, and event ring buffer."""

    def __init__(self, *, max_samples: int = 500, max_events: int = 60) -> None:
        self.started_ts = time.time()
        self._fast_ms: deque[float] = deque(maxlen=max_samples)
        self._clip_hold_ms: deque[float] = deque(maxlen=max_samples)
        self._fg_hold_ms: deque[float] = deque(maxlen=max_samples)
        self._events: deque[dict[str, Any]] = deque(maxlen=max_events)

        self.total_actions = 0
        self.total_ok = 0
        self.total_failed = 0
        self.fast_path_count = 0
        self.slow_path_count = 0
        self._per_slot: dict[str, dict[str, Any]] = {}

    def record(
        self,
        *,
        slot_id: str,
        op: str,
        tier: str,
        ok: bool,
        latency_ms: float,
        hold_ms: float | None = None,
        lock_kind: str | None = None,
        detail: str | None = None,
    ) -> None:
        self.total_actions += 1
        if ok:
            self.total_ok += 1
        else:
            self.total_failed += 1

        if tier in ("T0", "T1"):
            self.fast_path_count += 1
            self._fast_ms.append(latency_ms)
        else:
            self.slow_path_count += 1
            if hold_ms is not None:
                if lock_kind == "clipboard":
                    self._clip_hold_ms.append(hold_ms)
                elif lock_kind == "foreground":
                    self._fg_hold_ms.append(hold_ms)

        st = self._per_slot.setdefault(
            slot_id,
            {"actions": 0, "ok": 0, "failed": 0, "last_op": None, "last_ts": 0.0},
        )
        st["actions"] += 1
        if ok:
            st["ok"] += 1
        else:
            st["failed"] += 1
        st["last_op"] = op
        st["last_ts"] = time.time()

        self._events.appendleft(
            {
                "ts": round(time.time(), 2),
                "slot_id": slot_id,
                "op": op,
                "tier": tier,
                "ok": ok,
                "latency_ms": round(latency_ms, 1),
                "hold_ms": round(hold_ms, 1) if hold_ms is not None else None,
                "detail": detail,
            }
        )

    def snapshot(self) -> dict[str, Any]:
        fast_list = list(self._fast_ms)
        clip_list = list(self._clip_hold_ms)
        fg_list = list(self._fg_hold_ms)
        uptime_s = round(time.time() - self.started_ts, 1)
        success_rate = round((self.total_ok / self.total_actions) * 100.0, 2) if self.total_actions else 100.0
        return {
            "uptime_s": uptime_s,
            "total_actions": self.total_actions,
            "total_ok": self.total_ok,
            "total_failed": self.total_failed,
            "success_rate_pct": success_rate,
            "fast_path_count": self.fast_path_count,
            "slow_path_count": self.slow_path_count,
            "latency_ms": {
                "fast_path_p50": _percentile(fast_list, 50),
                "fast_path_p95": _percentile(fast_list, 95),
                "clipboard_hold_p50": _percentile(clip_list, 50),
                "clipboard_hold_p95": _percentile(clip_list, 95),
                "clipboard_hold_avg": round(statistics.mean(clip_list), 1) if clip_list else 0.0,
                "foreground_hold_p50": _percentile(fg_list, 50),
                "foreground_hold_p95": _percentile(fg_list, 95),
            },
            "per_slot": dict(self._per_slot),
            "recent_events": list(self._events)[:25],
            "system": sample_macos_resources(),
        }
