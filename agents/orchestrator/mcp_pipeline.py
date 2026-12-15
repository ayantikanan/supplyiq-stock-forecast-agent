"""The fixed pipeline over MCP: the orchestrator calls each agent's tool directly
at <agent service>/mcp. No language model is involved, so a run spends no tokens
and every step is repeatable. A2A (agents/orchestrator/agent.py) stays for
running one agent on request and for open-ended agent conversations.

PIPELINE_MODE=a2a switches the pipeline back to A2A.
"""
from __future__ import annotations

import os

from agents.common import A2A_PORTS, ROLES
from shared.auth import IdTokenAuth

MODE = os.environ.get("PIPELINE_MODE", "mcp").lower().strip()


def mcp_url(role: str) -> str:
    base = os.environ.get("A2A_BASE", "http://localhost")
    url = os.environ.get(f"{role.upper().replace('-', '_')}_URL", f"{base}:{A2A_PORTS[role]}")
    return url.rstrip("/") + "/mcp"


class McpUnavailable(RuntimeError):
    """The agent's /mcp endpoint could not be reached (e.g. an older agent build)."""


async def call_tool(role: str, run_id: str) -> str:
    """Call one agent's tool over MCP and return its one-line summary."""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    tool = ROLES[role][1]
    try:
        async with streamablehttp_client(mcp_url(role), timeout=30, sse_read_timeout=900,
                                         auth=IdTokenAuth()) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(tool, {"run_id": run_id})
    except Exception as exc:  # noqa: BLE001 - connection / protocol problems
        raise McpUnavailable(f"{ROLES[role][0]} /mcp: {type(exc).__name__}: {exc}") from exc
    text = " ".join(getattr(c, "text", "") for c in (result.content or [])).strip()
    if result.isError:
        raise RuntimeError(f"{ROLES[role][0]}: {text or 'tool error'}")
    return text
