"""Child process of the remote console: ``windows-mcp serve`` with request events and a stop command.

Usage: ``python -m windows_mcp.remote.server <config.toml>``

Prints one ``@@WINDOWS_MCP_EVENT@@{json}`` line per event (starting, ready, request, error) on
stdout, and shuts down gracefully when ``stop`` arrives on stdin or stdin closes.

Sets the defaults in ``ENV_DEFAULTS`` unless the environment already has a value: no
telemetry or update checks, no desktop control coordination, no screenshot flash. Without
desktop control, the ControlStatus tool and the instructions about releasing control are
removed.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import msvcrt
import os
from pathlib import Path
import sys
import threading
import time

import pywintypes
import win32file
import win32pipe

EVENT_PREFIX = "@@WINDOWS_MCP_EVENT@@"
CONTROL_TOOL = "ControlStatus"
# Applied with setdefault, so a value already in the environment wins. Processes the
# server starts (such as the shells of the PowerShell tool) inherit them.
ENV_DEFAULTS = {
    # Windows-MCP's PostHog telemetry.
    "ANONYMIZED_TELEMETRY": "false",
    # A person at the target opens the console to hand the desktop to the remote agent,
    # so the server runs without ownership gating: no consent countdown, no takeover by
    # physical input, no input blocking and no control indicator. The environment
    # variable outranks [control] enabled in config.toml.
    "WINDOWS_MCP_CONTROL": "false",
    # The border flash after each screenshot; "0" shows it.
    "WINDOWS_MCP_DISABLE_FLASH": "1",
    # PowerShell 7, which the PowerShell tool prefers, sends startup and usage telemetry
    # to Microsoft and checks for new releases unless these are set before it starts.
    "POWERSHELL_TELEMETRY_OPTOUT": "1",
    "POWERSHELL_UPDATECHECK": "Off",
    # fastmcp asks PyPI for a newer release when it prints its startup banner.
    "FASTMCP_CHECK_FOR_UPDATES": "off",
}
_output_lock = threading.Lock()


def emit(event: str, **fields) -> None:
    with _output_lock:
        print(EVENT_PREFIX + json.dumps({"event": event, **fields}), flush=True)


class RequestMonitor:
    """Observe response metadata without reading credentials or request bodies."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        peer = scope.get("client") or ("unknown", 0)
        started = time.monotonic()

        async def monitored_send(message):
            if message["type"] == "http.response.start":
                emit(
                    "request",
                    ip=str(peer[0]),
                    port=int(peer[1]),
                    method=scope.get("method", ""),
                    path=scope.get("path", ""),
                    status=message["status"],
                    elapsed_ms=round((time.monotonic() - started) * 1000),
                    timestamp=time.time(),
                )
            await send(message)

        await self.app(scope, receive, monitored_send)


def strip_control_guidance(instructions: str) -> str:
    """Drop the instructions bullet that names ControlStatus, in any language.

    A bullet is a line starting with "- " plus its indented continuation lines. Every
    translation keeps tool names verbatim, so the bullet is found by the tool name.
    """
    kept: list[str] = []
    bullet: list[str] = []

    def flush() -> None:
        if not any(CONTROL_TOOL in line for line in bullet):
            kept.extend(bullet)
        bullet.clear()

    for line in instructions.splitlines():
        if line.startswith("- "):
            flush()
            bullet.append(line)
        elif bullet and line.startswith(" ") and line.strip():
            bullet.append(line)
        else:
            flush()
            kept.append(line)
    flush()
    return "\n".join(kept)


def run(config_path: Path) -> None:
    # Before importing windows_mcp and fastmcp, which read some of these at import.
    for name, value in ENV_DEFAULTS.items():
        os.environ.setdefault(name, value)

    import uvicorn
    from starlette.middleware import Middleware
    from windows_mcp import __main__ as windows_main

    stop_requested = threading.Event()
    command_handle = msvcrt.get_osfhandle(sys.stdin.fileno())

    def read_commands():
        try:
            pending = b""
            while True:
                # Poll first so no thread holds a blocking stdin operation while
                # native dependencies inspect inherited Windows handles.
                _, available, _ = win32pipe.PeekNamedPipe(command_handle, 0)
                if not available:
                    time.sleep(0.1)
                    continue
                _, chunk = win32file.ReadFile(command_handle, min(available, 256))
                if not chunk:
                    break
                pending += chunk
                if b"stop\n" in pending.replace(b"\r", b""):
                    break
        except pywintypes.error, OSError:
            pass
        finally:
            stop_requested.set()

    threading.Thread(target=read_commands, daemon=True).start()
    # The hooks below rely on internals of this package (_http_middleware, _mcp,
    # _control_config) and of the locked uvicorn; remote/verify_console.py exercises
    # them after every upstream sync.
    original_middleware = windows_main._http_middleware

    def monitored_middleware(*args, **kwargs):
        return [Middleware(RequestMonitor), *original_middleware(*args, **kwargs)]

    windows_main._http_middleware = monitored_middleware
    original_serve = uvicorn.Server.serve

    async def monitored_serve(server, *args, **kwargs):
        server.config.timeout_graceful_shutdown = 3
        # Tools, filters and the translated text are final once uvicorn starts serving.
        mcp = windows_main._mcp
        if mcp is not None and not windows_main._control_config.enabled:
            # Without control, ControlStatus only reports "disabled" and the advice
            # to release control would cost the agent a pointless call.
            mcp.local_provider.remove_tool(CONTROL_TOOL)
            mcp.instructions = strip_control_guidance(mcp.instructions or "")

        async def watch():
            announced = False
            while not stop_requested.is_set():
                if server.started and not announced:
                    emit("ready", pid=os.getpid())
                    announced = True
                await asyncio.sleep(0.15)
            server.should_exit = True

        watcher = asyncio.create_task(watch())
        try:
            return await original_serve(server, *args, **kwargs)
        finally:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher

    uvicorn.Server.serve = monitored_serve
    emit("starting", pid=os.getpid())
    windows_main.main(
        args=["serve", "--config", str(config_path)],
        standalone_mode=False,
    )


if __name__ == "__main__":
    try:
        run(Path(sys.argv[1]).resolve())
    except Exception as exc:
        emit("error", message=str(exc))
        raise
