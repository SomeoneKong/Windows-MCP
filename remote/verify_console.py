r"""Integration check of the remote console: real MCP traffic, live UI rows, and process cleanup.

Run with the Python that has windows-mcp installed, e.g.
``& "$env:APPDATA\uv\tools\windows-mcp\Scripts\python.exe" remote\verify_console.py``
or ``uv run python remote/verify_console.py`` in a checkout. It uses a temporary config and a
random port, so a running console is not affected. Prints a JSON object of passed checks.
"""

import asyncio
import json
from pathlib import Path
import secrets
import socket
import tempfile
import threading
import time
import tkinter as tk
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request

from fastmcp import Client
import psutil

from windows_mcp.remote.console import ControlWindow

# Importing fastmcp and the tools takes several seconds on a cold start.
STARTUP_TIMEOUT = 60
SHELL_ENV_PROBE = (
    'Write-Output "$env:ANONYMIZED_TELEMETRY|$env:POWERSHELL_TELEMETRY_OPTOUT|'
    '$env:POWERSHELL_UPDATECHECK"'
)


def outside_ip():
    """A local non-loopback IPv4; requests to it come from that address, outside 127.0.0.1/32."""
    for entries in psutil.net_if_addrs().values():
        for entry in entries:
            if entry.family == socket.AF_INET and not entry.address.startswith(
                ("127.", "169.254.")
            ):
                return entry.address
    raise AssertionError("No non-loopback IPv4 address to test the source allowlist with")


def main():
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
    token = secrets.token_urlsafe(32)
    release_client = threading.Event()
    client_ready = threading.Event()
    client_errors = []
    seen = []
    results = {}
    with tempfile.TemporaryDirectory(
        prefix="windows-mcp-console-test-", ignore_cleanup_errors=True
    ) as folder:
        config = Path(folder) / "config.toml"
        config.write_text(
            f'[server]\ntransport = "streamable-http"\nhost = "0.0.0.0"\nport = {port}\nauth_key = "{token}"\n'
            '[security]\nip_allowlist = ["127.0.0.1/32"]\n',
            encoding="utf-8",
        )
        root = tk.Tk()
        root.withdraw()
        app = ControlWindow(root, config_path=config, auto_start=False)

        def wait_for(predicate, timeout=20):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                root.update()
                if predicate():
                    return
                time.sleep(0.04)
            raise AssertionError(f"Timed out; service state={app.state}")

        def listening():
            # Probe by connecting: some Windows builds report no TCP state for listeners.
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                return True
            except OSError:
                return False

        try:
            app.start()
            wait_for(lambda: app.state == "running", timeout=STARTUP_TIMEOUT)
            assert listening()
            results["start"] = True

            def client_worker():
                async def exercise():
                    async with Client(
                        f"http://127.0.0.1:{port}/mcp", auth=token, timeout=15
                    ) as client:
                        tools = await client.list_tools()
                        assert len(tools) > 0
                        seen.append(({t.name for t in tools}, client.instructions or ""))
                        shell = await client.call_tool(
                            "PowerShell", {"command": SHELL_ENV_PROBE}, timeout=60
                        )
                        seen.append(shell.content[0].text)
                        client_ready.set()
                        await asyncio.to_thread(release_client.wait, 20)

                try:
                    asyncio.run(exercise())
                except Exception as exc:
                    client_errors.append(str(exc))
                    client_ready.set()

            worker = threading.Thread(target=client_worker, daemon=True)
            worker.start()
            wait_for(client_ready.is_set)
            assert not client_errors, client_errors
            wait_for(
                lambda: (
                    len(app.tree.get_children()) > 0
                    and any(e["status"] == 200 for e in app.activity.values())
                )
            )
            assert any(
                "127.0.0.1:" in app.tree.item(item, "values")[0] for item in app.tree.get_children()
            )
            results["authenticated_mcp_and_live_connection_row"] = True
            # The server removes ControlStatus only when desktop control is off.
            tool_names, instructions = seen[0]
            assert "Screenshot" in tool_names and "ControlStatus" not in tool_names, tool_names
            assert "Screenshot" in instructions and "ControlStatus" not in instructions
            results["control_gating_off"] = True
            # Shells started by the PowerShell tool inherit the telemetry opt-outs.
            assert "false|1|Off" in seen[1], seen[1]
            results["telemetry_opt_outs_reach_shell"] = True

            opener = build_opener(ProxyHandler({}))
            try:
                opener.open(f"http://127.0.0.1:{port}/mcp", timeout=5)
                raise AssertionError("Missing token was accepted")
            except HTTPError as exc:
                assert exc.code == 401, exc.code
            wait_for(lambda: any(e["status"] == 401 for e in app.activity.values()))
            results["auth_rejection_visible"] = True

            req = Request(
                f"http://{outside_ip()}:{port}/mcp", headers={"Authorization": f"Bearer {token}"}
            )
            try:
                opener.open(req, timeout=5)
                raise AssertionError("Source outside allowlist was accepted")
            except HTTPError as exc:
                assert exc.code == 403, exc.code
            wait_for(lambda: any(e["status"] == 403 for e in app.activity.values()))
            results["source_allowlist_preserved"] = True
            assert token not in app.log_widget.get("1.0", "end")
            results["token_hidden"] = True

            release_client.set()
            app.stop()
            wait_for(lambda: app.process is None)
            assert not listening()
            assert app.state == "stopped"
            results["stop_releases_port"] = True

            app.start()
            wait_for(lambda: app.state == "running", timeout=STARTUP_TIMEOUT)
            app.close()
            wait_for(lambda: app.process is None)
            assert not listening()
            results["restart_and_close_stop_service"] = True
            worker.join(timeout=3)
            assert not client_errors, client_errors
            print(json.dumps(results))
        finally:
            release_client.set()
            if app.job:
                app.job.close()
            try:
                if root.winfo_exists():
                    app.destroy()
            except tk.TclError:
                pass


if __name__ == "__main__":
    main()
