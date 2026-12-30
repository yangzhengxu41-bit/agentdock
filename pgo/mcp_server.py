"""Zero-dependency stdio MCP Server for AgentDock (PGO).

Lets Claude Code, Cursor, Codex, Antigravity, Gemini CLI, and any MCP client
control macOS GUI applications inside isolated fixed-serial virtual displays
with a single config entry:

  {
    "mcpServers": {
      "agentdock": {
        "command": "/path/to/pgo/.venv/bin/python",
        "args": ["-m", "pgo.mcp_server"]
      }
    }
  }
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from typing import Any

_SAFE_SLOT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "agentdock-mcp", "version": "0.4.0"}


def _base_url() -> str:
    return os.environ.get("AGENTDOCK_URL", os.environ.get("PGO_URL", "http://127.0.0.1:18765")).rstrip("/")


def _http_call(method: str, path: str, payload: dict[str, Any] | None = None, timeout: float = 35.0) -> Any:
    url = f"{_base_url()}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} from AgentDock {path}: {body}") from exc
    except Exception as exc:
        raise RuntimeError(f"AgentDock request failed ({path}): {exc}") from exc


TOOLS: list[dict[str, Any]] = [
    {
        "name": "agentdock_health",
        "description": "Check AgentDock gateway health, active virtual display backend, slot summary, and license tier.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "agentdock_doctor",
        "description": "Run AgentDock system doctor (checks cua-driver, fixed-serial virtual display helper, ColorSync profile count, and TCC readiness).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "agentdock_list_slots",
        "description": "List all virtual display slots, bound PIDs, windows, fixed UUIDs, and states.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "agentdock_allocate_slot",
        "description": "Allocate an isolated 1920x1080 virtual display slot on macOS so GUI operations never hijack Display 1.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Short descriptive task identifier."},
                "owner": {"type": "string", "description": "Optional agent/caller display name shown in AgentDock UI (e.g. Claude, Cursor)."},
                "preferred_slot_id": {"type": "string", "description": "Optional slot ID like 'slot-2'."},
                "keep_alive": {"type": "boolean", "description": "Keep slot resident without idle auto-reclaim (default false)."},
                "idle_timeout_s": {"type": "number", "description": "Optional custom idle timeout in seconds."},
                "close_apps_on_reclaim": {"type": "boolean", "description": "Whether to close non-protected apps on auto-reclaim."},
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "agentdock_bind_app",
        "description": "Launch or attach a macOS app into an allocated virtual display slot. Provide at least one of bundle_id, name, or pid.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot_id": {"type": "string"},
                "bundle_id": {"type": "string", "description": "macOS bundle ID, e.g. com.google.Chrome, com.openai.chat."},
                "name": {"type": "string", "description": "Application display name."},
                "pid": {"type": "integer", "description": "Existing process ID."},
                "wait_window_timeout_s": {"type": "number", "description": "Seconds to wait for window (default 8)."},
            },
            "required": ["slot_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "agentdock_observe",
        "description": "Capture accessibility tree and optional screenshot of a window inside an AgentDock virtual display slot.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot_id": {"type": "string"},
                "pid": {"type": "integer"},
                "window_id": {"type": "integer"},
                "include_screenshot": {"type": "boolean", "default": True},
                "screenshot_out_file": {"type": "string", "description": "Absolute path to save PNG screenshot."},
                "max_elements": {"type": "integer", "default": 250},
            },
            "required": ["slot_id", "pid", "window_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "agentdock_act",
        "description": "Perform a background-first GUI action (click, double_click, right_click, type_text, press_key, hotkey, scroll, drag, set_value) inside a slot.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot_id": {"type": "string"},
                "pid": {"type": "integer"},
                "window_id": {"type": "integer"},
                "intent": {
                    "type": "string",
                    "enum": ["click", "double_click", "right_click", "type_text", "press_key", "hotkey", "scroll", "drag", "set_value"],
                },
                "element_token": {"type": "string"},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "to_x": {"type": "number"},
                "to_y": {"type": "number"},
                "text": {"type": "string"},
                "key": {"type": "string"},
                "keys": {"type": "array", "items": {"type": "string"}},
                "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
                "amount": {"type": "integer"},
            },
            "required": ["slot_id", "pid", "window_id", "intent"],
            "additionalProperties": False,
        },
    },
    {
        "name": "agentdock_critical_tx",
        "description": "Execute a lease-protected foreground transaction (foreground_steps, native_file_dialog, clipboard_paste, foreground_click, etc.) with human-idle deference.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot_id": {"type": "string"},
                "tx_type": {
                    "type": "string",
                    "enum": [
                        "clipboard_paste",
                        "context_menu_select",
                        "app_menu_select",
                        "native_file_dialog",
                        "foreground_drag",
                        "cross_window_drag",
                        "foreground_click",
                        "foreground_steps",
                    ],
                },
                "pid": {"type": "integer"},
                "window_id": {"type": "integer"},
                "params": {"type": "object"},
            },
            "required": ["slot_id", "tx_type", "pid", "window_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "agentdock_release_slot",
        "description": "Release an allocated virtual display slot and tear down its virtual display cleanly. By default stows slot windows (hides app if no external Display 1 windows, or minimizes only the slot window) so nothing spills onto Display 1. Set handoff_to_main=true to cleanly center the window on Display 1 for human takeover.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot_id": {"type": "string"},
                "close_apps": {"type": "boolean", "default": False},
                "stow_windows": {"type": "boolean", "default": True},
                "handoff_to_main": {"type": "boolean", "default": False},
            },
            "required": ["slot_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "agentdock_peek_slot",
        "description": "Pro feature: Temporarily pull a slot's app window onto Display 1 for human inspection (action='peek') or return it to its virtual display (action='unpeek').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot_id": {"type": "string"},
                "action": {"type": "string", "enum": ["peek", "unpeek"], "default": "peek"},
            },
            "required": ["slot_id"],
            "additionalProperties": False,
        },
    },
]


def dispatch_tool(name: str, args: dict[str, Any]) -> Any:
    if name == "agentdock_health":
        return _http_call("GET", "/health")
    if name == "agentdock_doctor":
        return _http_call("GET", "/doctor")
    if name == "agentdock_list_slots":
        return _http_call("GET", "/slots")
    if name == "agentdock_allocate_slot":
        return _http_call("POST", "/slots/allocate", args)
    if name == "agentdock_bind_app":
        return _http_call("POST", "/slots/bind_app", args)
    if name == "agentdock_observe":
        return _http_call("POST", "/slots/observe", args)
    if name == "agentdock_act":
        return _http_call("POST", "/slots/act", args)
    if name == "agentdock_critical_tx":
        return _http_call("POST", "/slots/critical_tx", args)
    if name == "agentdock_release_slot":
        return _http_call("POST", "/slots/release", args)
    if name == "agentdock_peek_slot":
        slot_id = str(args["slot_id"])
        if not _SAFE_SLOT_RE.fullmatch(slot_id):
            raise ValueError(f"Invalid slot_id: {slot_id!r}")
        action = str(args.get("action", "peek"))
        endpoint = f"/slots/{slot_id}/unpeek" if action == "unpeek" else f"/slots/{slot_id}/peek"
        return _http_call("POST", endpoint, {})
    raise ValueError(f"Unknown MCP tool: {name}")


def handle_rpc(msg: dict[str, Any]) -> dict[str, Any] | None:
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "notifications/initialized":
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        tname = str(params.get("name") or "")
        targs = params.get("arguments") or {}
        try:
            res = dispatch_tool(tname, targs)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": str(exc)}],
                    "isError": True,
                },
            }
    if req_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            sys.stdout.write(
                json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                + "\n"
            )
            sys.stdout.flush()
            continue
        if not isinstance(msg, dict):
            continue
        resp = handle_rpc(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
