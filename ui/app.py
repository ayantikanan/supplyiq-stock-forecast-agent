"""SupplyIQ UI + API (FastAPI). Hosts the orchestrator and Analyst agents and
serves the static UI in ui/static/. Endpoints: /consolidate_stream, /ask_stream,
/summary, /download, /agents (+ non-streaming /consolidate, /ask)."""
from __future__ import annotations

import asyncio
import json
import re
import os
import uuid
import uuid as _uuid
from pathlib import Path

from fastapi import Depends, FastAPI, File, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from agents.analyst.agent import root_agent as analyst_agent
from agents.common import NEEDS, PIPELINE_ORDER, PRODUCES, ROLES, stages
from agents.orchestrator import mcp_pipeline
from agents.orchestrator.agent import build_orchestrator, remote_agent
from shared import bq_data, bq_store, convert, links, reports
from ui import guards
from shared.cloud_log import get_logger

log = get_logger("supplyiq.ui")
from shared import run_store as S

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

app = FastAPI(title="SupplyIQ — S&OP ADK fleet")
STATIC = Path(__file__).resolve().parent / "static"


def classic_ui() -> bool:
    """The original web app (Plan, Data, Assistant pages and their endpoints). CLASSIC_UI=off in
    production: only the AskAI agent API, a plan's dashboard and its files are served then."""
    return os.environ.get("CLASSIC_UI", "on").lower() not in ("off", "0", "false")


def demo_home() -> bool:
    """The test chat as the home page: only where the test chat itself is switched on."""
    return os.environ.get("HOME_PAGE", "").lower() == "askai-demo" and os.environ.get("ASKAI_DEMO", "off").lower() in ("on", "1", "true")


_OPEN = ("/askai/", "/dashboard/", "/static/", "/.well-known/")
_OPEN_EXACT = {"/askai", "/askai-demo", "/healthz", "/favicon.ico"}
_WITH_TOKEN = {"/", "/api/dashboard", "/api/whatif"}        # what one plan's dashboard page uses


class ClassicGate:
    """With CLASSIC_UI=off, refuse everything but the routes above; the dashboard's own calls need
    the signed token of the plan they name (?run_id=, or ?run= for the page itself, and ?t=)."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and not classic_ui():
            path = scope["path"]
            home = path == "/" and not scope.get("query_string") and demo_home()
            if not (home or path in _OPEN_EXACT or path.startswith(_OPEN)):
                q = Request(scope).query_params
                # each route's own parameter, and only that one: the plan checked must be the plan read
                named = q.get("run" if path == "/" else "run_id") or ""
                if path not in _WITH_TOKEN or not links.verify("plan", named, q.get("t")):
                    from ui.askai import expired
                    refuse = expired() if path == "/" and q.get("t") else JSONResponse({"detail": "Not found"}, status_code=404)
                    await refuse(scope, receive, send)
                    return
        await self.app(scope, receive, send)


app.add_middleware(ClassicGate)
_origins = [o.strip() for o in os.environ.get("ASKAI_CORS_ORIGINS", "").split(",") if o.strip()]
if _origins:      # only needed when the AskAI page calls this API from the browser itself
    from fastapi.middleware.cors import CORSMiddleware
    app.add_middleware(CORSMiddleware, allow_origins=_origins, allow_methods=["GET", "POST", "DELETE"],
                       allow_headers=["Authorization", "Content-Type", "X-API-Key"], expose_headers=["Retry-After", "Content-Disposition"])
app.mount("/static", StaticFiles(directory=STATIC), name="static")
_session_service = InMemorySessionService()


def _pipeline_runner(roles: list[str] | None = None) -> Runner:
    """A runner for an orchestrator over `roles` (default: all agents)."""
    return Runner(app_name="sop_adk", agent=build_orchestrator(roles),
                  session_service=_session_service)


# Analyst chatbot — a tool-using Gemini ADK agent. It calls query_planning_data
# to pull the consolidated run's numbers, then answers the user's question.


_analyst_runner = Runner(app_name="sop_adk_chat", agent=analyst_agent,
                         session_service=_session_service)

LAST_RUN_ID: str | None = None      # this instance's newest run (a hint only)


def _default_run() -> str | None:
    """Run to use when a request names none: this instance's last run, else the
    newest run in BigQuery — Cloud Run may serve the request from another instance.
    It can be anyone's run, so with CLASSIC_UI=off there is no default."""
    if not classic_ui():
        return None
    return LAST_RUN_ID or bq_store.latest_run()


@app.get("/")
def index(request: Request):
    # HOME_PAGE=askai-demo (public demos only, with ASKAI_DEMO=on): the service's bare URL opens the AskAI-style
    # chat WITH THE API KEY, so anyone with the URL can use it. A plan's dashboard links (/?run=...) and /?classic=1
    # still open the web app.
    if demo_home() and not request.query_params:
        from fastapi.responses import RedirectResponse
        from urllib.parse import quote
        key = os.environ.get("ASKAI_API_KEY", "").strip()
        return RedirectResponse("askai-demo" + (f"?key={quote(key)}" if key else ""), status_code=302)
    return FileResponse(STATIC / "index.html")


@app.get("/askai-demo", include_in_schema=False)
def askai_demo():
    """A local look-alike of the AskAI chat, using only the documented agent API (ASKAI_DEMO=on)."""
    if os.environ.get("ASKAI_DEMO", "off").lower() not in ("on", "1", "true"):
        return JSONResponse({"detail": "Not found"}, status_code=404)
    return FileResponse(STATIC / "askai_demo" / "index.html")


@app.get("/dashboard/{run_id}", include_in_schema=False)
def dashboard_page(run_id: str, t: str = ""):
    """One plan's dashboard on its own page (the AskAI Stock Forecasting Agent links here with a
    signed token; it opens in a new tab): the app opened on that run's Dashboard, without the menu."""
    from fastapi.responses import HTMLResponse, RedirectResponse
    from ui.askai import expired
    if not links.verify("plan", run_id, t):
        return expired()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", run_id) or not S.has_json(run_id, "forecast.json"):
        return HTMLResponse("<!DOCTYPE html><title>Plan not found</title><body style='font-family:sans-serif;padding:40px'>"
                            "<h2>Plan not found</h2><p>This dashboard link points to a plan that does not exist "
                            "(or was removed). Build the plan again in the chat to get a new link.</p></body>",
                            status_code=404)
    return RedirectResponse(f"../?run={run_id}&solo=1&t={t}#dash", status_code=302)


@app.get("/.well-known/agent-card.json", include_in_schema=False)
def orchestrator_card(request: Request):
    """The orchestrator's own agent card (agents/orchestrator/agent_card.json)."""
    card = json.loads((Path(__file__).resolve().parent.parent / "agents" / "orchestrator"
                       / "agent_card.json").read_text(encoding="utf-8"))
    base = str(request.base_url)
    if request.headers.get("x-forwarded-proto") == "https":
        base = base.replace("http://", "https://", 1)
    card["url"] = base
    return JSONResponse(card)


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse(STATIC / "favicon.svg", media_type="image/svg+xml")


@app.get("/healthz")
def healthz():
    return {"ok": True, "role": "orchestrator"}


@app.get("/download")
def download(run_id: str | None = None, format: str = "xlsx"):  # noqa: A002 - the query parameter is "format"
    """Download the consolidated plan for a run (default: the latest) as xlsx (default),
    pdf, csv, json or ods."""
    from shared import exporters
    rid = run_id or _default_run()
    if not rid:
        return JSONResponse({"error": "No consolidation has been run yet."}, status_code=404)
    try:
        data, media, name = exporters.export(rid, format)    # sync endpoint: FastAPI runs it in a worker thread
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except FileNotFoundError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    return Response(content=data, media_type=media, headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/summary")
def summary(run_id: str | None = None):
    rid = run_id or _default_run()
    if not rid:
        return JSONResponse({})
    try:
        return JSONResponse(reports.build_report(rid))
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


# (name, role, env var holding the agent's URL)
_FLEET = [
    ("Orchestrator", "Coordinates the run across the fleet", None),
    ("Data Steward", "Validates & normalises the regional sheets", "DATA_STEWARD_URL"),
    ("Forecaster", "Demand consensus + forecast value added", "FORECASTER_URL"),
    ("Stock Planner", "Supply projection, capacity & expiry risk", "STOCK_PLANNER_URL"),
    ("Cost", "Goods + commute → landed cost, net margin", "COST_URL"),
]
# Health check: an agent is online when its A2A agent card answers. A remote agent
# scaled to zero needs a few seconds to cold-start on Cloud Run, so allow for that
# before calling it offline, and try once more on failure.
_CARD_PATH = "/.well-known/agent-card.json"
_CARD_TIMEOUT = 15.0


@app.get("/agents")
async def agents_status():
    import httpx

    async def check(cx: httpx.AsyncClient, name: str, role: str, env: str | None) -> dict:
        url = os.environ.get(env, "").rstrip("/") if env else ""
        row = {"name": name, "role": role}
        if not url:                      # orchestrator itself, or all-in-one mode
            return {**row, "online": True}
        for _ in range(2):
            try:
                if (await cx.get(url + _CARD_PATH)).status_code == 200:
                    return {**row, "online": True}
            except Exception:            # timeout, DNS, connection refused …
                pass
        return {**row, "online": False}

    from shared.auth import IdTokenAuth
    async with httpx.AsyncClient(timeout=_CARD_TIMEOUT, follow_redirects=True, auth=IdTokenAuth()) as cx:
        out = await asyncio.gather(*(check(cx, *a) for a in _FLEET))   # all in parallel
    return JSONResponse({"agents": list(out)})


async def _drive_pipeline(run_id: str) -> list[str]:
    sid = f"{run_id}-{_uuid.uuid4().hex[:6]}"
    await _session_service.create_session(app_name="sop_adk", user_id="demo", session_id=sid)
    msg = types.Content(role="user", parts=[types.Part(
        text=f"run_id={run_id}\nRun your step of the S&OP consolidation pipeline.")])
    trace: list[str] = []
    async for event in _pipeline_runner().run_async(user_id="demo", session_id=sid,
                                                    new_message=msg):
        c = getattr(event, "content", None)
        author = getattr(event, "author", "?")
        if c and getattr(c, "parts", None):
            for p in c.parts:
                if getattr(p, "text", None):
                    trace.append(f"[{author}] {p.text.strip()[:120]}")
    return trace


async def _read_uploads(regions, product_master):
    """Read the uploads and convert each to Excel (CSV, TSV, JSON, PDF tables, ODS, XLS ...),
    so the agents always receive workbooks. Raises ValueError naming the file it can't read."""
    files, notes = [], []
    for i, uf in enumerate(regions or [], 1):
        name = Path(uf.filename or f"region_{i}.xlsx").name
        new, data, note = await asyncio.to_thread(convert.to_xlsx, name, await uf.read())
        files.append((new, data))
        notes += [note] if note else []
    pm = None
    if product_master is not None and product_master.filename:
        _, pm, note = await asyncio.to_thread(convert.to_xlsx, Path(product_master.filename).name, await product_master.read())
        notes += [note] if note else []
    return files, pm, notes


@app.post("/consolidate", dependencies=[Depends(guards.RUN)])
async def consolidate(regions: list[UploadFile] = File(...),
                      product_master: UploadFile | None = File(None)):
    global LAST_RUN_ID
    if not regions:
        return JSONResponse({"error": "No regional sheets uploaded."}, status_code=400)
    run_id = uuid.uuid4().hex[:12]
    try:
        files, pm_bytes, _ = await _read_uploads(regions, product_master)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    for i, (name, data) in enumerate(files, 1):
        if not name.lower().startswith("region_"):
            name = f"region_{i:02d}_{name}"
        S.save_input(run_id, name, data)
    if pm_bytes:
        S.save_master(run_id, pm_bytes)

    try:
        trace = await _drive_pipeline(run_id)
        out = reports.assemble_workbook(run_id, enable_gemini=True)
        data = Path(out).read_bytes()
    except Exception as exc:  # pragma: no cover
        import traceback
        return JSONResponse({"error": f"Pipeline failed: {exc}",
                             "trace": traceback.format_exc()[-1500:]}, status_code=500)

    try:
        S.save_output(run_id, data)
    except Exception:
        pass
    LAST_RUN_ID = run_id
    return Response(content=data, media_type=XLSX, headers={
        "Content-Disposition": 'attachment; filename="consolidated_forecast.xlsx"',
        "X-Run-Id": run_id,
        "X-A2A-Trace": " | ".join(trace)[:900]})


@app.post("/ask", dependencies=[Depends(guards.ASK)])
async def ask(payload: dict):
    question = (payload.get("question") or "").strip()
    run_id = payload.get("run_id") or _default_run()
    if not question:
        return JSONResponse({"answer": "Ask a question about the consolidated forecast."})
    if not run_id:
        return JSONResponse({"answer": "Run a consolidation first (attach the regional sheets "
                                       "and click Consolidate), then ask about the results."})
    try:
        sid = "chat-" + _uuid.uuid4().hex[:10]
        await _session_service.create_session(app_name="sop_adk_chat", user_id="chat",
                                              session_id=sid)
        msg = types.Content(role="user", parts=[types.Part(
            text=f"run_id={run_id}\nQUESTION: {question}")])
        answer = ""
        async for event in _analyst_runner.run_async(user_id="chat", session_id=sid,
                                                     new_message=msg):
            c = getattr(event, "content", None)
            if c and getattr(c, "parts", None):
                for p in c.parts:
                    if getattr(p, "text", None):
                        answer = p.text.strip()
        return JSONResponse({"answer": answer or "No answer produced.", "run_id": run_id})
    except Exception as exc:
        return JSONResponse({"answer": f"Analyst error: {exc}"}, status_code=500)


# --------------------------------------------------------------------------- #
# Live progress (NDJSON streaming): consolidate + ask report what the agents do
# --------------------------------------------------------------------------- #
_STREAM_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
_ROLE_OF = {ROLES[r][0]: r for r in PIPELINE_ORDER}      # agent name -> role
_STEP_LABEL = {
    "data-steward": "Validating & normalising the regional sheets",
    "forecaster": "Building the consensus forecast & forecast value added",
    "stock-planner": "Projecting stock, capacity & supply risk",
    "cost": "Pricing the plan: drug cost + freight → landed cost & margin",
}
_TOOL_LABEL = {
    "query_planning_data": "Reading the consolidated plan — cost, inventory, expiry, usage",
    "query_demand_supply": "Looking up demand vs supply",
}


def _line(obj: dict) -> str:
    return json.dumps(obj) + "\n"


def _event_text(event) -> str:
    c = getattr(event, "content", None)
    if not c or not getattr(c, "parts", None):
        return ""
    return " ".join(p.text.strip() for p in c.parts
                    if getattr(p, "text", None) and not getattr(p, "thought", False)).strip()


def _step(role: str, state: str, text: str, **extra) -> str:
    """One progress line for the UI (keyed by the agent name)."""
    return _line({"type": "step", "key": ROLES[role][0], "state": state, "text": text, **extra})


A2A_LLM_CALLS = 2   # an agent reached over A2A makes at least two Gemini calls: pick the tool, then reply


async def _a2a_one(role: str, run_id: str) -> str:
    """Run one agent over A2A and return its reply."""
    runner = Runner(app_name="sop_adk", agent=remote_agent(role), session_service=_session_service)
    sid = f"{run_id}-{_uuid.uuid4().hex[:6]}"
    await _session_service.create_session(app_name="sop_adk", user_id="demo", session_id=sid)
    msg = types.Content(role="user", parts=[types.Part(
        text=f"run_id={run_id}\nRun your step of the S&OP consolidation pipeline.")])
    text = ""
    async for event in runner.run_async(user_id="demo", session_id=sid, new_message=msg):
        text = _event_text(event) or text
    return text


async def _one_step(role: str, run_id: str, stats: dict) -> tuple[str, str, str]:
    """One agent's step: its tool over MCP (no model); if the agent's /mcp is not
    reachable, the same step over A2A. Returns (role, summary, via)."""
    try:
        text = await mcp_pipeline.call_tool(role, run_id)
        via = "mcp"
    except mcp_pipeline.McpUnavailable as exc:
        log.warning("MCP unavailable, using A2A: %s", exc, extra={"run_id": run_id, "agent": ROLES[role][0]})
        text = await _a2a_one(role, run_id)
        via = "a2a"
        stats["llm_calls"] = stats.get("llm_calls", 0) + A2A_LLM_CALLS
    stats.setdefault("via", {})[ROLES[role][0]] = via
    return role, text, via


async def _run_stages_mcp(run_id: str, roles: list[str], stats: dict):
    """The pipeline by dependency, each step a direct MCP tool call; roles in the
    same stage run at the same time. Yields UI progress lines as steps finish."""
    for stage in stages(roles):
        for r in stage:
            yield _step(r, "running", _running_text(r, stage))
        tasks = [asyncio.create_task(_one_step(r, run_id, stats)) for r in stage]
        try:
            for fut in asyncio.as_completed(tasks):
                role, text, via = await fut
                low = text.lower()
                if not text or low.startswith("cannot run yet") or low.startswith("no run_id"):
                    yield _step(role, "error", (text or "no reply")[:240], via=via)
                    raise RuntimeError(f"{ROLES[role][0]}: {text or 'no reply'}")
                yield _step(role, "done", text[:240], via=via)
        finally:
            for t in tasks:
                t.cancel()


def _running_text(role: str, stage: list[str]) -> str:
    others = [ROLES[r][0].replace("_", " ").title() for r in stage if r != role]
    return _STEP_LABEL[role] + (f" (in parallel with {', '.join(others)})" if others else "")


async def _run_stages(run_id: str, roles: list[str], direct: bool = False, stats: dict | None = None):
    """Run `roles` by dependency and yield UI progress lines as agents finish.
    The pipeline calls each agent's tool over MCP (no model) unless
    PIPELINE_MODE=a2a. direct=True (one role): call that agent straight over
    A2A, no orchestrator. Raises RuntimeError when an agent reports it could not run."""
    stats = stats if stats is not None else {}
    stats.setdefault("llm_calls", 0)
    if not direct and mcp_pipeline.MODE == "mcp":
        async for ln in _run_stages_mcp(run_id, roles, stats):
            yield ln
        return
    plan = stages(roles)
    if direct and len(roles) != 1:
        raise ValueError("direct runs take exactly one agent")
    runner = (Runner(app_name="sop_adk", agent=remote_agent(roles[0]),
                     session_service=_session_service)
              if direct else _pipeline_runner(roles))
    sid = f"{run_id}-{_uuid.uuid4().hex[:6]}"
    await _session_service.create_session(app_name="sop_adk", user_id="demo", session_id=sid)
    msg = types.Content(role="user", parts=[types.Part(
        text=f"run_id={run_id}\nRun your step of the S&OP consolidation pipeline.")])
    stage_i, done = 0, set()
    for r in plan[0]:
        yield _step(r, "running", _running_text(r, plan[0]))
    async for event in runner.run_async(user_id="demo", session_id=sid, new_message=msg):
        role = _ROLE_OF.get(getattr(event, "author", ""))
        if role is None or role in done:
            continue
        text = _event_text(event)
        if not text:
            continue
        done.add(role)
        stats["llm_calls"] += A2A_LLM_CALLS
        stats.setdefault("via", {})[ROLES[role][0]] = "a2a"
        low = text.lower()
        if low.startswith("cannot run yet") or low.startswith("no run_id"):
            yield _step(role, "error", text[:240], via="a2a")
            raise RuntimeError(f"{ROLES[role][0]}: {text}")
        yield _step(role, "done", text[:240], via="a2a")
        # when the whole stage is done, start the next one
        if stage_i < len(plan) and set(plan[stage_i]) <= done:
            stage_i += 1
            if stage_i < len(plan):
                for r in plan[stage_i]:
                    yield _step(r, "running", _running_text(r, plan[stage_i]))
    missing = [r for r in roles if r not in done]
    if missing:
        raise RuntimeError("no reply from " + ", ".join(ROLES[r][0] for r in missing))


async def _finish_workbook(run_id: str, note: str, stats: dict | None = None, base_run: str | None = None):
    """Assemble the workbook (+ Gemini narrative), store it, and report it. `base_run`: the plan to
    compare with (None: the one before it in the history; "": none)."""
    global LAST_RUN_ID
    yield _line({"type": "step", "key": "workbook", "state": "running",
                 "text": "Assembling the workbook & writing the executive narrative (Gemini)"})
    out = await asyncio.to_thread(reports.assemble_workbook, run_id, True)
    data = Path(out).read_bytes()
    await asyncio.to_thread(S.save_output, run_id, data)
    LAST_RUN_ID = run_id
    bq_store.append_later("workbooks", run_id, {"created_at": _now(), "size_bytes": len(data),
                                                "file": "consolidated_forecast.xlsx", "note": note.strip(" ,()")})
    narr = await asyncio.to_thread(S.read_json, run_id, "narrative.json")
    layout_calls = int((await asyncio.to_thread(S.read_json, run_id, "intake.json")).get("llm_calls") or 0)
    ai = {"pipeline": (stats or {}).get("llm_calls", 0) + layout_calls, "layouts": layout_calls,
          "narrative": 1 if narr.get("used_gemini") else 0,
          "via": (stats or {}).get("via", {})}
    ai["total"] = ai["pipeline"] + ai["narrative"]
    bq_store.append_later("run_events", run_id, {"ts": _now(), "event": "ai_calls", "agent": "orchestrator",
                                                 "state": "done", "message": json.dumps(ai)})
    changes = await asyncio.to_thread(_record_changes, run_id, base_run)
    yield _line({"type": "step", "key": "workbook", "state": "done",
                 "text": f"Workbook ready — {len(data) // 1024} KB{note}"})
    yield _line({"type": "done", "run_id": run_id, "workbook": True, "ai_calls": ai, "changes": changes})


def _record_changes(run_id: str, base_run: str | None = None) -> dict:
    """Version history: what changed against the plan before this one (shared/diff.py, no
    LLM), kept with the run (changes.json) and in BigQuery run_events (event=changes) so the
    History list can show it without recomputing. Best-effort."""
    from shared import diff
    try:
        base = previous_run(run_id) if base_run is None else base_run
        if not base:
            out = {"base": None, "headline": "First plan: nothing to compare yet.", "items": 0}
        else:
            d = diff.diff_runs(base, run_id)
            _DIFFS[(base, run_id)] = d
            out = {"base": base, "headline": d.get("headline", ""), "items": len(d.get("items", []))}
        S.write_json(run_id, "changes.json", out)
        bq_store.append_later("run_events", run_id, {"ts": _now(), "event": "changes", "agent": "orchestrator",
                                                     "state": "done", "message": json.dumps(out)})
        return out
    except Exception as exc:  # noqa: BLE001 - history is a nice-to-have, never fail the run
        return {"base": None, "headline": "", "error": str(exc)}


async def _save_uploads(run_id: str, files: list[tuple[str, bytes]], pm_bytes: bytes | None) -> None:
    for i, (name, data) in enumerate(files, 1):
        if not name.lower().startswith("region_"):
            name = f"region_{i:02d}_{name}"
        await asyncio.to_thread(S.save_input, run_id, name, data)
    if pm_bytes:
        await asyncio.to_thread(S.save_master, run_id, pm_bytes)
    # BigQuery: one row for the run, and the product master as a table
    bq_store.append_later("runs", run_id, {
        "created_at": _now(), "region_files": ", ".join(n for n, _ in files),
        "region_file_count": len(files), "has_product_master": bool(pm_bytes)})
    if pm_bytes and bq_store.enabled():
        def _pm():
            import io
            import pandas as pd
            pm = pd.read_excel(io.BytesIO(pm_bytes))
            bq_store.replace_table("product_master", run_id, list(pm.columns),
                                   pm.astype(object).where(pd.notnull(pm), None).values.tolist())
        asyncio.get_running_loop().run_in_executor(None, _pm)


def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


async def _logged(run_id: str, lines):
    """Pass a run's progress lines through, recording each step in BigQuery (run_events)."""
    async for ln in lines:
        try:
            m = json.loads(ln)
            if m.get("type") in ("step", "error", "done"):
                if m.get("state") != "running":
                    (log.error if m.get("type") == "error" or m.get("state") == "error" else log.info)(
                        "%s %s: %s", m.get("key") or m.get("type"), m.get("state") or m.get("type"),
                        (m.get("text") or "")[:300], extra={"run_id": run_id, "agent": m.get("key"), "event": m.get("type")})
                bq_store.append_later("run_events", run_id, {
                    "ts": _now(), "event": m.get("type"), "agent": m.get("key", ""),
                    "state": m.get("state", ""), "message": (m.get("text") or "")[:1000]})
        except Exception:  # noqa: BLE001 - logging must never break the stream
            pass
        yield ln


def _run_status(run_id: str) -> dict:
    """Per agent: has it run, is its result out of date (an input it uses was
    produced again after it ran), and can it run now (are its inputs there)."""
    upd = {r: S.updated(run_id, PRODUCES[r]) for r in PIPELINE_ORDER}
    has_inputs = S.has_inputs(run_id)
    stale: dict[str, bool] = {}
    agents = {}
    for r in PIPELINE_ORDER:                     # PIPELINE_ORDER lists needs first
        name = lambda x: ROLES[x][0]             # noqa: E731
        changed = [n for n in NEEDS[r] if upd[r] and upd[n] and (upd[n] > upd[r] or stale[n])]
        stale[r] = bool(changed)
        missing = [n for n in NEEDS[r] if not upd[n]]
        agents[name(r)] = {
            "done": upd[r] is not None, "stale": stale[r],
            "updated": upd[r], "changed": [name(n) for n in changed],
            "missing": [name(n) for n in missing],
            "ready": has_inputs if not NEEDS[r] else not missing,
        }
    complete = all(upd.values()) and not any(stale.values())
    wb = S.updated(run_id, S.OUTPUT_NAME)
    latest = max((v for v in upd.values() if v), default=None)
    workbook = "none" if wb is None else ("fresh" if latest is None or wb >= latest else "stale")
    return {"run_id": run_id, "agents": agents, "complete": complete, "workbook": workbook}


@app.get("/run_status")
async def run_status(run_id: str):
    return JSONResponse(await asyncio.to_thread(_run_status, run_id))


@app.post("/upload")
async def upload(regions: list[UploadFile] = File(...),
                 product_master: UploadFile | None = File(None)):
    """Store the inputs for a new run without running any agent, so the agents
    can then be run one at a time."""
    run_id = uuid.uuid4().hex[:12]
    try:
        files, pm_bytes, _ = await _read_uploads(regions, product_master)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    await _save_uploads(run_id, files, pm_bytes)
    return JSONResponse({"run_id": run_id, "files": len(files)})


@app.post("/consolidate_stream", dependencies=[Depends(guards.RUN)])
async def consolidate_stream(regions: list[UploadFile] = File(...),
                             product_master: UploadFile | None = File(None)):
    try:
        files, pm_bytes, notes = await _read_uploads(regions, product_master)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    # regions not uploaded (and the product master, if none) come from BigQuery's current data
    files, pm_bytes, added, pm_from_bq = await asyncio.to_thread(bq_data.with_current_data, files, pm_bytes)
    return _full_run(files, pm_bytes, added, pm_from_bq, converted=notes)


DEMO_DIR = Path(__file__).resolve().parent.parent / "data"


@app.get("/api/data")
def data_summary():
    """What is in BigQuery now: the current data per region and the product master."""
    return bq_data.summary()


@app.post("/demo_stream", dependencies=[Depends(guards.RUN)])
async def demo_stream():
    """A full run on the current data in BigQuery (falls back to the bundled demo
    sheets when BigQuery is empty, which also loads them into BigQuery)."""
    files, pm = await asyncio.to_thread(bq_data.current_inputs)
    if files:
        return _full_run(files, pm, [], False, source="BigQuery")
    files = [(p.name, p.read_bytes()) for p in sorted((DEMO_DIR / "input").glob("*.xlsx"))]
    pm = DEMO_DIR / "reference" / "product_master_with_commute.xlsx"
    if not files:
        return JSONResponse({"error": "Demo data is not installed."}, status_code=404)
    return _full_run(files, pm.read_bytes() if pm.exists() else None)


@app.get("/api/runs")
def recent_runs(limit: int = 8):
    """Recent finished runs (newest first) for the start screen."""
    rows = bq_store.query("""
        WITH wb AS (SELECT run_id, MAX(created_at) AS built_at FROM {workbooks} GROUP BY run_id),
             rk AS (SELECT run_id, COUNTIF(Risk_Level = 'High') AS high FROM {supply_risk} GROUP BY run_id),
             fc AS (SELECT run_id, COUNT(DISTINCT SKU) AS skus, MIN(Month) AS cycle FROM {forecast} GROUP BY run_id),
             ch AS (SELECT run_id, ANY_VALUE(message) AS changes FROM {run_events} WHERE event = 'changes' GROUP BY run_id)
        SELECT r.run_id, wb.built_at, r.region_file_count AS regions, r.has_product_master,
               IFNULL(rk.high, 0) AS high, IFNULL(fc.skus, 0) AS skus, fc.cycle, ch.changes,
               ROW_NUMBER() OVER (ORDER BY wb.built_at) AS version
        FROM {runs} r JOIN wb USING (run_id) LEFT JOIN rk USING (run_id) LEFT JOIN fc USING (run_id)
             LEFT JOIN ch USING (run_id)
        ORDER BY wb.built_at DESC LIMIT """ + str(max(1, min(limit, 30))))
    if rows:
        out = []
        for r in rows:
            ch = _json_or_empty(r.pop("changes", None))
            out.append({**r, "built_at": r["built_at"].isoformat() if r.get("built_at") else None,
                        "headline": ch.get("headline"), "base": ch.get("base")})
        return {"runs": out, "source": "bigquery"}
    return {"runs": _local_runs(limit), "source": "local"}


def _json_or_empty(s) -> dict:
    try:
        return json.loads(s) if s else {}
    except (TypeError, ValueError):
        return {}


def _local_runs(limit: int) -> list[dict]:
    """Without BigQuery (a laptop): runs on local disk that have a workbook."""
    root = Path(S.RUN_STORE)
    if S.RUN_STORE.startswith("gs://") or not root.exists():
        return []
    from datetime import datetime, timezone
    done = sorted((d for d in root.iterdir() if (d / S.OUTPUT_NAME).exists()),
                  key=lambda p: (p / S.OUTPUT_NAME).stat().st_mtime, reverse=True)
    out = []
    for i, d in enumerate(done):
        try:
            s = reports.build_summary(d.name)
        except Exception:  # noqa: BLE001 - half-finished run
            continue
        ch = S.read_json(d.name, "changes.json") if (d / "changes.json").exists() else {}
        out.append({"run_id": d.name, "built_at": datetime.fromtimestamp((d / S.OUTPUT_NAME).stat().st_mtime, timezone.utc).isoformat(),
                    "regions": s.get("regions"), "skus": s.get("skus"), "high": s.get("high_risk"),
                    "cycle": s.get("cycle"), "has_product_master": True, "version": len(done) - i,
                    "headline": ch.get("headline"), "base": ch.get("base")})
        if len(out) >= limit:
            break
    return out


@app.get("/api/quality")
def data_quality(run_id: str | None = None):
    """The Data Steward's report for a plan: per file, rows loaded, rows set aside (with the
    reason) and every check it raised (ERROR = file skipped, WARNING = data fixed or assumed)."""
    run_id = run_id or _default_run()
    if not run_id or not S.has_json(run_id, "intake.json"):
        return JSONResponse({"error": "No plan yet."}, status_code=404)
    return reports.data_quality(run_id)


_DIFFS: dict[tuple[str, str], dict] = {}     # finished runs never change, so a comparison can be kept


def previous_run(run_id: str) -> str | None:
    """The finished run just before `run_id` in the run history (None for the first)."""
    ids = [r["run_id"] for r in recent_runs(30)["runs"]]
    if run_id in ids:
        i = ids.index(run_id)
        return ids[i + 1] if i + 1 < len(ids) else None
    return ids[0] if ids and ids[0] != run_id else None


@app.get("/api/diff")
def run_diff(run_id: str | None = None, base: str | None = None):
    """What changed between two plans: `run_id` (default: the latest) against `base`
    (default: the plan before it). Built in code (shared/diff.py), no LLM."""
    from shared import diff
    run_id = run_id or _default_run()
    if not run_id:
        return JSONResponse({"error": "No plan yet."}, status_code=404)
    base = base or previous_run(run_id)
    if not base:
        return {"first": True, "to_run": run_id, "headline": "First plan: nothing to compare yet."}
    key = (base, run_id)
    if key not in _DIFFS:
        try:
            _DIFFS[key] = diff.diff_runs(base, run_id)
        except Exception as exc:  # noqa: BLE001 - a run without the agents' results
            return JSONResponse({"error": f"Cannot compare these plans: {exc}"}, status_code=422)
    return _DIFFS[key]


@app.post("/api/whatif", dependencies=[Depends(guards.WHATIF)])
async def whatif_api(request: Request):
    """Rerun the plan's supply, reorder and cost maths with other settings (demand %, service
    level, review period, lead-time change). In memory, nothing saved, no LLM
    (shared/whatif.py). JSON body: {run_id?, demand_scale?, service_level?, review_days?,
    lead_time_delta_days?}."""
    from shared import whatif
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - an empty body means "the defaults"
        body = {}
    # the address names the plan on a signed dashboard page: the body can't switch to another one
    run_id = request.query_params.get("run_id") or body.get("run_id") or _default_run()
    if not run_id or not S.has_json(run_id, "forecast.json"):
        return JSONResponse({"error": "No finished plan to try settings on."}, status_code=404)
    try:
        return await asyncio.to_thread(whatif.run_whatif, run_id, body)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except LookupError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)


@app.post("/api/preview")
async def preview(regions: list[UploadFile] = File(...), product_master: UploadFile | None = File(None)):
    """What the Data Steward will see in these files, before anything runs."""
    from shared import precheck
    try:
        files, _, notes = await _read_uploads(regions, None)
    except ValueError as exc:
        return {"ok": False, "errors": 1, "warnings": 0, "issues": [str(exc)]}
    out = await asyncio.to_thread(precheck.preview, files)
    if out["ok"]:
        out |= {"product_master": bool(product_master is not None and product_master.filename), "converted": notes}
    return out


def _full_run(files: list[tuple[str, bytes]], pm_bytes: bytes | None, added: list[str] | None = None,
              pm_from_bq: bool = False, source: str = "", converted: list[str] | None = None) -> StreamingResponse:
    run_id = uuid.uuid4().hex[:12]
    extra = {"source": source, "bq_regions": added or [], "pm_from_bq": pm_from_bq, "converted": converted or []}
    return StreamingResponse(full_run_lines(run_id, files, pm_bytes, extra),
                             media_type="application/x-ndjson", headers=_STREAM_HEADERS)


def full_run_lines(run_id: str, files: list[tuple[str, bytes]], pm_bytes: bytes | None, extra: dict | None = None):
    """A full run (save inputs, all agents by dependency, workbook) as NDJSON progress lines,
    each step recorded in BigQuery. Used by the UI and by the AskAI integration (ui/askai.py)."""
    async def gen():
        try:
            await _save_uploads(run_id, files, pm_bytes)
            yield _line({"type": "start", "run_id": run_id, "files": len(files), **(extra or {}),
                         "roles": [ROLES[r][0] for r in PIPELINE_ORDER]})
            stats: dict = {}
            async for ln in _run_stages(run_id, list(PIPELINE_ORDER), stats=stats):
                yield ln
            async for ln in _finish_workbook(run_id, f", {len(files)} regional sheet(s)", stats, (extra or {}).get("base_run")):
                yield ln
        except Exception as exc:  # pragma: no cover
            yield _line({"type": "error", "text": f"{type(exc).__name__}: {exc}"})

    return _logged(run_id, gen())


def _title(name: str) -> str:
    return name.replace("_", " ").title()


@app.post("/agent_run_stream", dependencies=[Depends(guards.RUN)])
async def agent_run_stream(payload: dict):
    """Run the agents you choose on an existing run.

    {"agent": "forecaster"} or {"agents": ["forecaster"]}: that one agent, called
    directly over A2A (no orchestrator).
    {"agents": ["data_steward", "cost", ...]}: the orchestrator runs just those,
    by dependency (parallel where possible).

    An agent can run when each result it needs is either produced in this same
    run or already exists. Agents left out keep their earlier results; ones that
    use a re-run agent's output show as out of date until they run. The workbook
    is rebuilt once every agent's result is present and up to date."""
    run_id = (payload.get("run_id") or "").strip()
    keys = payload.get("agents") or ([payload["agent"]] if payload.get("agent") else [])
    roles = []
    for k in keys:
        r = _ROLE_OF.get(str(k).strip(), str(k).strip())
        if r not in ROLES:
            return JSONResponse({"error": f"unknown agent '{k}'"}, status_code=400)
        if r not in roles:
            roles.append(r)
    roles = [r for r in PIPELINE_ORDER if r in roles]
    if not roles:
        return JSONResponse({"error": "Choose at least one agent."}, status_code=400)
    if not run_id:
        return JSONResponse({"error": "Attach the regional sheets first."}, status_code=400)
    st = await asyncio.to_thread(_run_status, run_id)
    problems = []
    for r in roles:
        me = st["agents"][ROLES[r][0]]
        if not NEEDS[r] and not me["ready"]:
            problems.append(f"{_title(ROLES[r][0])} needs the regional sheets")
        lacking = [ROLES[n][0] for n in NEEDS[r]
                   if n not in roles and not st["agents"][ROLES[n][0]]["done"]]
        if lacking:
            problems.append(f"{_title(ROLES[r][0])} needs {', '.join(_title(x) for x in lacking)}"
                            " (select it too, or run it first)")
    if problems:
        return JSONResponse({"error": "; ".join(problems) + "."}, status_code=409)
    direct = len(roles) == 1
    label = ", ".join(_title(ROLES[r][0]) for r in roles)

    async def gen():
        try:
            yield _line({"type": "start", "run_id": run_id, "agents": [ROLES[r][0] for r in roles],
                         "direct": direct})
            stats: dict = {}
            async for ln in _run_stages(run_id, roles, direct=direct, stats=stats):
                yield ln
            after = await asyncio.to_thread(_run_status, run_id)
            if after["complete"]:
                async for ln in _finish_workbook(run_id, f" (after running {label})", stats):
                    yield ln
            else:
                todo = [n for n, a in after["agents"].items() if not a["done"] or a["stale"]]
                yield _line({"type": "done", "run_id": run_id, "workbook": False,
                             "text": "Run " + ", ".join(_title(t) for t in todo)
                                     + " to update the workbook and summary."})
        except Exception as exc:  # pragma: no cover
            yield _line({"type": "error", "text": f"{type(exc).__name__}: {exc}"})

    return StreamingResponse(_logged(run_id, gen()), media_type="application/x-ndjson", headers=_STREAM_HEADERS)


# ---------------------------------------------------------------- chat history
# Every conversation is kept: in BigQuery chat_messages (with conversation_id) and,
# for this instance, in memory too so a new chat shows up in the list at once.
_CHATS: dict[str, dict] = {}
_CID = re.compile(r"^[a-f0-9]{8,32}$")


def _remember_chat(cid: str, run_id: str, role: str, content: str) -> None:
    c = _CHATS.setdefault(cid, {"conversation_id": cid, "run_id": run_id, "title": "", "messages": []})
    c["run_id"] = run_id
    if role == "user" and not c["title"]:
        c["title"] = content[:80]
    c["messages"].append({"role": role, "content": content, "ts": _now()})
    c["last"] = _now()


@app.get("/api/dashboard")
def dashboard(run_id: str | None = None):
    """Charts data for a run (default: the latest)."""
    rid = run_id or _default_run()
    if not rid:
        return JSONResponse({"error": "No plan yet."}, status_code=404)
    try:
        return JSONResponse(reports.dashboard(rid))
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": f"Could not build the dashboard: {exc}"}, status_code=500)


@app.get("/api/chats")
def chats(limit: int = 30):
    """Recent conversations, newest first: id, title (first question), run, cycle, last time."""
    rows = bq_store.query("""
        WITH c AS (
          SELECT conversation_id, ANY_VALUE(run_id) AS run_id, MAX(ts) AS last, COUNT(*) AS n,
                 ARRAY_AGG(IF(role = 'user', content, NULL) IGNORE NULLS ORDER BY ts LIMIT 1)[SAFE_OFFSET(0)] AS title
          FROM {chat_messages} WHERE conversation_id IS NOT NULL GROUP BY conversation_id)
        SELECT c.*, f.cycle FROM c LEFT JOIN (SELECT run_id, MIN(Month) AS cycle FROM {forecast} GROUP BY run_id) f
          USING (run_id)
        ORDER BY last DESC LIMIT """ + str(max(1, min(limit, 100))))
    out = {r["conversation_id"]: {**r, "last": r["last"].isoformat() if r.get("last") else None} for r in rows}
    for cid, c in _CHATS.items():                       # this instance's newest chats, even before BigQuery has them
        if cid not in out and c["messages"]:
            out[cid] = {"conversation_id": cid, "run_id": c["run_id"], "title": c["title"], "last": c["last"],
                        "n": len(c["messages"]), "cycle": None}
    items = sorted(out.values(), key=lambda r: r.get("last") or "", reverse=True)[:limit]
    return {"chats": items}


@app.get("/api/chats/{cid}")
def chat_messages(cid: str):
    if not _CID.match(cid):
        return JSONResponse({"error": "bad conversation id"}, status_code=400)
    if cid in _CHATS:
        c = _CHATS[cid]
        return {"conversation_id": cid, "run_id": c["run_id"], "title": c["title"], "messages": c["messages"]}
    rows = bq_store.query("SELECT role, content, ts, run_id FROM {chat_messages} "
                          f"WHERE conversation_id = '{cid}' ORDER BY ts")
    if not rows:
        return JSONResponse({"error": "conversation not found"}, status_code=404)
    title = next((r["content"][:80] for r in rows if r["role"] == "user"), "Chat")
    return {"conversation_id": cid, "run_id": rows[-1]["run_id"], "title": title,
            "messages": [{"role": r["role"], "content": r["content"], "ts": r["ts"].isoformat()} for r in rows]}


@app.post("/ask_stream", dependencies=[Depends(guards.ASK)])
async def ask_stream(payload: dict):
    question = (payload.get("question") or "").strip()
    run_id = payload.get("run_id") or _default_run()
    cid = str(payload.get("conversation_id") or "")
    if not _CID.match(cid):
        cid = _uuid.uuid4().hex[:16]                    # a new conversation

    async def gen():
        if not question:
            yield _line({"type": "answer", "text": "Ask a question about the consolidated forecast."})
            return
        if not run_id:
            yield _line({"type": "answer", "text": "Run a consolidation first (attach the regional "
                                                   "sheets and click Consolidate), then ask about the results."})
            return
        try:
            asked_at = _now()
            yield _line({"type": "status", "text": "Analyst agent is reading your question"})
            sid = "conv-" + cid
            if not await _session_service.get_session(app_name="sop_adk_chat", user_id="chat", session_id=sid):
                await _session_service.create_session(app_name="sop_adk_chat", user_id="chat", session_id=sid)
            msg = types.Content(role="user", parts=[types.Part(
                text=f"run_id={run_id}\nQUESTION: {question}")])
            answer, used = "", []
            async for event in _analyst_runner.run_async(user_id="chat", session_id=sid,
                                                         new_message=msg):
                calls = event.get_function_calls() or []
                for fc in calls:
                    args = {k: v for k, v in (fc.args or {}).items() if k != "run_id" and v}
                    label = _TOOL_LABEL.get(fc.name, f"Calling {fc.name}")
                    if args:
                        label += " — " + " · ".join(str(v) for v in args.values())
                    used.append(fc.name)
                    yield _line({"type": "status", "text": label})
                if event.get_function_responses():
                    yield _line({"type": "status", "text": "Got the data — analysing and writing the answer"})
                if not calls:
                    t = _event_text(event)
                    if t:
                        answer = t
            bq_store.append_later("chat_messages", run_id, {"ts": asked_at, "role": "user", "content": question,
                                                             "conversation_id": cid})
            bq_store.append_later("chat_messages", run_id, {"ts": _now(), "role": "assistant",
                                                             "content": answer or "No answer produced.",
                                                             "tools": ", ".join(sorted(set(used))),
                                                             "conversation_id": cid})
            _remember_chat(cid, run_id, "user", question)
            _remember_chat(cid, run_id, "assistant", answer or "No answer produced.")
            yield _line({"type": "answer", "text": answer or "No answer produced.",
                         "tools": sorted(set(used)), "run_id": run_id, "conversation_id": cid})
        except Exception as exc:  # pragma: no cover
            yield _line({"type": "error", "text": f"{type(exc).__name__}: {exc}"})

    return StreamingResponse(gen(), media_type="application/x-ndjson", headers=_STREAM_HEADERS)


# --------------------------------------------------------------------------- #
# SupplyIQ as an agent in AskAI (agent-catalog chat app): its agent API under /askai
# --------------------------------------------------------------------------- #
from ui.askai import public as askai_links  # noqa: E402 - needs the helpers above
from ui.askai import router as askai_router  # noqa: E402

app.include_router(askai_router, prefix="/askai", tags=["askai"])
app.include_router(askai_links, prefix="/askai", tags=["askai links"])
