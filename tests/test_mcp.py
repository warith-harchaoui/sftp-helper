"""
Smoke test for the MCP surface (`sftp_helper.mcp`).

Gated on the ``mcp`` extra (FastAPI + fastmcp). Importing `sftp_helper.mcp`
mounts an MCP endpoint onto the FastAPI app; we check the endpoint is wired
and that the HTTP API keeps serving alongside it, using only ``/health``
(no live SFTP server needed — same constraint as ``test_api.py``). Skips
cleanly when the extra isn't installed, so the default suite is unaffected.

Usage Example
-------------
>>> #   pytest tests/test_mcp.py

Author
------
Warith Harchaoui, Ph.D. — https://linkedin.com/in/warith-harchaoui/
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("fastmcp")
httpx = pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from sftp_helper import mcp as mcp_module  # noqa: E402  (import mounts MCP on the app)


def test_mcp_endpoint_is_mounted() -> None:
    """Importing the module publishes an `/mcp` endpoint named 'sftp-helper'."""
    paths = {r.path for r in mcp_module.app.routes}
    assert any("/mcp" in p for p in paths), paths
    assert mcp_module.mcp.name == "sftp-helper"


def test_api_still_served_next_to_mcp() -> None:
    """The FastAPI routes still work once the MCP endpoint is mounted."""
    with TestClient(mcp_module.app) as client:
        res = client.get("/health")
        assert res.status_code == 200 and res.json()["status"] == "ok"


def test_main_reads_host_port_env_and_calls_uvicorn_run(monkeypatch) -> None:
    """``main()`` resolves ``SFTP_HELPER_HOST``/``_PORT`` and hands the same
    ``app`` (HTTP + MCP) to uvicorn — mocked so this never actually binds a
    socket."""
    import uvicorn

    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: calls.append((a, k)))
    monkeypatch.setenv("SFTP_HELPER_HOST", "0.0.0.0")
    monkeypatch.setenv("SFTP_HELPER_PORT", "9000")

    # A click command: an explicit empty argv keeps pytest's own arguments out
    # of it, and click ends a finished run with SystemExit(0).
    with pytest.raises(SystemExit) as exit_info:
        mcp_module.main([])
    assert exit_info.value.code == 0

    (call,) = calls
    _args, kwargs = call
    assert kwargs["host"] == "0.0.0.0"
    assert kwargs["port"] == 9000
    assert kwargs["workers"] == 1


def test_show_credentials_is_not_an_mcp_tool() -> None:
    """The description promises no MCP tool exposes the credentials, so
    ``/show-credentials`` (host, login, key path) stays an HTTP-only route:
    it must not be published as a tool, while the HTTP route keeps working."""
    import asyncio

    names = {tool.name for tool in asyncio.run(mcp_module.mcp.list_tools())}
    assert not any("show_credentials" in n for n in names), names
    # Every other route is still a tool: the exclusion is surgical.
    assert any("strip_path" in n for n in names), names
    assert any("upload" in n for n in names), names
    paths = {getattr(r, "path", None) for r in mcp_module.app.routes}
    assert "/show-credentials" in paths
