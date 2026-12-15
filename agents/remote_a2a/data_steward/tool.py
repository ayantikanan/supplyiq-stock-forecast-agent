"""MCP tool for the Data Steward agent: intake_sheets.

Served over MCP (Streamable HTTP) by this agent's own MCP server on port 9101
(started by agent.py inside the agent's container). Needs: the run's uploaded sheets.
Produces: intake.json."""
from __future__ import annotations

import os
import socket
import time

from engine import intake
from shared import run_store as S


def intake_sheets(run_id: str) -> str:
    """Read and validate every regional forecast sheet for this run, normalise
    the headers, and derive the per-SKU cost reference from the sheet columns."""
    if not S.has_inputs(run_id):
        return f"Cannot run yet: no regional sheets were uploaded for run {run_id}."
    res = intake.run(S.local_input_dir(run_id))
    S.write_json(run_id, "intake.json", {
        "data": S.df_to_obj(res.data),
        "cost_reference": S.df_to_obj(res.cost_reference),
        "usage_summary": S.df_to_obj(res.usage_summary),
        "usage_by_year": S.df_to_obj(res.usage_by_year),
        "issues": res.issues,
        "files_loaded": res.files_loaded,
        "notes": res.notes,
        "llm_calls": res.llm_calls,
    })
    n_regions = res.data["Region"].nunique() if not res.data.empty else 0
    return (f"Intake done: {len(res.files_loaded)} sheet(s), {n_regions} region(s), "
            f"{len(res.data)} rows; cost reference for "
            f"{0 if res.cost_reference.empty else len(res.cost_reference)} SKU(s).")


# ── This agent's own MCP server: Streamable HTTP on its own port ─────────────
# Only this agent's tool is served here. agent.py starts it inside the agent's
# container and connects to MCP_URL; the port is internal to the container.
MCP_HOST = os.environ.get("MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.environ.get("DATA_STEWARD_MCP_PORT", 9101))
MCP_URL = f"http://127.0.0.1:{MCP_PORT}/mcp"

_server_started = False


def mcp_app():
    """The MCP server as a web app: POST/GET http://<host>:{MCP_PORT}/mcp."""
    from mcp.server.fastmcp import FastMCP

    server = FastMCP(
        "data_steward-tools",
        host=MCP_HOST,
        streamable_http_path="/mcp",
        stateless_http=True,      # no session kept between requests
        json_response=True,       # one JSON reply per call (no long-lived stream)
    )
    server.tool()(intake_sheets)
    return server.streamable_http_app()


def start_mcp_server() -> str:
    """Start this tool's MCP server in a background thread (once) and wait until
    it accepts connections. Returns its URL."""
    global _server_started
    if not _server_started:
        import threading

        import uvicorn

        config = uvicorn.Config(mcp_app(), host=MCP_HOST, port=MCP_PORT, log_level="warning")
        threading.Thread(target=uvicorn.Server(config).run, daemon=True,
                         name="data_steward-mcp").start()
        _server_started = True
        deadline = time.time() + 15
        while True:
            try:
                socket.create_connection(("127.0.0.1", MCP_PORT), timeout=1).close()
                break
            except OSError:
                if time.time() > deadline:
                    raise RuntimeError(f"data_steward MCP server did not start on port {MCP_PORT}")
                time.sleep(0.1)
    return MCP_URL


if __name__ == "__main__":
    # Run only the tool server:  python -m agents.remote_a2a.data_steward.tool
    import uvicorn

    uvicorn.run(mcp_app(), host=MCP_HOST, port=MCP_PORT)
