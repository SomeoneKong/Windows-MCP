"""Manually started remote access: a local console window that owns a streamable-http server.

``console`` is the window (run with ``pythonw -m windows_mcp.remote.console``); it starts
``server`` as a child process and talks to it over stdin/stdout.
"""
