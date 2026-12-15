"""MCP tool for the Stock Planner agent: supply_risk.

Served over MCP (Streamable HTTP) by this agent's own MCP server on port 9103
(started by agent.py inside the agent's container). Needs: forecast.json (Forecaster) + the product master.
Produces: supply.json. Runs in parallel with the Cost agent."""
from __future__ import annotations

import os
import socket
import time

from engine import config as C, policy, supply
from shared import run_store as S


def supply_risk(run_id: str) -> str:
    """Project stock vs. the plan and grade each SKU's supply risk."""
    if msg := S.not_ready(run_id, {"forecast.json": "Forecaster"}):
        return msg
    fc = S.read_json(run_id, "forecast.json")
    consensus = S.obj_to_df(fc.get("consensus"))
    master = S.load_master(run_id)
    sp = supply.run(consensus, master)
    history = None
    if "TimesFM_P50" not in consensus.columns:        # no TimesFM range: use the history's volatility
        data = S.obj_to_df(S.read_json(run_id, "intake.json").get("data"))
        if not data.empty:
            h = data[(data["Horizon"] == "History") & data["Actual"].notna()]
            history = h.groupby(["SKU", "Month"], as_index=False)["Actual"].sum()
    pol = policy.plan_table(consensus, master, history, service_level=C.SERVICE_LEVEL, review_days=C.REVIEW_DAYS)
    S.write_json(run_id, "supply.json", {
        "projection": S.df_to_obj(sp.projection),
        "risk": S.df_to_obj(sp.risk),
        "policy": S.df_to_obj(pol),
        "policy_settings": {"service_level": C.SERVICE_LEVEL, "review_days": C.REVIEW_DAYS},
        "notes": sp.notes,
    })
    high = int((sp.risk["Risk_Level"] == "High").sum()) if not sp.risk.empty else 0
    orders = int(pol["Order_Now"].sum()) if not pol.empty else 0
    return (f"Supply done: {0 if sp.risk.empty else len(sp.risk)} SKUs assessed, {high} high-risk; "
            f"{orders} to reorder now ({C.SERVICE_LEVEL:.0%} service level).")


# ── This agent's own MCP server: Streamable HTTP on its own port ─────────────
# Only this agent's tool is served here. agent.py starts it inside the agent's
# container and connects to MCP_URL; the port is internal to the container.
MCP_HOST = os.environ.get("MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.environ.get("STOCK_PLANNER_MCP_PORT", 9103))
MCP_URL = f"http://127.0.0.1:{MCP_PORT}/mcp"

_server_started = False


def mcp_app():
    """The MCP server as a web app: POST/GET http://<host>:{MCP_PORT}/mcp."""
    from mcp.server.fastmcp import FastMCP

    server = FastMCP(
        "stock_planner-tools",
        host=MCP_HOST,
        streamable_http_path="/mcp",
        stateless_http=True,      # no session kept between requests
        json_response=True,       # one JSON reply per call (no long-lived stream)
    )
    server.tool()(supply_risk)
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
                         name="stock_planner-mcp").start()
        _server_started = True
        deadline = time.time() + 15
        while True:
            try:
                socket.create_connection(("127.0.0.1", MCP_PORT), timeout=1).close()
                break
            except OSError:
                if time.time() > deadline:
                    raise RuntimeError(f"stock_planner MCP server did not start on port {MCP_PORT}")
                time.sleep(0.1)
    return MCP_URL


if __name__ == "__main__":
    # Run only the tool server:  python -m agents.remote_a2a.stock_planner.tool
    import uvicorn

    uvicorn.run(mcp_app(), host=MCP_HOST, port=MCP_PORT)
