# AgentDock

**Give your AI agents their own macOS screens — never hijack Display 1 again.**

AgentDock is an Apache-2.0 multi-agent GUI orchestrator for macOS. It creates deterministic, fixed-identity virtual displays on demand, fences every app window and modal dialog inside its assigned slot, exposes a zero-dependency **MCP Server** (Claude Desktop, Cursor, Windsurf, Codex, Antigravity), and enforces a **Zero-Trust AI Lease Policy** so no agent can silently hoard a permanent virtual display.

[Website](https://agentdock.yangzhengxu.com) · [中文文档](./README_CN.md) · [爱发电 (CN)](https://afdian.com/a/agentdock) · [Contributing](./CONTRIBUTING.md) · [Trademarks](./TRADEMARKS.md) · [Security](./SECURITY.md)

<p align="center">
  <img src="./assets/agentdock-demo-25s-en.gif" alt="AgentDock 25-second demo: fixed-UUID macOS virtual displays, 0px window & modal fence, Liquid Glass popover, Borrow & Auto-Return HUD, Zero-Trust leases, and stdio MCP" width="900" />
</p>

---

## Why AgentDock?

When you run multiple GUI agents (or an agent + your own daily work) on a single Mac / Mac mini:

- **No more stolen mouse or focus**: each agent operates inside its own `1920×1080` virtual display placed to the right of your main screen (`y = 0`).
- **No more ColorSync / BetterDisplay UUID explosion**: our lightweight helper (`pgo_vdisplay`) binds deterministic `(vendorID, productID, serialNum)` per slot so macOS always resolves the exact same Display UUID across thousands of create/remove cycles (zero `.icc` bloat).
- **Strict Window & Modal Fence**: 0.5s patrol keeps main windows, child windows, and `NSOpenPanel`/`NSSavePanel` dialogs strictly inside their slot (0px left-edge tolerance onto Display 1).
- **Zero-Trust AI Lease Policy**: by default (`allow_agent_keep_alive=false`), external AIs cannot pin `keep_alive=true` or bypass auto-reclaim with `idle_timeout_s=0`. Non-whitelisted slots auto-reclaim after 30 minutes of inactivity.
- **Tiered Input Router + Global Lease Manager**: AX semantic → background synthetic input → lease-protected foreground transaction with human-idle deference (`800ms`) → Tier 3 human escalation.
- **Zero-Dependency stdio MCP Server**: connect any MCP-capable agent in one JSON block.

## Core (Apache-2.0) vs. Pro

| Capability | AgentDock Core (Free, Apache-2.0) | AgentDock Pro ($29 Early-Bird Lifetime) |
| --- | :---: | :---: |
| Fixed-UUID `1920×1080` virtual displays | ✅ (up to 2 concurrent) | ✅ (up to 8 concurrent) |
| Strict window & modal fence (`0px` leak) | ✅ | ✅ |
| Tiered input router + foreground human-idle lock | ✅ | ✅ |
| Zero-Trust AI lease policy + auto-reclaim | ✅ | ✅ (+ Visual Whitelist UI) |
| Zero-dependency stdio MCP Server + HTTP API | ✅ | ✅ |
| Native macOS Liquid Glass menu-bar popover | — | ✅ |
| Live preview cards (exact app aspect ratio) | — | ✅ |
| 1-click **Borrow to Display 1** (0ms native UX) + Auto-Return HUD | — | ✅ |
| Moderate 30 FPS live zoom lightbox (Esc / click-outside exit) | — | ✅ |
| Multi-channel alerts (Feishu / WeCom / Bark / Webhook) | — | ✅ |

> AgentDock Pro uses **offline RFC 8032 Ed25519 signed license keys** (`ADPRO-...`). No cloud login, no forced telemetry, no DRM phone-home.

## Requirements

- macOS 13+ (tested on Apple Silicon Mac mini, macOS 15+ / 26+)
- Xcode Command Line Tools (`xcode-select --install`) for compiling `pgo_vdisplay`
- Python 3.12+
- [`cua-driver`](https://github.com/trycua/cua) daemon (`CuaDriver.app`) handling Accessibility & ScreenCapture TCC permissions

## Quick Start

```bash
git clone https://github.com/yangzhengxu41-bit/agentdock.git
cd agentdock
./install_core.sh
```

Start the gateway:

```bash
.venv/bin/python -m pgo.server
```

Verify health & diagnostics:

```bash
curl http://127.0.0.1:18765/health
curl http://127.0.0.1:18765/doctor
```

## Connect via MCP (Claude Desktop / Cursor / Windsurf)

Add this block to your MCP configuration (works from any working directory):

```json
{
  "mcpServers": {
    "agentdock": {
      "command": "/ABSOLUTE/PATH/TO/agentdock/.venv/bin/python",
      "args": ["-m", "pgo.mcp_server"]
    }
  }
}
```

## Architecture

```text
AI Clients (Claude / Cursor / Codex / Antigravity / Custom Scripts)
        │  MCP (stdio)  or  HTTP+JSON (127.0.0.1:18765)
        ▼
┌──────────────────────────────────────────────────────────┐
│  AgentDock Gateway (FastAPI + asyncio)                   │
│  ├─ LeasePolicyEngine   (Zero-Trust, clamps idle TTL)    │
│  ├─ SlotPool            (on-demand 1920×1080 slots)      │
│  ├─ WindowFence         (0.5s patrol, modal & child)     │
│  ├─ GlobalLeaseManager  (human-idle deference 800ms)     │
│  └─ InputRouter         (T0 AX → T1 bg → T2 fg → T3)     │
└───────────────┬──────────────────────────┬───────────────┘
                │ JSON-lines               │ MCP / Unix sock
                ▼                          ▼
     pgo_vdisplay (Obj-C)            CuaDriver.app
   CGVirtualDisplay w/ fixed       AX tree, window frames,
   vendor/product/serialNum        input & TCC permissions
```

## Zero-Trust Lease Policy (`~/.agentdock/policy.json`)

```json
{
  "allow_agent_keep_alive": false,
  "pinned_task_ids": ["my-resident-monitor"],
  "max_agent_idle_timeout_s": 3600
}
```

- External AI callers passing `keep_alive: true` for any non-whitelisted `task_id` are automatically downgraded to a temporary auto-reclaimable lease.
- Escalation via `POST /slots/{id}/keep_alive` or policy edits via `POST /policy` return **HTTP 403** unless marked with human owner header `X-AgentDock-Human: 1`.
- Passing `idle_timeout_s: 0` or huge values is clamped to safe bounds.

## Security & Safety

- Binds strictly to `127.0.0.1:18765` (localhost only).
- Never `kill -9` the `cua-driver` daemon (`CuaDriver.app`); it holds active virtual displays.
- Protected everyday apps (`Chrome`, `Safari`, `WeChat`, `Finder`, `Notes`, etc.) are hidden (`Cmd+H`) rather than quit (`Cmd+Q`) when releasing with `close_apps: true`, and any app with windows outside the slot is left completely untouched.

## License

Code in this repository is licensed under the [Apache License, Version 2.0](./LICENSE).  
The names **"AgentDock"** and **"AgentDock Pro"** and associated logos are governed separately by [TRADEMARKS.md](./TRADEMARKS.md).
