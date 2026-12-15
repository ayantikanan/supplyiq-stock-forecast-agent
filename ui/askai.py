"""The Stock Forecast Agent: SupplyIQ as a chat agent in AskAI (the agent-catalog chat app).
Same contract as the other AskAI agents (Infra-Neo's api/app.py), plus file upload.

Mounted on the SupplyIQ UI service under /askai, so in AskAI's agents.properties the agent's
base URL is   https://<adk-orchestrator URL>/askai

    POST   /create_session                          {user_id}                        -> a new session
    GET    /list_sessions/{user_id}                                                  -> the user's sessions
    GET    /get_session/{user_id}/{session_id}                                       -> one session, with its events
    DELETE /delete_session/{user_id}/{session_id}                                    -> also deletes its uploads
    POST   /query                                   {user_id, session_id, message,    -> data.ai_responses (all at once)
                                                     files?: [{filename, content_base64}]}
    POST   /query/stream                            same body                        -> SSE, one event per reply:
             {"type": "ai_response", "content": {"text", "author", "timestamp", "metadata"}, ...}
             {"type": "complete", ...}  (always last)   or   {"type": "error", "code", "content"}
    POST   /upload/{user_id}/{session_id}           multipart: files=<file> (repeat)  -> data.uploaded, data.ai_responses
    DELETE /delete_upload/{user_id}/{session_id}/{filename}
    GET    /list_artifacts/{user_id}/{session_id}                                    -> uploads + the plan's files + links
    GET    /get_artifact/{user_id}/{session_id}/{filename}                           -> one file
    GET    /health

The conversation (one session = one planning chat):
  1. "hi" / "help" / "what can you do"  -> who the agent is, what it does, what to upload.
  2. Files arrive (the upload endpoint, or `files` on a query) -> converted to Excel and kept
     with the session; the reply lists them and what is still missing.
  3. "build plan"  -> the four agents run on the uploads (regions not uploaded, and the product
     master if none, come from the latest stored data). Every step is streamed as its own reply:
     content.metadata = {"kind": "step", "step", "label", "state": running|done|error, "index", "total"}.
     The last reply is the plan summary, with the dashboard link and the files:
     content.metadata = {"kind": "summary", "run_id", "dashboard_url", "artifacts"}.
  4. Then any question about the plan -> the Analyst agent answers from that plan's numbers
     ("dashboard", "summary", "files" have direct answers). Questions are only about this plan.
Every reply carries content.metadata.kind (intro, upload, needs_files, step, summary, dashboard,
files, answer, error) so a UI can style it; a UI that ignores metadata still shows the text.

Sessions and uploads are kept in the run-store (shared/session_store.py), not in memory, so
they work across Cloud Run instances. Optional access key: set ASKAI_API_KEY, then every call
must send `Authorization: Bearer <key>` or `X-API-Key: <key>`. Dashboard links use PUBLIC_URL
when set, else the address the request came in on.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import os
import re
import time
import uuid
from typing import AsyncGenerator, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from shared import reports
from shared import run_store as S
from shared import session_store as store
from shared.cloud_log import get_logger
from ui import guards

log = get_logger("supplyiq.askai")
APP = "supplyiq"
AGENT = os.environ.get("ASKAI_AGENT_NAME", "Stock Forecast Agent")
HISTORY_TURNS = 6                     # earlier messages passed to the Analyst as context
MAX_FILE_MB = 25
MAX_UPLOADS = 30

_BUILD = re.compile(r"\b(build|run|re-?run|refresh|rebuild|redo|start|create|make|generate|consolidate)\b.{0,40}"
                    r"\b(plan|consolidation|analysis|agents|forecast|s&op)\b", re.I | re.S)
_STORED = re.compile(r"\b(stored|current|latest|existing|saved|bigquery)\b.{0,20}\b(data|sheets|files)\b", re.I)
_GREETING = re.compile(r"^\W*(hi+|hello|hey|hiya|howdy|greetings|good (morning|afternoon|evening)|help|start|"
                       r"what can you do|what do you do|who are you|what are you|how does (this|it) work|"
                       r"what should i upload|what (files|data) do you need)\b", re.I)
_USE_LATEST = re.compile(r"\b(use|open|load|show|continue with)\b.{0,20}\b(latest|last|existing|current|newest)\b"
                         r".{0,10}\bplan\b", re.I)
_CLEAR = re.compile(r"\b(clear|remove|delete|reset|discard)\b.{0,20}\b(files|uploads|upload)\b", re.I)
_DASHBOARD = re.compile(r"\b(dashboard|charts?)\b", re.I)
_FILES_ASK = re.compile(r"\b(download|downloads|workbook|excel|pdf|csv|files?|artifacts?|summary doc(ument)?)\b", re.I)
_SUMMARY = re.compile(r"^\W*(give me (the |a )?|show (me )?(the )?)?(executive |plan |overall )?"
                      r"(summary|summarise|summarize|brief|briefing|overview|narrative)\b", re.I)
_IS_MASTER = re.compile(r"(product[\s_-]*master|master[\s_-]*data|^master|reference)", re.I)

# the plan's files (name -> export format); plan_report.pdf is the old name of plan_summary.pdf
_FILES = {"plan_summary.pdf": "pdf", "consolidated_plan.xlsx": "xlsx", "consolidated_data.csv": "csv"}
_ALIASES = {"plan_report.pdf": "plan_summary.pdf"}
_STEPS = ["data_steward", "forecaster", "stock_planner", "cost", "workbook"]
_LABEL = {"data_steward": "Data Steward", "forecaster": "Forecaster", "stock_planner": "Stock Planner",
          "cost": "Cost", "workbook": "Summary and workbook"}


def _check_key(request: Request) -> None:
    key = os.environ.get("ASKAI_API_KEY", "").strip()
    if not key:
        return
    auth = request.headers.get("authorization", "")
    given = auth[7:].strip() if auth.lower().startswith("bearer ") else request.headers.get("x-api-key", "")
    if given != key:
        raise HTTPException(status_code=401, detail="Missing or wrong API key.")


router = APIRouter(dependencies=[Depends(_check_key)])


class SessionCreate(BaseModel):
    user_id: str = Field(..., min_length=1, description="User ID for the session")


class Attachment(BaseModel):
    filename: str = Field(..., min_length=1, description="File name with its extension, e.g. 'Europe plan.csv'")
    content_base64: str = Field(..., min_length=1, description="The file's bytes, base64-encoded")
    mime_type: Optional[str] = Field(None, description="Optional; the extension decides how the file is read")


class SessionQuery(BaseModel):
    user_id: str = Field(..., min_length=1, description="User ID")
    session_id: str = Field(..., min_length=1, description="Session ID")
    message: str = Field("", description="Message to send to the agent (may be empty when files are attached)")
    files: list[Attachment] = Field(default_factory=list, description="Optional files attached to the message")


class SessionResponse(BaseModel):
    success: bool
    message: str
    data: Optional[dict] = None


def _ui():
    from ui import app as U      # imported late: ui.app imports this module at its end
    return U


def _need(user_id: str, session_id: str) -> dict:
    s = store.get(APP, user_id, session_id)
    if s is None:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found for user {user_id}")
    s.setdefault("state", {})
    return s


def _reply(author: str, text: str, meta: dict | None = None) -> dict:
    return {"text": text, "author": author, "finish_reason": "STOP", "usage": {}, "timestamp": time.time(),
            "metadata": meta or {"kind": "answer"}}


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload)}\n\n"


def base_url(request: Request) -> str:
    """The public address of this service (for dashboard links)."""
    env = os.environ.get("PUBLIC_URL", "").strip().rstrip("/")
    if env:
        return env
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme).split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc).split(",")[0].strip()
    return f"{proto}://{host}"


def dashboard_url(base: str, run_id: str) -> str:
    return f"{base}/dashboard/{run_id}"


# --------------------------------------------------------------------------- #
# Texts
# --------------------------------------------------------------------------- #
def _month(ym: str) -> str:
    names = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    try:
        y, m = str(ym)[:7].split("-")
        return f"{names[int(m) - 1]} {y}"
    except Exception:  # noqa: BLE001
        return str(ym)


def plan_brief(run_id: str) -> str:
    """A short written brief of a plan (Markdown), from the same numbers as the Plan summary."""
    s = reports.build_report(run_id)
    if not s.get("skus"):
        return "This plan has no results yet."
    ds = s.get("demand_supply") or {}
    gap = max(0, (ds.get("demand") or 0) - (ds.get("supply") or 0))
    y, m = (int(x) for x in str(s["cycle"])[:7].split("-"))
    t = y * 12 + m - 1 + max(1, s.get("months") or 1) - 1
    span = f"{_month(s['cycle'])} – {_month(f'{t // 12}-{t % 12 + 1:02d}')}"
    adj = s.get("adj_pct") or 0
    lines = [f"**Plan for {span}**: {s['consensus_units']:,} units across {s['regions']} regions and {s['skus']} products "
             f"({adj:+.1%} vs the statistical forecast). Revenue **${s['revenue']:,.0f}** at a **{s['net_pct']:.1%} net margin** "
             f"(landed cost ${s['landed']:,.0f})."]
    if ds.get("demand"):
        lines.append(f"Planned supply covers **{min(1, ds.get('fill_rate') or 0):.1%}** of demand"
                     + (f" — {gap:,} units short across {ds.get('short_months')} product-months." if gap else "."))
    risks = s.get("top_risks") or []
    if risks:
        lines.append(f"\n**{len(risks)} product(s) need action:**")
        lines += [f"- **{r['product']}** ({r['level']}): {r['issues']}" for r in risks]
    else:
        lines.append("No product is at high supply risk.")
    return "\n".join(lines)


def _narrative(run_id: str) -> str:
    n = reports.narrative_for(run_id)
    if not n.get("text"):
        return plan_brief(run_id)
    out = []
    for ln in (x.strip() for x in n["text"].splitlines()):
        if not ln:
            continue
        head = re.sub(r"\s*\(.*\)\s*$", "", ln)
        if re.fullmatch(r"[A-Z][A-Z &/-]{3,}:?", head):
            out.append(f"\n**{head.rstrip(':').capitalize()}**")
        else:
            out.append(ln)
    return "\n".join(out).strip()


def _uploads(session: dict) -> list[dict]:
    return session["state"].setdefault("uploads", [])


def _upload_status(session: dict) -> str:
    ups = _uploads(session)
    regions = [u for u in ups if u["role"] == "region"]
    master = next((u for u in ups if u["role"] == "master"), None)
    if not ups:
        return "No files uploaded in this chat yet."
    lines = [f"**Files ready ({len(ups)}):**"]
    lines += [f"- {u['original']}" + (f" ({u['note']})" if u.get("note") else "") for u in regions]
    lines.append(f"- {master['original']} — product master" if master
                 else "- No product master: the latest stored one is used (it holds stock, capacity, lead times and costs).")
    return "\n".join(lines)


def intro(session: dict) -> str:
    has_plan = bool(session["state"].get("run_id"))
    text = (f"Hi! I'm the **{AGENT}**. I turn your regions' monthly demand forecasts into one checked supply plan "
            "in about a minute.\n\n"
            "**What I can do**\n"
            "- Combine every region's forecast, in any format, into one consolidated plan\n"
            "- Check it against Google's TimesFM statistical forecast and its accuracy\n"
            "- Find where stock will run out, and what to reorder, how much and by when\n"
            "- Work out landed cost, revenue and margin, and the cheapest freight that arrives in time\n"
            "- Answer questions and run what-ifs on the plan, and give you a dashboard and downloadable files\n\n"
            "**What to upload**\n"
            "1. **One file per region** with monthly figures: region, product or SKU, month, the team forecast, "
            "and if you have them the statistical baseline and actual usage. Excel, CSV, TSV, JSON, ODS, Parquet "
            "or PDF tables; column names may vary.\n"
            "2. **The product master** (optional): stock on hand, plant capacity, lead times, prices and costs. "
            "Put \"product master\" in its file name.\n\n"
            "Regions you don't upload are taken from the latest stored data.\n\n")
    if has_plan:
        text += "This chat already has a plan: ask me anything about it, or upload new files and say **build plan**."
    elif _uploads(session):
        text += _upload_status(session) + "\n\nSay **build plan** when you're ready."
    else:
        text += ("Attach your files, then say **build plan**. I'll show each step as it runs. "
                 "No files? Say **build plan from stored data** to plan on the latest stored data.")
    return text


def _files_text(run_id: str, base: str) -> str:
    return ("**Your files** (in this chat's files):\n"
            "- `plan_summary.pdf` — the plan summary report\n"
            "- `consolidated_plan.xlsx` — the full workbook (14 sheets)\n"
            "- `consolidated_data.csv` — every region, product and month in one table\n\n"
            f"**Dashboard:** [open the dashboard]({dashboard_url(base, run_id)}) (opens in a new tab)")


# --------------------------------------------------------------------------- #
# Uploads
# --------------------------------------------------------------------------- #
def add_files(session: dict, items: list[tuple[str, bytes]]) -> tuple[list[dict], list[str]]:
    """Convert each file to Excel and keep it with the session. A product master (by name)
    replaces the previous one; a file with the same name replaces the earlier upload."""
    from shared import convert
    ups, added, problems = _uploads(session), [], []
    for original, data in items:
        original = store.safe_name(original)
        if len(ups) >= MAX_UPLOADS:
            problems.append(f"{original}: a chat holds at most {MAX_UPLOADS} files")
            continue
        if len(data) > MAX_FILE_MB * 1024 * 1024:
            problems.append(f"{original}: larger than {MAX_FILE_MB} MB")
            continue
        if not data:
            problems.append(f"{original}: the file is empty")
            continue
        try:
            new, xlsx, note = convert.to_xlsx(original, data)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        role = "master" if _IS_MASTER.search(original) else "region"
        for old in [u for u in ups if (role == "master" and u["role"] == "master") or u["original"] == original]:
            store.delete_file(session["appName"], session["userId"], session["id"], old["name"])
            ups.remove(old)
        stored = store.save_file(session["appName"], session["userId"], session["id"],
                                 ("master__" if role == "master" else "") + new, xlsx)
        entry = {"name": stored, "original": original, "role": role, "note": note or "", "size": len(data)}
        ups.append(entry)
        added.append(entry)
    return added, problems


def upload_reply(session: dict, added: list[dict], problems: list[str]) -> str:
    parts = []
    if added:
        parts.append(f"Got {len(added)} file(s): " + ", ".join(
            u["original"] + (" (product master)" if u["role"] == "master" else "") for u in added) + ".")
    if problems:
        parts.append("**Couldn't use:**\n" + "\n".join(f"- {p}" for p in problems))
    parts.append(_upload_status(session))
    if any(u["role"] == "region" for u in _uploads(session)):
        parts.append("Add more files, or say **build plan** to start.")
    else:
        parts.append("Now upload the regional forecast files, then say **build plan**.")
    return "\n\n".join(parts)


def _decode(att: Attachment) -> tuple[str, bytes]:
    raw = att.content_base64.split(",", 1)[1] if att.content_base64.startswith("data:") else att.content_base64
    try:
        return att.filename, base64.b64decode(raw, validate=False)
    except (binascii.Error, ValueError):
        return att.filename, b""


# --------------------------------------------------------------------------- #
# What a message does
# --------------------------------------------------------------------------- #
def _history(session: dict) -> str:
    turns = []
    for e in session.get("events", [])[-HISTORY_TURNS:]:
        text = " ".join(p.get("text", "") for p in (e.get("content") or {}).get("parts", []))
        who = "User" if e.get("author") == "user" else "Assistant"
        turns.append(f"{who}: {text[:1500]}")
    return "\n".join(turns)


async def _ask_analyst(run_id: str, question: str, history: str) -> str:
    from google.genai import types
    U = _ui()
    sid = "askai-" + uuid.uuid4().hex[:10]
    await U._session_service.create_session(app_name="sop_adk_chat", user_id="askai", session_id=sid)
    prompt = (f"run_id={run_id}\n"
              f"You are the {AGENT}. Answer only questions about this supply plan (demand, supply, stock, "
              "reorders, freight, costs, margins, usage history, what changed, what-ifs). If the question is about "
              "anything else, say in one sentence that you can only help with this plan, and suggest a question "
              "you can answer.\n")
    if history:
        prompt += "CONVERSATION SO FAR (for context; answer only the new question):\n" + history + "\n"
    prompt += f"QUESTION: {question}"
    answer = ""
    try:
        async for event in U._analyst_runner.run_async(
                user_id="askai", session_id=sid,
                new_message=types.Content(role="user", parts=[types.Part(text=prompt)])):
            if not (event.get_function_calls() or []):
                t = U._event_text(event)
                if t:
                    answer = t
    finally:
        await U._session_service.delete_session(app_name="sop_adk_chat", user_id="askai", session_id=sid)
    return answer or "I couldn't produce an answer. Please try rephrasing the question."


Reply = tuple[str, str, dict]


async def _build(session: dict, message: str, base: str) -> AsyncGenerator[Reply, None]:
    """Build a plan from the uploads (plus the latest stored data for whatever is missing),
    yielding one reply per step, then the plan summary."""
    from shared import bq_data
    U = _ui()
    app, user, sid = session["appName"], session["userId"], session["id"]
    ups = _uploads(session)
    regions = [u for u in ups if u["role"] == "region"]
    master = next((u for u in ups if u["role"] == "master"), None)
    if not regions and not _STORED.search(message):
        yield AGENT, ("I need the regional forecast files first. Attach one file per region (and the product master "
                      "if you have it), then say **build plan**. To plan on the latest stored data instead, say "
                      "**build plan from stored data**."), {"kind": "needs_files"}
        return
    files = [(u["original"].rsplit(".", 1)[0] + ".xlsx", store.read_file(app, user, sid, u["name"]) or b"") for u in regions]
    files = [(n, b) for n, b in files if b]
    pm = store.read_file(app, user, sid, master["name"]) if master else None
    files, pm, added, pm_stored = await asyncio.to_thread(bq_data.with_current_data, files, pm)
    if not files:
        yield AGENT, "There is no regional data to plan from: no files in this chat and no stored data yet. Upload the regional files first.", {"kind": "needs_files"}
        return
    run_id = uuid.uuid4().hex[:12]
    src = [f"{len(regions)} uploaded file(s)"] if regions else []
    if added:
        src.append("the latest stored data for " + ", ".join(a.replace("_", " ") for a in added))
    pm_text = ("your product master" if master else "the stored product master" if pm_stored
               else "no product master (stock and cost checks are limited)")
    yield AGENT, (f"Building the plan from {' and '.join(src)}, with {pm_text}. Five steps, about a minute: "
                  "Data Steward → Forecaster → Stock Planner and Cost → summary and workbook."), \
        {"kind": "step", "step": "start", "label": "Start", "state": "running", "index": 0, "total": len(_STEPS),
         "run_id": run_id}
    ok, done = False, {}
    async for ln in U.full_run_lines(run_id, files, pm, {"source": "AskAI", "bq_regions": added, "pm_from_bq": pm_stored}):
        m = json.loads(ln)
        kind = m.get("type")
        if kind == "step":
            key = m.get("key")
            label = _LABEL.get(key, key)
            state = m.get("state")
            mark = {"running": "⏳", "done": "✓", "error": "⚠"}.get(state, "•")
            meta = {"kind": "step", "step": key, "label": label, "state": state, "total": len(_STEPS),
                    "index": _STEPS.index(key) + 1 if key in _STEPS else 0, "run_id": run_id}
            if m.get("via"):
                meta["via"] = m["via"]
            yield AGENT, f"{mark} **{label}** — {m.get('text') or state}", meta
        elif kind == "error":
            yield AGENT, "The run stopped: " + (m.get("text") or "unknown error"), {"kind": "error", "run_id": run_id}
        elif kind == "done":
            ok, done = True, m
    if not ok:
        return
    st = session["state"]
    st["run_id"] = run_id
    st.setdefault("plans", []).append(run_id)
    st["uploads"] = []
    await asyncio.to_thread(store.clear_files, app, user, sid)
    brief = await asyncio.to_thread(plan_brief, run_id)
    head = ((done.get("changes") or {}).get("headline") or "") if isinstance(done.get("changes"), dict) else ""
    ai = done.get("ai_calls") or {}
    text = ("**The plan is ready.**\n\n" + brief
            + (f"\n\n**What changed since the last plan:** {head}" if head else "")
            + "\n\n" + _files_text(run_id, base)
            + (f"\n\n_AI calls: {ai.get('pipeline', 0)} in the pipeline, {ai.get('narrative', 0)} for the summary._" if ai else "")
            + "\n\nAsk me anything about the plan, e.g. *Which products may run out?*, *What should we reorder now?* "
              "or *What if demand rises 20%?*")
    yield AGENT, text, {"kind": "summary", "run_id": run_id, "dashboard_url": dashboard_url(base, run_id),
                        "artifacts": list(_FILES)}


async def _respond(session: dict, message: str, base: str) -> AsyncGenerator[Reply, None]:
    """(author, text, metadata) replies to one message."""
    U = _ui()
    msg = message.strip()
    st = session["state"]
    if not msg:
        return
    if _CLEAR.search(msg) and not _BUILD.search(msg):
        await asyncio.to_thread(store.clear_files, session["appName"], session["userId"], session["id"])
        st["uploads"] = []
        yield AGENT, "Cleared the uploaded files. Attach new ones, then say **build plan**.", {"kind": "upload"}
        return
    if _BUILD.search(msg):
        async for r in _build(session, msg, base):
            yield r
        return
    if _GREETING.search(msg) and len(msg) <= 80:
        yield AGENT, intro(session), {"kind": "intro"}
        return
    if _USE_LATEST.search(msg):
        rid = await asyncio.to_thread(U._default_run)
        if not rid:
            yield AGENT, "There is no stored plan yet. Upload the regional files and say **build plan**.", {"kind": "needs_files"}
            return
        st["run_id"] = rid
        yield AGENT, ("Using the latest plan.\n\n" + await asyncio.to_thread(plan_brief, rid) + "\n\n" + _files_text(rid, base)), \
            {"kind": "summary", "run_id": rid, "dashboard_url": dashboard_url(base, rid), "artifacts": list(_FILES)}
        return
    run_id = st.get("run_id")
    if not run_id:
        yield AGENT, ("There's no plan in this chat yet, so I can't answer that.\n\n" + _upload_status(session)
                      + "\n\nUpload the regional files and say **build plan**, or say **hi** to see what I need."), \
            {"kind": "needs_files"}
        return
    if _DASHBOARD.search(msg) and len(msg) <= 120:
        url = dashboard_url(base, run_id)
        yield AGENT, (f"[Open the dashboard]({url}) — it opens in a new tab with every chart for this plan, "
                      "the region and product filters, and the what-if sliders."), {"kind": "dashboard", "run_id": run_id,
                                                                                    "dashboard_url": url}
        return
    if _FILES_ASK.search(msg) and len(msg) <= 120 and not re.search(r"\b(which|what|why|how|when|where)\b.{0,20}\b(product|region|stock|cost|margin)", msg, re.I):
        yield AGENT, _files_text(run_id, base), {"kind": "files", "run_id": run_id, "artifacts": list(_FILES),
                                                 "dashboard_url": dashboard_url(base, run_id)}
        return
    if _SUMMARY.search(msg):
        yield AGENT, await asyncio.to_thread(_narrative, run_id), {"kind": "answer", "run_id": run_id}
        return
    yield AGENT, await _ask_analyst(run_id, msg, _history(session)), {"kind": "answer", "run_id": run_id}


async def _handle(body: SessionQuery, base: str) -> AsyncGenerator[Reply, None]:
    """Answer a message (and its attached files) and keep the exchange in the session."""
    session = await asyncio.to_thread(_need, body.user_id, body.session_id)
    inv = "e-" + uuid.uuid4().hex[:12]
    names = [a.filename for a in body.files]
    said = body.message.strip() or ""
    session["events"].append(store.event("user", said + (("\n" if said else "") + "📎 " + ", ".join(names) if names else ""), inv))
    try:
        if body.files:
            added, problems = await asyncio.to_thread(add_files, session, [_decode(a) for a in body.files])
            text = upload_reply(session, added, problems)
            session["events"].append(store.event(AGENT, text, inv))
            yield AGENT, text, {"kind": "upload", "uploaded": [u["original"] for u in added], "problems": problems}
            if not said:
                return
        async for author, text, meta in _respond(session, said, base):
            session["events"].append(store.event(author, text, inv))
            yield author, text, meta
    finally:
        await asyncio.to_thread(store.save, session)
        try:
            from shared import bq_store
            rid = session["state"].get("run_id") or ""
            bq_store.append_later("chat_messages", rid, {"ts": _ui()._now(), "role": "user", "content": said or "(files)",
                                                         "conversation_id": "askai-" + body.session_id[:20]})
        except Exception:  # noqa: BLE001 - history is best-effort
            pass


def _error(exc: Exception) -> tuple[int, str]:
    text = str(exc).lower()
    if any(t in text for t in ("429", "resource_exhausted", "quota", "rate limit")):
        return 429, "Error 429: the assistant is getting a lot of requests right now. Please try again in a few seconds."
    if any(t in text for t in ("503", "unavailable", "overloaded")):
        return 503, "Error 503: the AI service is temporarily unavailable. Please try again shortly."
    if any(t in text for t in ("504", "deadline", "timeout", "timed out")):
        return 504, "Error 504: the request took too long. Please try again."
    return 500, "Error 500: SupplyIQ could not process this request. Please try again; the server logs have the details."


async def _limit_builds(request: Request, body: SessionQuery) -> None:
    """A message that builds a plan counts against the run limit as well as the ask limit."""
    if _BUILD.search(body.message or ""):
        await guards.RUN(request)


def _check_body(body: SessionQuery) -> None:
    if not body.message.strip() and not body.files:
        raise HTTPException(status_code=422, detail="Send a message, files, or both.")


# --------------------------------------------------------------------------- #
# Endpoints
# --------------------------------------------------------------------------- #
@router.post("/create_session", response_model=SessionResponse)
async def create_session(body: SessionCreate):
    if not store.valid_id(body.user_id):
        raise HTTPException(status_code=400, detail="user_id may contain letters, digits and . _ @ - only")
    session = await asyncio.to_thread(store.create, APP, body.user_id, {"uploads": [], "run_id": None})
    return SessionResponse(success=True, message=f"Session created for user {body.user_id}",
                           data={"user_id": body.user_id, "session": session})


@router.get("/list_sessions/{user_id}", response_model=SessionResponse)
async def list_sessions(user_id: str):
    sessions = await asyncio.to_thread(store.list_for, APP, user_id)
    return SessionResponse(success=True, message=f"Sessions retrieved for user {user_id}",
                           data={"user_id": user_id, "sessions": {"sessions": sessions}})


@router.get("/get_session/{user_id}/{session_id}")
async def get_session(user_id: str, session_id: str):
    return await asyncio.to_thread(_need, user_id, session_id)


@router.delete("/delete_session/{user_id}/{session_id}", response_model=SessionResponse)
async def delete_session(user_id: str, session_id: str):
    if not await asyncio.to_thread(store.delete, APP, user_id, session_id):
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found for user {user_id}")
    return SessionResponse(success=True, message=f"Session {session_id} deleted successfully for user {user_id}",
                           data={"user_id": user_id, "session_id": session_id, "deleted": True})


@router.post("/query", response_model=SessionResponse, dependencies=[Depends(guards.ASK)])
async def query(body: SessionQuery, request: Request):
    _check_body(body)
    await _limit_builds(request, body)
    responses = []
    try:
        async for author, text, meta in _handle(body, base_url(request)):
            responses.append(_reply(author, text, meta))
    except HTTPException:
        raise
    except Exception as exc:
        log.exception("AskAI query failed for session %s", body.session_id)
        status, message = _error(exc)
        raise HTTPException(status_code=status, detail=message)
    return SessionResponse(success=True, message="Query completed",
                           data={"user_id": body.user_id, "session_id": body.session_id, "query": body.message,
                                 "ai_responses": responses, "raw_events": [], "total_events": len(responses)})


@router.post("/query/stream", dependencies=[Depends(guards.ASK)])
async def query_stream(body: SessionQuery, request: Request):
    _check_body(body)
    # checked before streaming starts, so an unknown session is a real 404
    await asyncio.to_thread(_need, body.user_id, body.session_id)
    await _limit_builds(request, body)
    base = base_url(request)

    async def gen():
        n = 0
        ids = {"user_id": body.user_id, "session_id": body.session_id}
        try:
            async for author, text, meta in _handle(body, base):
                n += 1
                yield _sse({"type": "ai_response", "content": _reply(author, text, meta), **ids, "event_number": n})
            yield _sse({"type": "complete", "content": f"Stream completed - {n} AI response(s) received",
                        **ids, "total_events": n})
        except Exception as exc:  # noqa: BLE001
            log.exception("AskAI stream failed for session %s", body.session_id)
            status, message = _error(exc)
            yield _sse({"type": "error", "code": status, "content": message, **ids})

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"})


@router.post("/upload/{user_id}/{session_id}", response_model=SessionResponse)
async def upload(user_id: str, session_id: str, files: list[UploadFile] = File(...)):
    """Attach files to the chat (multipart, field name `files`, repeat it per file). They are converted
    to Excel and kept with the session until the next "build plan"; the agent's reply is returned
    in data.ai_responses and saved in the session like any other reply."""
    session = await asyncio.to_thread(_need, user_id, session_id)
    items = [(f.filename or "file", await f.read()) for f in files]
    added, problems = await asyncio.to_thread(add_files, session, items)
    text = upload_reply(session, added, problems)
    inv = "e-" + uuid.uuid4().hex[:12]
    session["events"].append(store.event("user", "📎 " + ", ".join(n for n, _ in items), inv))
    session["events"].append(store.event(AGENT, text, inv))
    await asyncio.to_thread(store.save, session)
    meta = {"kind": "upload", "uploaded": [u["original"] for u in added], "problems": problems}
    return SessionResponse(success=bool(added), message=f"{len(added)} file(s) uploaded" + (f", {len(problems)} rejected" if problems else ""),
                           data={"user_id": user_id, "session_id": session_id, "uploaded": added, "problems": problems,
                                 "uploads": _uploads(session), "ai_responses": [_reply(AGENT, text, meta)]})


@router.delete("/delete_upload/{user_id}/{session_id}/{filename:path}", response_model=SessionResponse)
async def delete_upload(user_id: str, session_id: str, filename: str):
    session = await asyncio.to_thread(_need, user_id, session_id)
    ups = _uploads(session)
    name = filename.split("/", 1)[1] if filename.startswith("uploads/") else filename
    hit = [u for u in ups if name in (u["original"], u["name"])]
    if not hit:
        raise HTTPException(status_code=404, detail=f"Upload {filename} not found in session {session_id}")
    for u in hit:
        await asyncio.to_thread(store.delete_file, APP, user_id, session_id, u["name"])
        ups.remove(u)
    await asyncio.to_thread(store.save, session)
    return SessionResponse(success=True, message=f"Removed {filename}",
                           data={"user_id": user_id, "session_id": session_id, "uploads": ups})


def _files(run_id: str | None) -> list[str]:
    if not run_id or not S.has_json(run_id, "intake.json"):
        return []
    names = list(_FILES)
    if S.read_output(run_id) is None:            # no workbook yet: no xlsx
        names.remove("consolidated_plan.xlsx")
    return names


@router.get("/list_artifacts/{user_id}/{session_id}", response_model=SessionResponse)
async def list_artifacts(user_id: str, session_id: str, request: Request):
    """The chat's files: the plan's summary PDF, workbook and CSV once a plan is built, the files
    uploaded since (as uploads/<name>), and a link to the plan's dashboard."""
    session = await asyncio.to_thread(_need, user_id, session_id)
    run_id = session["state"].get("run_id")
    names = await asyncio.to_thread(_files, run_id)
    arts = [{"filename": n, "kind": "plan", "versions": [0], "latest_version": 0} for n in names]
    arts += [{"filename": "uploads/" + u["original"], "kind": "upload", "role": u["role"], "versions": [0],
              "latest_version": 0} for u in _uploads(session)]
    links = [{"title": "Dashboard", "url": dashboard_url(base_url(request), run_id)}] if names else []
    return SessionResponse(success=True, message=f"Artifacts retrieved for session {session_id}",
                           data={"user_id": user_id, "session_id": session_id, "run_id": run_id,
                                 "artifacts": arts, "links": links})


@router.get("/get_artifact/{user_id}/{session_id}/{filename:path}")
async def get_artifact(user_id: str, session_id: str, filename: str, version: Optional[int] = None):
    from shared import exporters
    session = await asyncio.to_thread(_need, user_id, session_id)
    if filename.startswith("uploads/"):
        u = next((u for u in _uploads(session) if u["original"] == filename[8:]), None)
        data = await asyncio.to_thread(store.read_file, APP, user_id, session_id, u["name"]) if u else None
        if data is None:
            raise HTTPException(status_code=404, detail=f"Artifact {filename} not found in session {session_id}")
        return Response(content=data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f"inline; filename*=UTF-8''{quote(u['name'])}"})
    filename = _ALIASES.get(filename, filename)
    run_id = session["state"].get("run_id")
    if filename not in _FILES or not run_id:
        raise HTTPException(status_code=404, detail=f"Artifact {filename} not found in session {session_id}")
    try:
        data, media, _ = await asyncio.to_thread(exporters.export, run_id, _FILES[filename])
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Artifact {filename} not found in session {session_id}")
    return Response(content=data, media_type=media,
                    headers={"Content-Disposition": f"inline; filename*=UTF-8''{quote(filename)}"})


@router.get("/")
async def root():
    return {"message": f"SupplyIQ {AGENT} API (AskAI contract)", "app_name": APP, "agent": AGENT}


@router.get("/health")
async def health():
    return {"status": "healthy", "runner_initialized": True}
