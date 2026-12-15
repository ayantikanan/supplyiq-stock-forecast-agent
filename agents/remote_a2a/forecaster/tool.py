"""MCP tool for the Forecaster agent: forecast_consensus.

Served over MCP (Streamable HTTP) by this agent's own MCP server on port 9102
(started by agent.py inside the agent's container).
Needs: intake.json (Data Steward). Produces: forecast.json (consensus plan +
forecast value added)."""
from __future__ import annotations

import os
import socket
import time

from engine import forecast, timesfm
from shared import run_store as S


def forecast_consensus(run_id: str) -> str:
    """Build the SKU x month consensus plan vs. the statistical baseline and
    the forecast-value-added analysis."""
    if msg := S.not_ready(run_id, {"intake.json": "Data Steward"}):
        return msg
    intake = S.read_json(run_id, "intake.json")
    data = S.obj_to_df(intake.get("data"))
    tf = timesfm.run(data)                        # TimesFM in BigQuery; empty if unavailable
    data = timesfm_baseline(data, tf.bands)
    fc = forecast.run(data)
    fc.notes += tf.notes
    regional = fc.regional_detail
    consensus = fc.consensus
    if not tf.bands.empty:
        b = tf.bands[["Region", "SKU", "Month", "P10", "P50", "P90"]]
        regional = regional.merge(b.rename(columns={"P10": "TimesFM_P10", "P50": "TimesFM_P50", "P90": "TimesFM_P90"}),
                                  on=["Region", "SKU", "Month"], how="left")
        net = b.groupby(["SKU", "Month"], as_index=False)[["P10", "P50", "P90"]].sum()   # band sums: a cautious range
        consensus = consensus.merge(net.rename(columns={"P10": "TimesFM_P10", "P50": "TimesFM_P50", "P90": "TimesFM_P90"}),
                                    on=["SKU", "Month"], how="left")
    S.write_json(run_id, "forecast.json", {
        "consensus": S.df_to_obj(consensus),
        "regional_detail": S.df_to_obj(regional),
        "fva": S.df_to_obj(fc.fva),
        "explanations": S.df_to_obj(fc.explanations),
        "notes": fc.notes,
        "timesfm": {"model": tf.model, "series": tf.series, "cache_hits": tf.cache_hits, "seconds": tf.seconds,
                    "median_wape": tf.median_wape, "backtest": S.df_to_obj(tf.backtest),
                    "quantile_adjusted": int(tf.bands["Quantile_Adjusted"].sum()) if not tf.bands.empty else 0},
    })
    skus = fc.consensus["SKU"].nunique() if not fc.consensus.empty else 0
    units = int(fc.consensus["Consensus_Units"].sum()) if not fc.consensus.empty else 0
    stat = (f"; TimesFM statistical forecast for {tf.series} series (backtest WAPE {tf.median_wape:.1%}"
            f"{', ' + str(tf.cache_hits) + ' from cache' if tf.cache_hits else ''})"
            if tf.median_wape is not None else "; TimesFM unavailable, sheets' baselines used" if tf.series == 0 else "")
    return f"Forecast done: {skus} SKUs, {units:,} consensus units{stat}."


def timesfm_baseline(data, bands):
    """Plan-month rows whose sheet had no statistical baseline get TimesFM's P50 instead of
    a copy of the team forecast, so their adjustment and FVA mean something."""
    if bands is None or bands.empty or "Baseline_Source" not in data.columns:
        return data
    d = data.merge(bands[["Region", "SKU", "Month", "P50"]], on=["Region", "SKU", "Month"], how="left")
    use = (d["Horizon"] == "Forecast") & (d["Baseline_Source"] == "team") & d["P50"].notna()
    d.loc[use, "Statistical_Baseline"] = d.loc[use, "P50"].round(0)
    d.loc[use, "Baseline_Source"] = "TimesFM"
    return d.drop(columns=["P50"])


# ── This agent's own MCP server: Streamable HTTP on its own port ─────────────
# Only this agent's tool is served here. agent.py starts it inside the agent's
# container and connects to MCP_URL; the port is internal to the container.
MCP_HOST = os.environ.get("MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.environ.get("FORECASTER_MCP_PORT", 9102))
MCP_URL = f"http://127.0.0.1:{MCP_PORT}/mcp"

_server_started = False


def mcp_app():
    """The MCP server as a web app: POST/GET http://<host>:{MCP_PORT}/mcp."""
    from mcp.server.fastmcp import FastMCP

    server = FastMCP(
        "forecaster-tools",
        host=MCP_HOST,
        streamable_http_path="/mcp",
        stateless_http=True,      # no session kept between requests
        json_response=True,       # one JSON reply per call (no long-lived stream)
    )
    server.tool()(forecast_consensus)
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
                         name="forecaster-mcp").start()
        _server_started = True
        deadline = time.time() + 15
        while True:
            try:
                socket.create_connection(("127.0.0.1", MCP_PORT), timeout=1).close()
                break
            except OSError:
                if time.time() > deadline:
                    raise RuntimeError(f"forecaster MCP server did not start on port {MCP_PORT}")
                time.sleep(0.1)
    return MCP_URL


if __name__ == "__main__":
    # Run only the tool server:  python -m agents.remote_a2a.forecaster.tool
    import uvicorn

    uvicorn.run(mcp_app(), host=MCP_HOST, port=MCP_PORT)
