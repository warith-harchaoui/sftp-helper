"""SFTP Helper: Model Context Protocol (MCP) surface.

A thin adapter that exposes the FastAPI app from :mod:`sftp_helper.api` as MCP
tools, so any MCP-aware host (an agent runtime, an IDE integration, a custom
shell) can call the sftp-helper operations (upload, download, delete, exists,
dir-exists, list, remote-stat, mkdir, normalize-path, strip-path, tempfile,
health) as first-class tools, against the single SFTP target the server was
started with. Strict host-key verification stays on always; credentials are
loaded once at server start and never accepted in a request body, see
:mod:`sftp_helper.api`. ``/show-credentials`` stays an HTTP-only route: it is
deliberately left out of the MCP tools, so an agent cannot read the host,
login or key path back.
Uses `fastmcp` (https://github.com/tadata-org/fastmcp): one wrapper
publishes the whole existing HTTP surface, so the routes are never duplicated.

Install the extra to pull in ``fastmcp``::

    pip install "sftp-helper[mcp]"

Then run the server (HTTP API + MCP endpoint at ``/mcp``)::

    sftp-helper-mcp                 # console entry point
    python -m sftp_helper.mcp       # equivalent

Author
------
Warith HARCHAOUI, Ph.D. — https://linkedin.com/in/warith-harchaoui/
"""

from __future__ import annotations

import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

try:
    from fastmcp import FastMCP
    from fastmcp.server.providers.openapi import MCPType
except ImportError as exc:  # pragma: no cover - exercised only without the extra
    _msg = 'The MCP surface needs the [mcp] extra: pip install "sftp-helper[mcp]"'
    # Run as the console script, a traceback would bury this one useful line;
    # a library import keeps the ImportError its callers catch.
    if os.path.basename(sys.argv[0]).startswith("sftp-helper-mcp"):
        raise SystemExit(_msg) from None
    raise ImportError(_msg) from exc

from fastapi.routing import APIRoute

# Reuse the exact same FastAPI app: MCP is a thin wrapper on top, no new routes.
from sftp_helper.api import app

# Routes that must never become MCP tools. ``/show-credentials`` returns the
# host, login and key path (password masked): fine for the operator on the
# loopback HTTP API, not something to hand an agent. The operation id is read
# off the route rather than hard-coded, so renaming the handler cannot quietly
# re-expose it.
_HTTP_ONLY_PATHS = {"/show-credentials"}
_EXCLUDED_OPERATIONS = [
    route.operation_id or route.unique_id
    for route in app.routes
    if isinstance(route, APIRoute) and route.path in _HTTP_ONLY_PATHS
]

# Publish every other HTTP endpoint (upload / download / delete / exists /
# list / mkdir / ...) as an MCP tool.
_EXCLUDED_SET = set(_EXCLUDED_OPERATIONS)
mcp = FastMCP.from_fastapi(
    app=app,
    name="sftp-helper",
    instructions=(
        "sftp-helper MCP tools: upload, download, delete, exists, dir-exists, "
        "list, remote-stat, mkdir, normalize-path, strip-path, tempfile and "
        "health against a single SFTP target reached via the system OpenSSH "
        "client, with strict host-key verification always on. Credentials are "
        "fixed server-side at start time — no MCP tool call accepts or "
        "exposes them."
    ),
    route_map_fn=lambda route, _t: (
        MCPType.EXCLUDE if route.operation_id in _EXCLUDED_SET else MCPType.TOOL
    ),
)
_mcp_app = mcp.http_app(path="/mcp", json_response=True)
_orig_lifespan = app.router.lifespan_context


@asynccontextmanager
async def _mcp_lifespan(target_app: Any) -> AsyncIterator[None]:
    """Run the API's own lifespan and FastMCP's together, the MCP one inside.

    FastMCP's session manager only starts in its app's lifespan, which a mounted
    sub-app never gets: without this wrapper ``/mcp`` has no session manager
    to serve its requests.
    """
    async with _orig_lifespan(target_app), _mcp_app.lifespan(target_app):
        yield


app.router.lifespan_context = _mcp_lifespan
for _route in _mcp_app.routes:
    app.router.routes.append(_route)


def main(argv: list[str] | None = None) -> None:
    """Console entry point (``sftp-helper-mcp``): serve the API + MCP endpoint.

    Boots the FastAPI app (now serving both the plain HTTP routes and the
    ``/mcp`` MCP endpoint) with uvicorn in a single worker.
    Local-first: binds to loopback by default (override with ``--host`` /
    ``--port`` or ``SFTP_HELPER_HOST`` / ``SFTP_HELPER_PORT``). A click command,
    so ``--help`` answers instead of starting the server.
    """
    import click

    @click.command(context_settings={"help_option_names": ["-h", "--help"]})
    @click.option("--host", envvar="SFTP_HELPER_HOST", default="127.0.0.1", show_default=True)
    @click.option("--port", envvar="SFTP_HELPER_PORT", default=8007, type=int, show_default=True)
    def serve(host: str, port: int) -> None:
        """Serve the SFTP Helper HTTP API and its MCP endpoint (/mcp)."""
        import uvicorn

        print(f"SFTP Helper API + MCP -> http://{host}:{port}  (MCP at /mcp)")
        uvicorn.run(app, host=host, port=port, workers=1)

    serve.main(args=argv, prog_name="sftp-helper-mcp")


if __name__ == "__main__":  # pragma: no cover
    main()
