#!/usr/bin/env bash
# AgentDock Core (Apache-2.0) — One-command macOS installer
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

echo "==> [1/3] Checking macOS toolchain..."
command -v clang >/dev/null || { echo "Missing clang. Run: xcode-select --install"; exit 1; }
command -v python3 >/dev/null || { echo "Missing python3."; exit 1; }

echo "==> [2/3] Building fixed-serial virtual display helper (pgo_vdisplay)..."
clang -fobjc-arc -O2 -Wall -Wextra   -framework Foundation -framework CoreGraphics -framework ColorSync   pgo/native/pgo_vdisplay.m -o pgo/native/pgo_vdisplay

echo "==> [3/3] Setting up Python virtual environment..."
if [ ! -d ".venv" ]; then
  python3 -m venv .venv
fi
.venv/bin/pip install -q --upgrade pip || true
.venv/bin/pip install -q -e . || {
  SITE_PKG="$(.venv/bin/python -c 'import site; print(site.getsitepackages()[0])')"
  echo "$ROOT" > "$SITE_PKG/agentdock_pgo.pth"
}

echo ""
echo "AgentDock Core installed!"
echo "  Gateway:    $ROOT/.venv/bin/python -m pgo.server"
echo "  MCP server: $ROOT/.venv/bin/python -m pgo.mcp_server"
echo "  Health:     curl http://127.0.0.1:18765/health"
