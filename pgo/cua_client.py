"""Async JSON-RPC 2.0 stdio client for `cua-driver mcp`.

Maintains a single persistent `cua-driver mcp` subprocess connected to the signed
CuaDriver.app daemon so multiple concurrent async tasks can multiplex tool calls
without subprocess-per-call overhead while preserving persistent sessions (e.g.
`pgo-infra-pool` for virtual display ownership).
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from typing import Any

logger = logging.getLogger(__name__)


class CuaDriverError(RuntimeError):
    """Raised when cua-driver returns a JSON-RPC or tool-level error."""

    def __init__(self, message: str, *, code: Any = None, payload: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.payload = payload


class CuaMCPClient:
    """Persistent async client talking to `cua-driver mcp` over stdio JSON-RPC."""

    def __init__(
        self,
        binary: str | None = None,
        socket_path: str | None = None,
        extra_args: list[str] | None = None,
    ) -> None:
        self.binary = binary or shutil.which("cua-driver") or str(Path.home() / ".local/bin/cua-driver")
        self.socket_path = socket_path
        self.extra_args = extra_args or []
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._start_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._started = False
        self._stderr_tail: list[str] = []

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None and self._started

    async def start(self) -> dict[str, Any]:
        if self.is_running:
            return {"status": "already_running"}
        async with self._start_lock:
            if self.is_running:
                return {"status": "already_running"}

            cmd = [self.binary, "mcp"]
            if self.socket_path:
                cmd.extend(["--socket", self.socket_path])
            cmd.extend(self.extra_args)

            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=32 * 1024 * 1024,  # Allow large base64 screenshots in responses
            )
            self._reader_task = asyncio.create_task(self._read_stdout_loop(), name="cua-mcp-stdout")
            self._stderr_task = asyncio.create_task(self._read_stderr_loop(), name="cua-mcp-stderr")

            init_resp = await self._send_request(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "pgo", "version": "0.1.0"},
                },
                timeout=20.0,
            )
            await self._send_notification("notifications/initialized", {})
            self._started = True
            return init_resp

    async def close(self) -> None:
        self._started = False
        proc = self._proc
        self._proc = None
        if proc is not None and proc.returncode is None:
            try:
                if proc.stdin and not proc.stdin.is_closing():
                    proc.stdin.close()
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except Exception:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    proc.kill()

        for task in (self._reader_task, self._stderr_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._reader_task = None
        self._stderr_task = None

        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(CuaDriverError("CuaMCPClient closed"))
        self._pending.clear()

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
        raise_on_tool_error: bool = False,
    ) -> dict[str, Any]:
        """Invoke an MCP tool and return a normalized dict with structuredContent + text."""
        if not self.is_running:
            await self.start()

        raw = await self._send_request(
            "tools/call",
            {"name": name, "arguments": arguments or {}},
            timeout=timeout,
        )
        is_error = bool(raw.get("isError", False))
        structured = raw.get("structuredContent")
        texts: list[str] = []
        images: list[dict[str, Any]] = []
        for item in raw.get("content", []):
            if isinstance(item, dict):
                if item.get("type") == "text":
                    texts.append(str(item.get("text", "")))
                elif item.get("type") == "image":
                    images.append(
                        {
                            "mimeType": item.get("mimeType"),
                            "size_b64": len(item.get("data", "")),
                        }
                    )
        text = "\n".join(texts).strip()
        result: dict[str, Any] = {
            "ok": not is_error,
            "is_error": is_error,
            "text": text,
            "structured": structured if isinstance(structured, dict) else {},
            "images": images,
            "raw": raw,
        }
        if is_error and raise_on_tool_error:
            code = result["structured"].get("code")
            raise CuaDriverError(text or f"Tool {name} failed", code=code, payload=result)
        return result

    async def _send_notification(self, method: str, params: dict[str, Any]) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        payload = json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n"
        async with self._write_lock:
            self._proc.stdin.write(payload.encode("utf-8"))
            await self._proc.stdin.drain()

    async def _send_request(
        self, method: str, params: dict[str, Any], *, timeout: float
    ) -> dict[str, Any]:
        assert self._proc is not None and self._proc.stdin is not None
        loop = asyncio.get_running_loop()
        req_id = self._next_id
        self._next_id += 1
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut

        payload = (
            json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}) + "\n"
        )
        try:
            async with self._write_lock:
                self._proc.stdin.write(payload.encode("utf-8"))
                await self._proc.stdin.drain()
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError as exc:
            self._pending.pop(req_id, None)
            raise CuaDriverError(
                f"cua-driver MCP request {method} timed out after {timeout}s",
                code="timeout",
            ) from exc
        except Exception:
            self._pending.pop(req_id, None)
            raise

    async def _read_stdout_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while True:
                line = await self._proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    logger.debug("Non-JSON stdout from cua-driver mcp: %s", text[:200])
                    continue
                req_id = msg.get("id")
                if req_id is None:
                    continue
                fut = self._pending.pop(req_id, None)
                if fut is None or fut.done():
                    continue
                if "error" in msg:
                    err = msg["error"]
                    fut.set_exception(
                        CuaDriverError(
                            err.get("message", "JSON-RPC error"),
                            code=err.get("code"),
                            payload=err,
                        )
                    )
                else:
                    fut.set_result(msg.get("result", {}))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("cua-driver stdout reader crashed: %s", exc)
        finally:
            stderr_hint = " | ".join(self._stderr_tail[-5:])
            err = CuaDriverError(
                f"cua-driver mcp exited unexpectedly (stderr: {stderr_hint})",
                code="eof",
            )
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(err)
            self._pending.clear()

    async def _read_stderr_loop(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        try:
            while True:
                line = await self._proc.stderr.readline()
                if not line:
                    break
                msg = line.decode("utf-8", errors="replace").strip()
                if msg:
                    self._stderr_tail.append(msg)
                    if len(self._stderr_tail) > 50:
                        self._stderr_tail.pop(0)
                    logger.debug("[cua-driver stderr] %s", msg)
        except asyncio.CancelledError:
            raise
