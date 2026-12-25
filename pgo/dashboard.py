"""Minimal Open-Core status page for AgentDock Core (Apache-2.0)."""

from __future__ import annotations

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" /><meta name="viewport" content="width=device-width,initial-scale=1" />
<title>AgentDock Core</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, sans-serif; max-width: 680px; margin: 60px auto; padding: 0 20px; background: #f5f5f7; color: #1d1d1f; }
  .card { background: #fff; border-radius: 14px; padding: 28px; box-shadow: 0 4px 18px rgba(0,0,0,0.06); }
  code { background: #f0f0f3; padding: 2px 6px; border-radius: 5px; }
  a { color: #007aff; text-decoration: none; }
</style>
</head>
<body>
  <div class="card">
    <h1>AgentDock Core (Apache-2.0)</h1>
    <p>Local virtual display gateway is running. Connect any MCP client or query <code>/health</code> and <code>/doctor</code>.</p>
    <p>Looking for the native macOS menu-bar popover, live aspect-ratio previews, 1-click Borrow &amp; Auto-Return HUD, 30 FPS live zoom, and Feishu/WeCom/Bark alerts? Upgrade to <strong>AgentDock Pro</strong>.</p>
  </div>
</body>
</html>
"""
