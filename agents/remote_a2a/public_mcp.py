"""Give each agent service a second face: its tool over MCP at <service>/mcp.

An agent service answers A2A at / (a Gemini agent that decides to call its tool)
and, with this, MCP at /mcp (the same tool, called directly: no model, no tokens).
The orchestrator runs the fixed pipeline over /mcp and keeps A2A for open-ended
requests. Used by serve.py for the agent roles.
"""
from __future__ import annotations

from contextlib import AsyncExitStack
from typing import Callable


def mcp_app(name: str, fn: Callable):
    """A Streamable HTTP MCP app serving one tool at /mcp. Host checks are off:
    Cloud Run fronts the service with its own hostname."""
    from mcp.server.fastmcp import FastMCP
    from mcp.server.transport_security import TransportSecuritySettings

    server = FastMCP(f"{name}-tools", streamable_http_path="/mcp", stateless_http=True, json_response=True,
                     transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    server.tool()(fn)
    return server.streamable_http_app()


def with_mcp(a2a_app, mcp):
    """One ASGI app: requests to /mcp go to the MCP app, everything else to A2A.
    The MCP app's lifespan (its session manager) runs alongside the A2A app's."""
    stack = AsyncExitStack()

    async def _start():
        await stack.enter_async_context(mcp.router.lifespan_context(mcp))

    async def _stop():
        await stack.aclose()

    a2a_app.add_event_handler("startup", _start)
    a2a_app.add_event_handler("shutdown", _stop)

    async def app(scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] == "http" and (path == "/mcp" or path.startswith("/mcp/")):
            await mcp(scope, receive, send)
        else:
            await a2a_app(scope, receive, send)

    return app
