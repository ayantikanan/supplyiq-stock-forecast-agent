"""Container entry point. SERVICE_ROLE picks what this container runs:

  orchestrator    UI + API + orchestrator & Analyst agents   agents.orchestrator.main:app
  data-steward    remote A2A agent                            agents.remote_a2a.data_steward.main:app
  forecaster      remote A2A agent                            agents.remote_a2a.forecaster.main:app
  stock-planner   remote A2A agent                            agents.remote_a2a.stock_planner.main:app
  cost            remote A2A agent                            agents.remote_a2a.cost.main:app
  mcp             MCP tools server (Streamable HTTP, /mcp)    mcp_server.server:http_app
  (unset)         everything in one process (local / single container):
                  the four A2A agents on localhost:8101-8104, each agent's MCP tool
                  server on localhost:9101-9104 (Streamable HTTP), UI on $PORT
"""
from __future__ import annotations

import importlib
import os
import socket
import threading
import time

import httpx
import uvicorn

from shared.cloud_log import setup as setup_logging

setup_logging()   # JSON logs for Cloud Logging on Cloud Run

ROLE = os.environ.get("SERVICE_ROLE", "").lower().strip()
PORT = int(os.environ.get("PORT", "8080"))

REMOTE_AGENTS = {"data-steward": "agents.remote_a2a.data_steward.main",
                 "forecaster": "agents.remote_a2a.forecaster.main",
                 "stock-planner": "agents.remote_a2a.stock_planner.main",
                 "cost": "agents.remote_a2a.cost.main"}


def agent_app(role: str):
    """A remote agent's service: A2A at / and its tool over MCP at /mcp."""
    from agents.common import ROLES
    from agents.remote_a2a import public_mcp
    module = REMOTE_AGENTS[role]
    tool = importlib.import_module(module.rsplit(".", 1)[0] + ".tool")
    name, tool_name, _ = ROLES[role]
    return public_mcp.with_mcp(importlib.import_module(module).app,
                               public_mcp.mcp_app(name, getattr(tool, tool_name)))


def role_app(role: str):
    if role in REMOTE_AGENTS:
        return agent_app(role)
    if role == "orchestrator":
        return importlib.import_module("agents.orchestrator.main").app
    if role == "mcp":
        return importlib.import_module("mcp_server.server").http_app()
    raise SystemExit(f"unknown SERVICE_ROLE '{role}'")


def run_all() -> None:
    """Single process: start the four A2A agents on localhost, then the UI."""
    from agents.common import A2A_PORTS, AGENT_CARD_WELL_KNOWN_PATH
    host = os.environ.get("A2A_HOST", "127.0.0.1")
    for port in [*A2A_PORTS.values(), PORT]:       # a port held by another program would answer in an agent's place
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                raise SystemExit(f"Port {port} is already in use by another program. Stop it, or choose other ports: "
                                 "A2A_BASE_PORT=8201 for the agents, PORT=8090 for the UI.")
    for role, module in REMOTE_AGENTS.items():
        port = A2A_PORTS[role]
        os.environ["PORT"] = str(port)            # the agent card advertises this port
        app = agent_app(role)
        threading.Thread(target=uvicorn.Server(uvicorn.Config(
            app, host=host, port=port, log_level="warning")).run, daemon=True).start()
        print(f"  A2A agent '{role}' -> http://{host}:{port}")
    os.environ["PORT"] = str(PORT)
    for role, port in A2A_PORTS.items():          # wait for every agent card
        for _ in range(80):
            try:
                if httpx.get(f"http://{host}:{port}{AGENT_CARD_WELL_KNOWN_PATH}", timeout=2).status_code == 200:
                    break
            except Exception:
                time.sleep(0.5)
    print(f"  UI + orchestrator -> http://localhost:{PORT}")
    uvicorn.run(role_app("orchestrator"), host="0.0.0.0", port=PORT)


if __name__ == "__main__":
    if ROLE:
        print(f">> serving role '{ROLE}' on :{PORT}")
        uvicorn.run(role_app(ROLE), host="0.0.0.0", port=PORT)
    else:
        print(">> no SERVICE_ROLE — running everything in one process")
        run_all()
