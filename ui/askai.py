"""The Stock Forecasting Agent: SupplyIQ as a chat agent in AskAI (the agent-catalog chat app).
Same contract as the other AskAI agents (Infra-Neo's api/app.py), plus file upload.
The guide for the UI team is docs/ASKAI_INTEGRATION.md.

Mounted on the SupplyIQ service under /askai, so the agent's base URL in AskAI's
agents.properties is   https://<stock-agent URL>/askai

    POST   /create_session                          {user_id}                        -> a new session + a welcome reply
    GET    /list_sessions/{user_id}                                                  -> the user's chats (with titles)
    GET    /get_session/{user_id}/{session_id}                                       -> one chat: events, state.build
    DELETE /delete_session/{user_id}/{session_id}
    POST   /query                                   {user_id, session_id, message, files?}  -> data.ai_responses
    POST   /query/stream                            same body                        -> SSE, one event per reply
    POST   /upload/{user_id}/{session_id}           multipart: files=<file> (repeat)
    DELETE /delete_upload/{user_id}/{session_id}/{filename}
    GET    /list_artifacts/{user_id}/{session_id}
    GET    /get_artifact/{user_id}/{session_id}/{filename}
    GET    /  /health  /openapi.json

Opened by the user's browser from a link in a reply (no API key; the link is signed, shared/links.py):
    GET    /files/{run_id}/{filename}?t=            one of the plan's files
    GET    /upload_page/{user_id}/{session_id}?t=   a page to add files to the chat (POST: its upload)
    GET    /templates/{name}                        the two Excel templates (public)

How a message is handled: ui/intents.py decides what it asks for. Each message runs as its own
task, so when the user leaves the chat the work still finishes and is saved; the stream only
reads along. A running build is visible in get_session as state.build.

Every reply is Markdown text that works on its own, plus metadata: `kind` and, when useful,
`attachments` (files), `actions` (links to open), `suggestions` (quick replies), `upload`, and
`short_text` (the text without its file list, for a UI that draws the attachments itself).
Sessions and uploads live in the run-store (shared/session_store.py), not in memory, so they
work across Cloud Run instances.

Who may see what: ASKAI_API_KEY proves the caller is AskAI, the X-User-Token header proves the user
(shared/user_token.py). A chat is only found under its own user, and it only reads plans that the user
built (state.plan_log, written by code when a build ends).
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
import html
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import AsyncGenerator, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from engine import config as C
from shared import convert, links, reports, templates, user_token
from shared import run_store as S
from shared import session_store as store
from shared.cloud_log import get_logger
from ui import guards, intents

log = get_logger("supplyiq.askai")
APP = "supplyiq"
AGENT = os.environ.get("ASKAI_AGENT_NAME", "Stock Forecasting Agent")
DESCRIPTION = ("Turns your regions' monthly demand forecasts into one checked supply plan: stock-out risks, what to reorder, "
               "freight, cost and margin, with a dashboard and downloadable files.")
HISTORY_MESSAGES = 20                 # earlier messages passed to the model as context ...
HISTORY_CHARS = 12000                 # ... newest first, up to this much text
MAX_FILE_MB = 25
MAX_UPLOADS = 30
KEEP_ALIVE_S = 15                     # a comment line on a quiet stream, so proxies don't close it
BUILD_BEAT_S = 20                     # a running build updates state.build at least this often ...
BUILD_STALE_S = 150                   # ... so one silent for this long was interrupted

# the plan's files: name -> (export format, title, what it is)
FILES = {
    "plan_summary.pdf": ("pdf", "Plan summary (PDF)",
                         "The report to read and share: executive summary, headline figures, demand by region, product "
                         "margins, supply risks and the plan by month"),
    "consolidated_plan.xlsx": ("xlsx", "Full plan workbook (Excel)",
                               "Everything behind the plan on separate sheets: summary, reorder plan, statistical forecast, "
                               "demand vs supply, supply lanes, costs, usage history and all the data"),
    "consolidated_data.csv": ("csv", "Data table (CSV)", "Every region, product and month in one table, for your own analysis"),
    "consolidated_data.json": ("json", "Data and results (JSON)", "The same data with the plan, risks and costs, for other systems"),
    "consolidated_plan.ods": ("ods", "Full plan workbook (OpenDocument)", "The workbook for LibreOffice or Google Sheets"),
}
_ALIASES = {"plan_report.pdf": "plan_summary.pdf"}
_STEPS = ["data_steward", "forecaster", "stock_planner", "cost", "workbook"]
_LABEL = {"data_steward": "Data Steward", "forecaster": "Forecaster", "stock_planner": "Stock Planner",
          "cost": "Cost", "workbook": "Summary and workbook"}
_FROM = {"upload": "your files", "previous_plan": "the earlier plan in this chat", "shared_data": "the shared company data"}

BUILD = {"label": "Build plan", "message": "build plan"}
STORED = {"label": "Use company data", "message": "build plan from stored data"}
WHAT_TO_UPLOAD = {"label": "What should I upload?", "message": "What should I upload?"}
OPEN_DASHBOARD = {"label": "Open the dashboard", "message": "open the dashboard"}
GET_FILES = {"label": "Download files", "message": "give me the files"}
QUESTIONS = [{"label": q, "message": q} for q in
             ("Which products may run out?", "What should we reorder now?", "What if demand rises 20%?")]


def _check_key(request: Request) -> None:
    key = os.environ.get("ASKAI_API_KEY", "").strip()
    if not key:
        if os.environ.get("K_SERVICE"):       # Cloud Run: never open by accident
            log.error("ASKAI_API_KEY is not set: every call is refused. Set it from Secret Manager.")
            raise HTTPException(status_code=503, detail="The agent has no API key configured.")
        return
    auth = request.headers.get("authorization", "")
    given = auth[7:].strip() if auth.lower().startswith("bearer ") else request.headers.get("x-api-key", "")
    if not hmac.compare_digest(given.encode(), key.encode()):
        raise HTTPException(status_code=401, detail="Missing or wrong API key.")


async def _check_user(request: Request) -> None:
    """The user_id of the call (in the path, else in the JSON body) must be the user the token was made for."""
    if not user_token.required() or (request.method == "GET" and "user_id" not in request.path_params):
        return                                # about, health: no user's data
    try:
        user = user_token.user_of(request.headers.get(user_token.HEADER, ""))
    except ValueError as exc:
        raise HTTPException(status_code=401, detail=str(exc))
    asked = request.path_params.get("user_id")
    if asked is None:
        body = await request.json()
        asked = body.get("user_id") if isinstance(body, dict) else None
    if asked != user:
        raise HTTPException(status_code=403, detail="user_id is not the user the token was made for.")


router = APIRouter(dependencies=[Depends(_check_key), Depends(_check_user)])
public = APIRouter()                  # opened from a link in a browser tab: a signature instead of the key


class SessionCreate(BaseModel):
    user_id: str = Field(..., min_length=1, description="The signed-in user's id: letters, digits and . _ @ -",
                         examples=["john.smith@company.com"])


class Attachment(BaseModel):
    filename: str = Field(..., min_length=1, description="File name with its extension, e.g. 'Europe plan.csv'")
    content_base64: str = Field(..., min_length=1, description="The file's bytes, base64-encoded")
    mime_type: Optional[str] = Field(None, description="Optional; the extension decides how the file is read")


class SessionQuery(BaseModel):
    user_id: str = Field(..., min_length=1, description="The signed-in user's id", examples=["john.smith@company.com"])
    session_id: str = Field(..., min_length=1, description="data.session.id from create_session")
    message: str = Field("", max_length=8000, description="What the user typed (may be empty when files are attached)",
                         examples=["build plan"])
    files: list[Attachment] = Field(default_factory=list, description="Optional files attached to the message")
    stream_text: bool = Field(False, description="/query/stream only: also send `text_delta` events (the reply word by word) and "
                                                 "`activity` events (what the agent is looking up)")


class SessionResponse(BaseModel):
    success: bool
    message: str
    data: Optional[dict] = None


def _ui():
    from ui import app as U      # imported late: ui.app imports this module at its end
    return U


def _plans(session: dict) -> list[str]:
    """The plans this chat may read and link to: those its user built (see _own_plans)."""
    st = session["state"]
    built = st.get("plan_log") or {}
    return [p for p in dict.fromkeys((st.get("plans") or []) + ([st["run_id"]] if st.get("run_id") else [])) if p in built]


def _own_plans(session: dict) -> None:
    """Drop plans the user did not build. `plan_log` gets an entry when a build ends, or when the user
    takes over a plan from another of their chats; older versions could attach anyone's newest plan."""
    st = session["state"]
    mine = _plans(session)
    if st.get("plans") and st["plans"] != mine:
        st["plans"] = mine
    if st.get("run_id") and st["run_id"] not in mine:
        st["run_id"] = mine[-1] if mine else None


def _latest_own_plan(user_id: str) -> tuple[str, dict] | None:
    """The newest plan in any of this user's chats: (run id, its plan_log entry)."""
    found = {rid: info for s in store.list_for(APP, user_id) for rid, info in ((s.get("state") or {}).get("plan_log") or {}).items()}
    for rid in sorted(found, key=lambda r: found[r].get("built_at") or 0, reverse=True):
        if S.has_json(rid, "forecast.json"):
            return rid, found[rid]
    return None


def _need(user_id: str, session_id: str) -> dict:
    s = store.get(APP, user_id, session_id)
    if s is None:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found for user {user_id}")
    s.setdefault("state", {})
    _own_plans(s)
    return s


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload)}\n\n"


def base_url(request: Request) -> str:
    """The public address of this service (for links): PUBLIC_URL when set, else the request's own."""
    env = os.environ.get("PUBLIC_URL", "").strip().rstrip("/")
    if env:
        return env
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme).split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc).split(",")[0].strip()
    return f"{proto}://{host}"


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


def _region(r: str) -> str:
    return str(r).replace("_", " ")


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1] if items else ""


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
                     + (f"; {gap:,} units short across {ds.get('short_months')} product-months." if gap else "."))
    risks = s.get("top_risks") or []
    if risks:
        lines.append(f"\n**{len(risks)} product{'s need' if len(risks) != 1 else ' needs'} action:**")
        nice = lambda t: re.sub(r"\b20\d\d-[01]\d\b", lambda m: _month(m.group()), str(t))      # noqa: E731
        lines += [f"- **{r['product']}** ({r['level']}): {nice(r['issues'])}" for r in risks]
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


def _upload_line(u: dict) -> str:
    if u["role"] == "master":
        text = f"product master, {u['products']} products" if u.get("products") else "product master"
    elif u.get("regions"):
        text = (f"{_join([_region(r) for r in u['regions']])}, {u['products']} products, "
                f"{_month(u['first'])} – {_month(u['last'])} ({u['forecast_months']} months to plan)")
    else:
        text = "regional file"
    return f"- **{u['original']}**: {text}" + "".join(f"\n  - ⚠ {w}" for w in u.get("warnings") or [])


_SHARED: dict = {"at": 0.0, "regions": [], "master": False}


def _shared_data() -> dict:
    """What the shared company data holds (asked at most every 5 minutes); nothing when sharing is off."""
    from shared import bq_data
    if not bq_data.sharing_on():
        return {"regions": [], "master": False}
    if time.time() - _SHARED["at"] > 300:
        try:
            d = bq_data.summary() if bq_data.bq_store.enabled() else {}
        except Exception:  # noqa: BLE001 - only used to word a reply
            d = {}
        _SHARED.update(at=time.time(), regions=[r["region"] for r in d.get("regions") or []], master=bool(d.get("product_master")))
    return _SHARED


def _gaps_text(session: dict) -> str:
    """What the uploads don't cover, and where it would come from."""
    from shared import bq_data
    ups = _uploads(session)
    have = {r for u in ups for r in u.get("regions") or []}
    run_id = session["state"].get("run_id")
    prior = [r for r, part in (bq_data.plan_regions(run_id) if run_id else {}).items()
             if r not in have and bq_data.has_plan_months(part)]
    shared = _shared_data()
    rest = [r for r in shared["regions"] if r not in have and r not in prior]
    out = []
    if prior:
        out.append(f"{_join([_region(r) for r in prior])} will come from the earlier plan in this chat.")
    if rest:
        out.append(f"{_join([_region(r) for r in rest])} will come from the shared company data.")
    if not any(u["role"] == "master" for u in ups):
        if run_id and S.local_master_path(run_id) is not None:
            out.append("The product master will come from the earlier plan in this chat.")
        elif shared["master"]:
            out.append("The product master will come from the shared company data.")
        else:
            out.append("There is no product master yet. Without it I can't check stock, capacity or reorder dates.")
    return " ".join(out)


def _upload_status(session: dict) -> str:
    ups = _uploads(session)
    if not ups:
        return "No files are waiting in this chat."
    return f"**Files ready ({len(ups)}):**\n" + "\n".join(_upload_line(u) for u in sorted(ups, key=lambda u: u["role"] == "master"))


def _upload_meta() -> dict:
    return {"url": links.UPLOAD, "accept": sorted(convert.SUPPORTED), "max_mb": MAX_FILE_MB, "max_files": MAX_UPLOADS}


_HOW_TO_UPLOAD = (f"Attach the files here, or use the [upload page]({links.UPLOAD}) (opens in a new tab).")
_TEMPLATES = (f"**Templates:** [regional forecast]({links.template(templates.REGION)}) · "
              f"[product master]({links.template(templates.MASTER)})")
_WHAT = ("1. **One file per region** with monthly rows: product code (SKU), product name, month and the team forecast. "
         "Past actual usage and the statistical forecast make the plan better.\n"
         "2. **The product master** (recommended): stock on hand, monthly capacity, safety stock, lead time, cost and price per product.\n\n"
         "Excel, CSV, TSV, JSON, ODS, Parquet and PDF tables all work, and column names may vary.")


def intro(session: dict) -> tuple[str, dict]:
    text = (f"Hi! I'm the **{AGENT}**. I turn your regions' monthly demand forecasts into one checked supply plan.\n\n"
            "**What I can do**\n"
            "- Combine every region's forecast into one plan, and check it against a statistical forecast\n"
            "- Show where stock will run out, and what to reorder, how much and by when\n"
            "- Work out cost, revenue, margin and the cheapest freight that arrives in time\n"
            "- Answer questions and what-ifs, and give you a dashboard and downloadable files\n\n")
    st = session["state"]
    if st.get("run_id"):
        return (text + "This chat already has a plan. Ask me anything about it, or add new files and say **build plan**.",
                {"kind": "intro", "suggestions": QUESTIONS + [OPEN_DASHBOARD, GET_FILES], "upload": _upload_meta()})
    if _uploads(session):
        return (text + _upload_status(session) + "\n\nSay **build plan** when you're ready.",
                {"kind": "intro", "suggestions": [BUILD], "upload": _upload_meta()})
    text += f"**What to upload**\n{_WHAT}\n\n{_HOW_TO_UPLOAD}\n\n{_TEMPLATES}\n\nThen say **build plan**."
    sug = [WHAT_TO_UPLOAD]
    if _shared_data()["regions"]:
        text += " No files? Say **build plan from stored data** to use the shared company data."
        sug.append(STORED)
    return text, {"kind": "intro", "suggestions": sug, "upload": _upload_meta()}


def upload_help(session: dict) -> tuple[str, dict]:
    text = f"**What to upload**\n{_WHAT}\n\n{_HOW_TO_UPLOAD}\n\n{_TEMPLATES}\n\n{templates.columns_text()}"
    if _uploads(session):
        text += "\n\n" + _upload_status(session)
    return text, {"kind": "upload_help", "upload": _upload_meta(), "suggestions": [BUILD] if _uploads(session) else [],
                  "attachments": [_template_att(templates.REGION, "Regional forecast template"),
                                  _template_att(templates.MASTER, "Product master template")]}


def _template_att(name: str, title: str) -> dict:
    return {"name": name, "title": title, "description": "Excel template with example rows and a guide to each column",
            "format": "xlsx", "mime_type": _mime("xlsx"), "url": links.template(name), "expires_at": None}


def _mime(fmt: str) -> str:
    from shared import exporters
    return exporters.FORMATS[fmt][0]


def _available(run_id: str | None) -> list[str]:
    if not run_id or not S.has_json(run_id, "intake.json"):
        return []
    has_book = S.updated(run_id, S.OUTPUT_NAME) is not None
    return [n for n, (fmt, _, _) in FILES.items() if has_book or fmt not in ("xlsx", "ods")]


def _attachments(run_id: str, names: list[str]) -> list[dict]:
    return [{"name": n, "title": FILES[n][1], "description": FILES[n][2], "format": FILES[n][0], "mime_type": _mime(FILES[n][0]),
             "url": links.file(run_id, n), "expires_at": links.EXPIRES} for n in names]


def _plan_meta(kind: str, run_id: str, names: list[str], **extra) -> dict:
    return {"kind": kind, "run_id": run_id, "dashboard_url": links.dashboard(run_id), "artifacts": names,
            "attachments": _attachments(run_id, names),
            "actions": [{"type": "open_url", "label": "Open dashboard", "url": links.dashboard(run_id)}], **extra}


def _file_lines(run_id: str, names: list[str]) -> str:
    return "\n".join(f"- [{n}]({links.file(run_id, n)}): {FILES[n][2]}" for n in names)


def _files_reply(run_id: str, fmt: str = "") -> tuple[str, dict]:
    names = _available(run_id)
    hit = [n for n in names if FILES[n][0] == fmt]
    if hit:
        n = hit[0]
        others = [f"[{x}]({links.file(run_id, x)})" for x in names if x != n]
        text = f"Here is **[{n}]({links.file(run_id, n)})**.\n\n**What it is:** {FILES[n][2]}.\n\nOther formats: {' · '.join(others)}"
        return text, _plan_meta("files", run_id, [n], suggestions=[OPEN_DASHBOARD],
                                short_text=f"Here it is.\n\nOther formats: {' · '.join(others)}")
    return ("**Your plan's files** (click to download):\n" + _file_lines(run_id, names)
            + f"\n\nPrefer charts? [Open the dashboard]({links.dashboard(run_id)})."), \
        _plan_meta("files", run_id, names, suggestions=[OPEN_DASHBOARD], short_text="**Your plan's files**")


def _sources_text(sources: dict) -> str:
    groups: dict[str, list[str]] = {}
    for r, frm in (sources.get("regions") or {}).items():
        groups.setdefault(frm, []).append(_region(r))
    out = "; ".join(f"{_join(groups[f])} from {_FROM[f]}" for f in _FROM if f in groups)
    pm = sources.get("master")
    out += f". Product master from {_FROM[pm]}." if pm else ". No product master, so stock and reorder checks are limited."
    old = [_region(r) for r in sources.get("outdated") or []]
    return out + (f" Left out: {_join(old)}, because the earlier data has no months from {_month(C.planning_month())} on." if old else "")


# --------------------------------------------------------------------------- #
# Uploads
# --------------------------------------------------------------------------- #
def _unique(entry: dict, ups: list[dict]) -> list[dict]:
    """Earlier uploads that `entry` replaces: the same file name, the earlier product master, or a
    file for the same region(s) and products (a corrected version under a new name)."""
    out = []
    for u in ups:
        same_data = (entry["role"] == u["role"] == "region" and u.get("regions") and set(u["regions"]) <= set(entry.get("regions") or [])
                     and set(u.get("skus") or []) & set(entry.get("skus") or []))
        if u["original"] == entry["original"] or entry["role"] == u["role"] == "master" or same_data:
            out.append(u)
    return out


def add_files(session: dict, items: list[tuple[str, bytes]]) -> tuple[dict, list[dict], list[str], list[str]]:
    """Convert each file to Excel, check what it holds and keep it with the chat. Returns (the
    saved session, files added, problems, names of replaced files)."""
    from shared import precheck
    app, user, sid = session["appName"], session["userId"], session["id"]
    entries, problems = [], []
    room = MAX_UPLOADS - len(_uploads(session))
    for original, data in items:
        original = store.safe_name(original)
        if len(entries) >= room:
            problems.append(f"{original}: a chat holds at most {MAX_UPLOADS} files")
            continue
        if len(data) > MAX_FILE_MB * 1024 * 1024:
            problems.append(f"{original}: larger than {MAX_FILE_MB} MB")
            continue
        if not data:
            problems.append(f"{original}: the file is empty")
            continue
        try:
            _, xlsx, note = convert.to_xlsx(original, data)
            info = precheck.check_file(original, xlsx)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        except Exception as exc:  # noqa: BLE001 - one odd file must not lose the others
            log.warning("upload check failed for %s: %s", original, exc)
            problems.append(f"{original}: the file could not be read")
            continue
        uid = uuid.uuid4().hex[:8]
        stored = store.save_file(app, user, sid, f"{uid}_{Path(original).stem[:80]}.xlsx", xlsx)
        entries.append({"id": uid, "name": stored, "original": original, "note": note or "", "size": len(data), **info})
    gone: dict[str, dict] = {}

    def merge(s: dict) -> None:
        ups = _uploads(s)
        for e in entries:
            if any(u.get("id") == e["id"] for u in ups):
                continue
            for old in _unique(e, ups):
                gone[old["name"]] = old
                ups.remove(old)
            ups.append(e)
        if any(u["role"] == "region" for u in ups):
            s["state"]["pending"] = "build"

    saved = store.update(app, user, sid, merge)
    if saved is None:
        raise HTTPException(status_code=404, detail=f"Session {sid} not found for user {user}")
    for name in gone:
        store.delete_file(app, user, sid, name)
    kept = {u.get("id") for u in _uploads(saved)}
    return saved, [e for e in entries if e["id"] in kept], problems, \
        sorted({o["original"] for o in gone.values()} - {e["original"] for e in entries})


def _upload_reply(session: dict, added: list[dict], problems: list[str], replaced: list[str]) -> tuple[str, dict]:
    parts = []
    if added:
        parts.append(f"Got **{len(added)} file{'s' if len(added) != 1 else ''}**.")
    if problems:
        parts.append("**I couldn't use:**\n" + "\n".join(f"- {p}" for p in problems)
                     + f"\n\nThe [regional template]({links.template(templates.REGION)}) and the "
                       f"[product master template]({links.template(templates.MASTER)}) show what I need.")
    if replaced:
        parts.append("Replaced: " + ", ".join(replaced) + " (same region and products).")
    parts.append(_upload_status(session))
    ready = any(u["role"] == "region" for u in _uploads(session))
    if ready:
        parts += [p for p in [_gaps_text(session)] if p]
        parts.append("Add more files, or say **build plan** to start.")
    else:
        parts.append(f"Now add the regional forecast files. {_HOW_TO_UPLOAD}")
    return "\n\n".join(parts), {
        "kind": "upload", "uploaded": [u["original"] for u in added], "problems": problems, "replaced": replaced,
        "files_ready": len(_uploads(session)), "ready_to_build": ready, "upload": _upload_meta(),
        "suggestions": [BUILD] if ready else [WHAT_TO_UPLOAD]}


def _decode(att: Attachment) -> tuple[str, bytes]:
    raw = att.content_base64.split(",", 1)[1] if att.content_base64.startswith("data:") else att.content_base64
    try:
        return att.filename, base64.b64decode(raw, validate=False)
    except (binascii.Error, ValueError):
        return att.filename, b""


async def _read(files: list[UploadFile]) -> list[tuple[str, bytes]]:
    """The uploaded files' bytes; one over the size limit is not read past the limit."""
    return [(f.filename or "file", await f.read(MAX_FILE_MB * 1024 * 1024 + 1)) for f in files[:MAX_UPLOADS + 1]]


async def _ingest(session: dict, items: list[tuple[str, bytes]], inv: str, record_user: bool = True) -> tuple[dict, list[dict], dict]:
    """Add files to the chat and save the exchange. Returns (session, files added, the reply)."""
    # made first, so its time is before the reply's
    mine = [store.event("user", "📎 " + ", ".join(store.safe_name(n) for n, _ in items), inv)] if record_user else []
    saved, added, problems, replaced = await asyncio.to_thread(add_files, session, items)
    text, meta = await asyncio.to_thread(_upload_reply, saved, added, problems, replaced)
    ev = store.event(AGENT, text, inv, meta)
    saved = await asyncio.to_thread(store.update, APP, session["userId"], session["id"], lambda s: store.add_events(s, *mine, ev)) or saved
    return saved, added, ev


# --------------------------------------------------------------------------- #
# Questions
# --------------------------------------------------------------------------- #
def _history(session: dict) -> str:
    """The chat so far, for the model. What was said about an earlier plan is marked, so its numbers
    are not taken for the current plan's."""
    turns, size, now = [], 0, session["state"].get("run_id")
    for e in reversed([e for e in session.get("events", []) if (e.get("metadata") or {}).get("kind") != "progress"][-HISTORY_MESSAGES:]):
        text = " ".join(p.get("text", "") for p in (e.get("content") or {}).get("parts", []))
        about = (e.get("metadata") or {}).get("run_id")
        who = "User" if e.get("author") == "user" else "Assistant (about an EARLIER plan, its numbers are out of date)" \
            if about and now and about != now else "Assistant"
        turn = f"{who}: {links.plain(text)[:1500]}"
        size += len(turn)
        if turns and size > HISTORY_CHARS:
            break
        turns.append(turn)
    return "\n".join(reversed(turns))


class Live(dict):
    """Something to show while a reply is being made: {"type": "text_delta" | "activity", ...}. Never saved;
    the finished reply follows and has the same id."""


def _activity(name: str, args: dict) -> str:
    """What a lookup of the analyst is, in the user's words."""
    month = str(args.get("month") or "")
    what = [str(args.get("product") or ""), _region(args.get("region") or ""), _month(month) if len(month) == 7 else month]
    about = ", ".join(w for w in what if w)
    if name == "what_if":
        about = ", ".join(x for x in (
            f"demand {args['demand_change_pct']:+g}%" if args.get("demand_change_pct") else "",
            f"service level {args['service_level_pct']:g}%" if args.get("service_level_pct") else "",
            f"lead time {args['lead_time_change_days']:+g} days" if args.get("lead_time_change_days") else "",
            f"review every {args['review_days']:g} days" if args.get("review_days") else "") if x)
    label = {"query_planning_data": "Reading the plan's figures", "query_demand_supply": "Checking demand and supply",
             "compare_freight_modes": "Comparing land, sea and air freight", "compare_plans": "Comparing with the last plan",
             "what_if": "Calculating the scenario", "data_quality": "Checking what was found in your files"}.get(name, "Looking up the plan")
    return f"{label}: {about}" if about else label


async def _ask_analyst(run_id: str, question: str, history: str, emit=None, plans: list[str] | None = None) -> str:
    """The analyst's answer, from `run_id` only (`plans`: the chat's plans it may compare with). With `emit`, its lookups and its text are also passed on while it works."""
    from google.adk.agents.run_config import RunConfig, StreamingMode
    from google.genai import types
    U = _ui()
    sid = "askai-" + uuid.uuid4().hex[:10]
    await U._session_service.create_session(app_name="sop_adk_chat", user_id="askai", session_id=sid,
                                            state={"run_id": run_id, "plans": plans or [run_id]})     # fixed by code: agents/analyst/agent.py
    prompt = (f"run_id={run_id}\n"
              f"You are the {AGENT}. Answer only questions about this supply plan (demand, supply, stock, "
              "reorders, freight, costs, margins, usage history, the uploaded data's quality, how the plan is made, what changed, "
              "what-ifs). If the question is about anything else, say in one sentence that you can only help with this plan, and "
              "suggest a question you can answer. Never write links or file names: say 'ask me for the dashboard' or 'ask me for the files'.\n")
    if history:
        prompt += "CONVERSATION SO FAR (for context; answer only the new question):\n" + history + "\n"
    prompt += f"QUESTION: {question}"
    answer, labels = "", {}
    try:
        async for event in U._analyst_runner.run_async(
                user_id="askai", session_id=sid,
                new_message=types.Content(role="user", parts=[types.Part(text=prompt)]),
                run_config=RunConfig(streaming_mode=StreamingMode.SSE if emit else StreamingMode.NONE)):
            calls = event.get_function_calls() or []
            if emit:
                for c in calls:
                    if c.id not in labels:
                        labels[c.id] = _activity(c.name, c.args or {})
                        emit(Live(type="activity", id=c.id, label=labels[c.id], state="running"))
                for r in event.get_function_responses() or []:
                    if r.id in labels:
                        emit(Live(type="activity", id=r.id, label=labels[r.id], state="done"))
                if event.partial:
                    for p in (event.content.parts if event.content else None) or []:
                        if p.text and not p.thought:
                            emit(Live(type="text_delta", delta=p.text))
                    continue                                  # the whole text follows in one event
            if not calls:
                t = U._event_text(event)
                if t:
                    answer = t
    finally:
        await U._session_service.delete_session(app_name="sop_adk_chat", user_id="askai", session_id=sid)
    if emit and not answer:                                   # streaming gave nothing: ask for the whole answer at once
        log.warning("streamed answer was empty; asking again without streaming", extra={"run_id": run_id})
        return await _ask_analyst(run_id, question, history, plans=plans)
    return answer or "I couldn't produce an answer. Please try rephrasing the question."


_HOW_IT_WORKS = (
    "How the plan is made: 1) Data Steward reads and checks every file and brings columns to one format. 2) Forecaster combines the "
    "regions' forecasts and compares them with the statistical forecast (Google TimesFM) and past accuracy. 3) Stock Planner projects "
    "stock month by month against capacity and lead time and works out what to reorder. 4) Cost prices the plan: drug cost, freight, "
    "revenue, margin. 5) A summary, a workbook and a dashboard are produced. All numbers are calculated by code, not by AI; AI writes "
    "the summary and answers questions. Building takes about one to two minutes.")


def _guide(session: dict, question: str, on_text=None) -> str:
    """Answer a question before any plan exists, from fixed facts about the agent."""
    facts = (f"You are the {AGENT}. {DESCRIPTION}\n{_HOW_IT_WORKS}\nWHAT TO UPLOAD\n{links.plain(_WHAT)}\n{templates.columns_text()}\n"
             "FILES THE PLAN PRODUCES\n" + "\n".join(f"- {n}: {d}" for n, (_, _, d) in FILES.items())
             + "\nSTATUS\n" + _upload_status(session))
    return intents.gemini(
        facts + "\n\nNo plan exists in this chat yet. Answer the question in at most 120 words of plain business English, using only the "
        "facts above. If it needs the plan's numbers, say you can answer it once the plan is built. If it is off-topic, say in one sentence "
        "what you can help with. Do not greet, do not write links, do not invent anything.\n"
        f"CONVERSATION\n{_history(session)}\nQUESTION: {question}", **({"on_text": on_text} if on_text else {}))


# --------------------------------------------------------------------------- #
# Building a plan
# --------------------------------------------------------------------------- #
Reply = tuple[str, dict]


def _running(state: dict) -> dict | None:
    b = state.get("build") or {}
    return b if b.get("status") == "running" and time.time() - (b.get("updated_at") or 0) < BUILD_STALE_S else None


def _busy_reply(b: dict) -> Reply:
    now = next((s["label"] for s in reversed(b.get("steps") or []) if s["state"] == "running"), "starting")
    return (f"The plan is still being built (now: **{now}**). It finishes by itself, even if you leave this chat. "
            "Files you add now are kept for the next plan."), {"kind": "building", "build": b}


async def _build(session: dict, stored_only: bool) -> AsyncGenerator[Reply, None]:
    """Build a plan: this chat's new files, then its earlier plan, then the shared data.
    Yields one reply per step, then the plan summary."""
    from shared import bq_data
    U = _ui()
    user, sid = session["userId"], session["id"]
    change = lambda fn: asyncio.to_thread(store.update, APP, user, sid, fn)      # noqa: E731
    st = session["state"]
    asked_stored, stored_only = stored_only, stored_only and bq_data.sharing_on()
    prior = None if stored_only else st.get("run_id")
    used = list(_uploads(session))
    regions = [u for u in used if u["role"] == "region"]
    if not regions and not prior and not stored_only:
        yield (("I plan only from your own files; shared company data is not switched on. " if asked_stored and not bq_data.sharing_on() else "")
               + f"I need the regional forecast files first.\n\n{_WHAT}\n\n{_HOW_TO_UPLOAD}\n\n{_TEMPLATES}\n\nThen say **build plan**."
               + (" Or say **build plan from stored data** to use the shared company data." if _shared_data()["regions"] else "")), \
            {"kind": "needs_files", "upload": _upload_meta(),
             "suggestions": [WHAT_TO_UPLOAD] + ([STORED] if _shared_data()["regions"] else [])}
        return

    run_id = uuid.uuid4().hex[:12]
    build = {"status": "running", "run_id": run_id, "step": "start", "steps": [], "started_at": time.time(), "updated_at": time.time()}
    other: dict = {}

    def claim(s: dict) -> None:
        other.clear()
        b = _running(s["state"])
        if b and b["run_id"] != run_id:
            other.update(b)
        else:
            s["state"]["build"] = build

    if await change(claim) is None:
        return
    if other:
        yield _busy_reply(other)
        return

    dirty, over = asyncio.Event(), []                          # over: not empty once the build has ended

    async def keep_saved() -> None:
        """Save progress for clients that poll get_session: at most every 1.5 s, at least every BUILD_BEAT_S."""
        while True:
            try:
                await asyncio.wait_for(dirty.wait(), BUILD_BEAT_S)
            except asyncio.TimeoutError:
                pass
            if over:                                          # Python 3.11's wait_for can swallow a cancel, so check
                return
            dirty.clear()
            build["updated_at"] = time.time()
            snap = json.loads(json.dumps(build))
            try:
                await change(lambda s: None if over else s["state"].update(build=snap))      # never over the final state
            except Exception as exc:  # noqa: BLE001 - progress is best-effort
                log.warning("build progress not saved: %s", exc)
            await asyncio.sleep(1.5)

    saver = asyncio.create_task(keep_saved())
    ok, done, failed, sources = False, {}, "", {}
    try:
        files = []
        for i, u in enumerate(regions, 1):
            data = await asyncio.to_thread(store.read_file, APP, user, sid, u["name"])
            if data:
                stem = re.sub(r"^region_", "", Path(u["original"]).stem, flags=re.I)
                files.append((f"region_{i:02d}_{stem}.xlsx", data))       # in upload order: a later file wins
        master = next((u for u in used if u["role"] == "master"), None)
        pm = await asyncio.to_thread(store.read_file, APP, user, sid, master["name"]) if master else None
        have = {r for u in regions for r in u.get("regions") or []}
        files, pm, sources = await asyncio.to_thread(bq_data.fill_gaps, files, have, pm, prior)
        if not files:
            build.update(status="error")
            old = [_region(r) for r in sources.get("outdated") or []]
            why = (f"The earlier data for {_join(old)} has no months from {_month(C.planning_month())} on, so there is nothing to plan. "
                   "Upload newer regional files." if old else "There is no data to plan from yet. Upload the regional files first.")
            yield f"{why}\n\n{_HOW_TO_UPLOAD}", \
                {"kind": "needs_files", "upload": _upload_meta(), "suggestions": [WHAT_TO_UPLOAD]}
            return
        yield (f"Building the plan. {_sources_text(sources)}\n\nFive steps, about one to two minutes. You can leave this chat; "
               "the plan will be here when you come back."), \
            {"kind": "step", "step": "start", "label": "Start", "state": "running", "index": 0, "total": len(_STEPS),
             "run_id": run_id, "sources": sources}
        await asyncio.to_thread(S.write_json, run_id, "owner.json", {"user_id": user, "session_id": sid, "created_at": time.time()})
        extra = {"source": "AskAI", "bq_regions": [r for r, f in sources["regions"].items() if f == "shared_data"],
                 "pm_from_bq": sources["master"] == "shared_data", "base_run": prior or ""}
        async for ln in U.full_run_lines(run_id, files, pm, extra):
            m = json.loads(ln)
            kind = m.get("type")
            if kind == "step":
                key, state = m.get("key"), m.get("state")
                label, text = _LABEL.get(key, key), m.get("text") or state
                meta = {"kind": "step", "step": key, "label": label, "state": state, "total": len(_STEPS),
                        "index": _STEPS.index(key) + 1 if key in _STEPS else 0, "run_id": run_id}
                if m.get("via"):
                    meta["via"] = m["via"]
                row = {"step": key, "label": label, "state": state, "text": text, "index": meta["index"]}
                old = next((i for i, x in enumerate(build["steps"]) if x["step"] == key), None)
                if old is None:
                    build["steps"].append(row)
                else:
                    build["steps"][old] = row
                build["step"] = key
                dirty.set()
                yield f"{ {'running': '⏳', 'done': '✓', 'error': '⚠'}.get(state, '•')} **{label}**: {text}", meta
            elif kind == "error":
                failed = m.get("text") or "unknown error"
            elif kind == "done":
                ok, done = True, m
    except Exception as exc:  # noqa: BLE001 - reported to the user below
        log.exception("AskAI build %s failed", run_id)
        failed = f"{type(exc).__name__}: {exc}"
    finally:
        over.append(True)
        saver.cancel()
        await asyncio.wait({saver}, timeout=10)               # bounded: progress must never hold up the summary
        if not ok:
            for s_ in build["steps"]:
                if s_["state"] == "running":
                    s_["state"] = "error"
            build.update(status="error", updated_at=time.time())
            await change(lambda s: s["state"].update(build=build))

    steps_text = "\n".join(f"{'✓' if s['state'] == 'done' else '⚠'} **{s['label']}**: {s['text']}" for s in build["steps"])
    progress = {"kind": "progress", "run_id": run_id, "steps": build["steps"], "sources": sources}
    if not ok:
        where = next((s["label"] for s in build["steps"] if s["state"] == "error"), "")
        log.error("AskAI build stopped: %s", failed, extra={"run_id": run_id})
        yield steps_text, progress
        yield ("The build stopped" + (f" at **{where}**" if where else "") + ". Your files are kept. Say **build plan** to try again; "
               "if it happens again, tell your administrator the run number " + run_id + "."), \
            {"kind": "error", "run_id": run_id, "detail": failed[:300], "suggestions": [{"label": "Try again", "message": "build plan"}]}
        return

    brief = await asyncio.to_thread(plan_brief, run_id)
    names = await asyncio.to_thread(_available, run_id)
    changes = done.get("changes") if isinstance(done.get("changes"), dict) else {}
    head = changes.get("headline") if prior and changes.get("base") else ""
    used_ids = {u.get("id") or u["name"] for u in used}
    build.update(status="done", step="done", updated_at=time.time(), finished_at=time.time())

    def finish(s: dict) -> None:
        t = s["state"]
        t["run_id"], t["build"], t["pending"] = run_id, build, None
        t["plans"] = [p for p in t.get("plans") or [] if p != run_id] + [run_id]
        t.setdefault("plan_log", {})[run_id] = {"built_at": time.time(), "headline": head, "sources": sources}
        t["uploads"] = [u for u in t.get("uploads") or [] if (u.get("id") or u["name"]) not in used_ids]   # files added meanwhile stay

    await change(finish)
    for u in used:
        await asyncio.to_thread(store.delete_file, APP, user, sid, u["name"])
    yield steps_text, progress
    lead = ("**The plan is ready.**\n\n" + brief
            + f"\n\n**Where the data came from:** {_sources_text(sources)}"
            + (f"\n\n**What changed since this chat's last plan:** {head}" if head else ""))
    bye = "\n\nAsk me anything about the plan, or add new files and say **build plan** to update it."
    text = (lead + f"\n\n**[Open the dashboard]({links.dashboard(run_id)})** for the charts and what-if sliders (opens in a new tab)."
            + "\n\n**Your files** (click to download):\n" + _file_lines(run_id, names) + bye)
    yield text, _plan_meta("summary", run_id, names, short_text=lead + bye, sources=sources, ai_calls=done.get("ai_calls") or {},
                           suggestions=QUESTIONS + ([{"label": "What changed?", "message": "What changed since the last plan?"}] if head else []))


# --------------------------------------------------------------------------- #
# One message
# --------------------------------------------------------------------------- #
async def _respond(session: dict, it: intents.Intent, emit=None) -> AsyncGenerator[Reply, None]:
    """(text, metadata) replies to one message."""
    st, user, sid = session["state"], session["userId"], session["id"]
    run_id = st.get("run_id")
    name = it.name
    if name == "unsure":
        name = await asyncio.to_thread(intents.classify, it.text, bool(run_id))
        if name == "build":                                   # a guess never starts a build
            await asyncio.to_thread(store.update, APP, user, sid, lambda s: s["state"].update(pending="build"))
            yield "Do you want me to build the plan now? Say **yes** to start.", \
                {"kind": "confirm", "suggestions": [{"label": "Yes, build it", "message": "build plan"}]}
            return
        if name == "files":
            it.fmt = intents.fmt_of(it.text)

    if name == "build":
        async for r in _build(session, it.stored):
            yield r
    elif name == "confirm_no":
        yield "No problem. Add more files if you like, and say **build plan** when you're ready.", \
            {"kind": "answer", "suggestions": [BUILD]}
    elif name in ("clear", "remove_file"):
        gone = [u for u in _uploads(session) if name == "clear" or u["original"] == it.file]
        ids = {u["name"] for u in gone}
        saved = await asyncio.to_thread(store.update, APP, user, sid, lambda s: s["state"].update(
            uploads=[u for u in s["state"].get("uploads") or [] if u["name"] not in ids]))
        for n in ids:
            await asyncio.to_thread(store.delete_file, APP, user, sid, n)
        text = ("Removed " + ", ".join(u["original"] for u in gone) + ".") if gone else "There were no uploaded files to remove."
        yield text + "\n\n" + _upload_status(saved or session) + " " + _HOW_TO_UPLOAD, \
            {"kind": "upload", "uploaded": [], "problems": [], "upload": _upload_meta(), "files_ready": len(_uploads(saved or session))}
    elif name == "intro":
        yield await asyncio.to_thread(intro, session)
    elif name == "upload_help":
        yield await asyncio.to_thread(upload_help, session)
    elif name == "use_latest":
        latest = await asyncio.to_thread(_latest_own_plan, user)
        if not latest:
            yield "You don't have a plan yet. Add the regional files and say **build plan**. " + _HOW_TO_UPLOAD, \
                {"kind": "needs_files", "upload": _upload_meta()}
            return
        rid, info = latest

        def take(s: dict) -> None:
            s["state"].setdefault("plan_log", {}).setdefault(rid, info)
            s["state"]["run_id"] = rid
            s["state"]["plans"] = [p for p in s["state"].get("plans") or [] if p != rid] + [rid]

        await asyncio.to_thread(store.update, APP, user, sid, take)
        names = await asyncio.to_thread(_available, rid)
        yield ("Using your latest plan.\n\n" + await asyncio.to_thread(plan_brief, rid)
               + f"\n\n**[Open the dashboard]({links.dashboard(rid)})**\n\n**Files:**\n" + _file_lines(rid, names)), \
            _plan_meta("summary", rid, names, suggestions=QUESTIONS)
    elif name == "plans" and _plans(session):
        rows = []
        for i, rid in enumerate(_plans(session), 1):
            info = (st.get("plan_log") or {}).get(rid) or {}
            when = time.strftime("%d %b %Y %H:%M UTC", time.gmtime(info["built_at"])) if info.get("built_at") else "stored plan"
            rows.append(f"{i}. {when}{' (current)' if rid == run_id else ''}: [dashboard]({links.dashboard(rid)}) · "
                        f"[summary PDF]({links.file(rid, 'plan_summary.pdf')})" + (f". {info['headline']}" if info.get("headline") else ""))
        yield "**Plans in this chat**\n" + "\n".join(rows), {"kind": "plans", "plans": _plans(session), "run_id": run_id}
    elif not run_id:                                          # everything below needs a plan
        busy = _running(st)
        if busy:
            yield _busy_reply(busy)
            return
        text = "I can show that once there is a plan in this chat."
        if name == "question":
            try:
                loop = asyncio.get_running_loop()             # _guide runs in a thread
                live = (lambda t: loop.call_soon_threadsafe(emit, Live(type="text_delta", delta=t))) if emit else None
                text = await asyncio.to_thread(_guide, session, it.text, live)
            except Exception as exc:  # noqa: BLE001 - no model: the fixed text still helps
                log.warning("guide answer unavailable: %s", exc)
                text = "I can answer questions about your plan once it is built."
        yield (text + "\n\n" + (_upload_status(session) + "\n\nSay **build plan** to start." if _uploads(session)
                                else f"To start, add your regional files and say **build plan**. {_HOW_TO_UPLOAD}")), \
            {"kind": "needs_files", "upload": _upload_meta(), "suggestions": [BUILD] if _uploads(session) else [WHAT_TO_UPLOAD]}
    elif name == "dashboard":
        yield (f"**[Open the dashboard]({links.dashboard(run_id)})** (opens in a new tab). It has every chart for this plan, "
               "region and product filters, and what-if sliders."), \
            {"kind": "dashboard", "run_id": run_id, "dashboard_url": links.dashboard(run_id),
             "actions": [{"type": "open_url", "label": "Open dashboard", "url": links.dashboard(run_id)}], "suggestions": [GET_FILES]}
    elif name == "files":
        yield await asyncio.to_thread(_files_reply, run_id, it.fmt)
    elif name == "summary":
        yield (await asyncio.to_thread(_narrative, run_id) + f"\n\nAs a document: [plan_summary.pdf]({links.file(run_id, 'plan_summary.pdf')})"), \
            _plan_meta("answer", run_id, ["plan_summary.pdf"], suggestions=[OPEN_DASHBOARD, GET_FILES])
    else:
        yield await _ask_analyst(run_id, it.text, _history(session), emit, plans=_plans(session)), \
            {"kind": "answer", "run_id": run_id, "suggestions": [OPEN_DASHBOARD, GET_FILES]}


_END = object()
_BITS = re.compile(r"\s*(?:\[[^\]\n]*\]\([^)\s]*\)|\S+)|\s+")       # a word with the space before it; a link is never cut
TYPE_CHUNKS, TYPE_PAUSE_S = 90, 0.02                              # a ready-made reply takes at most about two seconds
_TASKS: set[asyncio.Task] = set()         # keeps running turns from being garbage-collected


def _reply(ev: dict, rendered: tuple[str, dict]) -> dict:
    text, meta = rendered
    return {"id": ev.get("id"), "text": text, "author": AGENT, "finish_reason": "STOP", "usage": {}, "timestamp": ev["timestamp"],
            "metadata": meta}


async def _turn(body: SessionQuery, session: dict, it: intents.Intent, base: str, out: asyncio.Queue) -> None:
    """Answer one message and save it, putting each reply (or the exception) on `out`. Runs as its
    own task: it finishes whether or not anyone is still reading."""
    user, sid = body.user_id, body.session_id
    inv = "e-" + uuid.uuid4().hex[:12]
    said, names = body.message.strip(), [store.safe_name(a.filename) for a in body.files]
    live: dict = {"id": None, "activity": {}}                 # the reply being written now

    def emit(x: Live) -> None:
        live["id"] = live["id"] or uuid.uuid4().hex[:8]
        if x["type"] == "activity":
            live["activity"][x["id"]] = {"label": x["label"], "state": x["state"]}
        out.put_nowait(Live(x, reply_id=live["id"]))

    async def send(text: str, meta: dict, ev: dict | None = None) -> None:
        kind = meta.get("kind")
        if live["activity"]:                                  # kept, so the chat shows it again when reopened
            meta = {**meta, "activity": [{"label": a["label"]} for a in live["activity"].values()]}
        ev = ev or store.event(AGENT, text, inv, meta)
        if live["id"]:
            ev["id"] = live["id"]
            live.update(id=None, activity={})
        s = session
        if kind != "step":                                    # steps are saved once, together, as "progress"
            s = await asyncio.to_thread(store.update, APP, user, sid, lambda x: store.add_events(x, ev)) or session
        if kind != "progress":                                # and "progress" is only for reading the chat again
            out.put_nowait(_reply(ev, links.render([text, meta], base, user, sid, _plans(s))))

    try:
        mine = store.event("user", said + (("\n" if said else "") + "📎 " + ", ".join(names) if names else ""), inv)

        def begin(s: dict) -> None:
            _own_plans(s)
            store.add_events(s, mine)
            s["state"]["pending"] = None                      # "yes" only answers the reply just before it

        session = await asyncio.to_thread(store.update, APP, user, sid, begin) or session
        if body.files:
            items = await asyncio.to_thread(lambda: [_decode(a) for a in body.files])
            session, _, ev = await _ingest(session, items, inv, record_user=False)
            await send(ev["content"]["parts"][0]["text"], ev["metadata"], ev)
        if said:
            history = {**session, "events": [e for e in session["events"] if e["invocationId"] != inv]}
            async for text, meta in _respond(history, it, emit if body.stream_text else None):
                await send(text, meta)
    except Exception as exc:  # noqa: BLE001 - handed to whoever is reading
        log.exception("AskAI message failed for session %s", sid)
        try:
            ev = store.event(AGENT, _error(exc)[1], inv, {"kind": "error"})
            await asyncio.to_thread(store.update, APP, user, sid, lambda s: store.add_events(s, ev))
        except Exception:  # noqa: BLE001
            pass
        out.put_nowait(exc)
    finally:
        out.put_nowait(_END)
        try:
            from shared import bq_store
            bq_store.append_later("chat_messages", session["state"].get("run_id") or "", {
                "ts": _ui()._now(), "role": "user", "content": said or "(files)", "conversation_id": "askai-" + sid[:20]})
        except Exception:  # noqa: BLE001 - history is best-effort
            pass


async def _start(body: SessionQuery, request: Request) -> asyncio.Queue:
    """Check the request (errors here are real HTTP errors) and start answering it."""
    if not body.message.strip() and not body.files:
        raise HTTPException(status_code=422, detail="Send a message, files, or both.")
    session = await asyncio.to_thread(_need, body.user_id, body.session_id)
    guards.ASK.enforce("user:" + body.user_id)
    it = intents.decide(body.message, session["state"], has_files=bool(body.files))
    if it.name == "build":
        guards.RUN.enforce("user:" + body.user_id)
    out: asyncio.Queue = asyncio.Queue()
    task = asyncio.create_task(_turn(body, session, it, base_url(request), out))
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return out


def _error(exc: Exception) -> tuple[int, str]:
    if isinstance(exc, HTTPException):
        return exc.status_code, str(exc.detail)
    text = f"{type(exc).__name__} {exc}".lower()
    if any(t in text for t in ("429", "resource_exhausted", "quota", "rate limit")):
        return 429, "Error 429: the assistant is getting a lot of requests right now. Please try again in a few seconds."
    if "credentials" in text or "reauthentication" in text:
        return 503, "Error 503: the AI service is not connected, so I can't answer questions right now. The dashboard and files still work."
    if any(t in text for t in ("503", "unavailable", "overloaded")):
        return 503, "Error 503: the AI service is temporarily unavailable. Please try again shortly."
    if any(t in text for t in ("504", "deadline", "timeout", "timed out")):
        return 504, "Error 504: the request took too long. Please try again."
    return 500, "Error 500: I could not process this request. Please try again; the server logs have the details."


# --------------------------------------------------------------------------- #
# Endpoints
# --------------------------------------------------------------------------- #
def _rendered(session: dict, base: str) -> dict:
    """A stored session as clients see it: links signed (the agent's replies only, never the user's
    own text), and a build that went silent shown as interrupted."""
    args = (base, session["userId"], session["id"], _plans(session))
    session["events"] = [e if e.get("author") == "user" else links.render(e, *args) for e in session.get("events") or []]
    b = session["state"].get("build")
    if b and b.get("status") == "running" and not _running(session["state"]):
        b["status"] = "error"
    session.setdefault("title", "")
    return session


@router.post("/create_session", response_model=SessionResponse, summary="Start a chat")
async def create_session(body: SessionCreate, request: Request):
    """Creates a chat. `data.session.id` is the session_id for every other call. `data.welcome` is the agent's
    introduction, ready to show as the first message (it is not saved in the chat)."""
    if not store.valid_id(body.user_id):
        raise HTTPException(status_code=400, detail="user_id may contain letters, digits and . _ @ - only")
    session = await asyncio.to_thread(store.create, APP, body.user_id, {"uploads": [], "run_id": None, "plans": []})
    text, meta = await asyncio.to_thread(intro, session)
    ev = store.event(AGENT, text, "welcome", meta)
    welcome = _reply(ev, links.render([text, meta], base_url(request), body.user_id, session["id"], []))
    return SessionResponse(success=True, message=f"Session created for user {body.user_id}",
                           data={"user_id": body.user_id, "session": session, "welcome": welcome})


@router.get("/list_sessions/{user_id}", response_model=SessionResponse, summary="List a user's chats")
async def list_sessions(user_id: str):
    """Newest first, each with `id`, `title` (the first message) and `lastUpdateTime`, without events."""
    sessions = await asyncio.to_thread(store.list_for, APP, user_id)
    for s in sessions:
        s.setdefault("title", "")
    return SessionResponse(success=True, message=f"Sessions retrieved for user {user_id}",
                           data={"user_id": user_id, "sessions": {"sessions": sessions}})


@router.get("/get_session/{user_id}/{session_id}", summary="Open a chat")
async def get_session(user_id: str, session_id: str, request: Request):
    """The chat with all its messages (`events`, agent replies with their `metadata`) and `state`. While a plan is
    being built, `state.build.status` is `running`: poll this every few seconds until it is `done` or `error`."""
    return _rendered(await asyncio.to_thread(_need, user_id, session_id), base_url(request))


@router.delete("/delete_session/{user_id}/{session_id}", response_model=SessionResponse, summary="Delete a chat")
async def delete_session(user_id: str, session_id: str):
    """Also deletes the files uploaded to the chat. Its plans can no longer be opened from any chat."""
    if not await asyncio.to_thread(store.delete, APP, user_id, session_id):
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found for user {user_id}")
    return SessionResponse(success=True, message=f"Session {session_id} deleted successfully for user {user_id}",
                           data={"user_id": user_id, "session_id": session_id, "deleted": True})


@router.post("/query", response_model=SessionResponse, summary="Send a message, get all replies at once")
async def query(body: SessionQuery, request: Request):
    """Waits until the agent is finished (a plan takes one to two minutes). Prefer `/query/stream`."""
    out = await _start(body, request)
    responses, failed = [], None
    while (item := await out.get()) is not _END:
        if isinstance(item, Exception):
            failed = item
        elif not isinstance(item, Live):
            responses.append(item)
    if failed is not None:
        status, message = _error(failed)
        raise HTTPException(status_code=status, detail=message)
    return SessionResponse(success=True, message="Query completed",
                           data={"user_id": body.user_id, "session_id": body.session_id, "query": body.message,
                                 "ai_responses": responses, "raw_events": [], "total_events": len(responses)})


@router.post("/query/stream", summary="Send a message, stream the replies (SSE)",
             responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}},
                              "description": "Server-Sent Events: `ai_response` per reply, then `complete` (or `error`). With "
                                             "`stream_text`: `activity` and `text_delta` events before each reply. "
                                             "Lines starting with `:` are keep-alives."}})
async def query_stream(body: SessionQuery, request: Request):
    """One event per reply. Closing the connection does not stop the work: the replies are saved in the chat."""
    out = await _start(body, request)
    ids = {"user_id": body.user_id, "session_id": body.session_id}

    async def words(reply_id: str, text: str, whole: bool):
        """`text` a few words at a time, at reading pace. Only this stream is paced: the work is not slowed."""
        bits = _BITS.findall(text)
        step = max(2, -(-len(bits) // TYPE_CHUNKS)) if whole else 2
        for i in range(0, len(bits), step):
            yield _sse({"type": "text_delta", "reply_id": reply_id, "delta": "".join(bits[i:i + step]), **ids})
            if out.qsize() < 5:                               # behind the model: catch up
                await asyncio.sleep(TYPE_PAUSE_S)

    async def gen():
        n, sent = 0, {}
        while True:
            try:
                item = await asyncio.wait_for(out.get(), KEEP_ALIVE_S)
            except asyncio.TimeoutError:
                yield ": keep-alive\n\n"
                continue
            if item is _END:
                yield _sse({"type": "complete", "content": f"Stream completed - {n} AI response(s) received", **ids, "total_events": n})
                return
            if isinstance(item, Exception):
                status, message = _error(item)
                yield _sse({"type": "error", "code": status, "content": message, **ids})
                return
            if isinstance(item, Live):
                rid = item["reply_id"]
                if item["type"] == "activity":                # text before a lookup was only a lead-in
                    sent[rid] = ""
                    yield _sse({**item, **ids})
                else:
                    sent[rid] = sent.get(rid, "") + item["delta"]
                    async for x in words(rid, item["delta"], False):
                        yield x
                continue
            if body.stream_text and item["metadata"].get("kind") != "step":
                text, done = item["metadata"].get("short_text") or item["text"], sent.pop(item["id"], "")
                if text.startswith(done):                     # all of a ready-made reply, or what follows the model's text
                    async for x in words(item["id"], text[len(done):], True):
                        yield x
            n += 1
            yield _sse({"type": "ai_response", "content": item, **ids, "event_number": n})

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"})


async def _upload(user_id: str, session_id: str, files: list[UploadFile], request: Request) -> SessionResponse:
    session = await asyncio.to_thread(_need, user_id, session_id)
    guards.UPLOAD.enforce("user:" + user_id)
    saved, added, ev = await _ingest(session, await _read(files), "e-" + uuid.uuid4().hex[:12])
    problems = ev["metadata"]["problems"]
    reply = _reply(ev, links.render([ev["content"]["parts"][0]["text"], ev["metadata"]], base_url(request), user_id, session_id, _plans(saved)))
    return SessionResponse(success=bool(added), message=f"{len(added)} file(s) uploaded" + (f", {len(problems)} rejected" if problems else ""),
                           data={"user_id": user_id, "session_id": session_id, "uploaded": added, "problems": problems,
                                 "uploads": _uploads(saved), "ai_responses": [reply]})


@router.post("/upload/{user_id}/{session_id}", response_model=SessionResponse, summary="Add files to a chat")
async def upload(user_id: str, session_id: str, request: Request, files: list[UploadFile] = File(...)):
    """Multipart, field name `files`, repeated per file. Each file is converted and checked; show
    `data.ai_responses[0]` in the chat. `success` is false when no file could be used (see `data.problems`)."""
    return await _upload(user_id, session_id, files, request)


@router.delete("/delete_upload/{user_id}/{session_id}/{filename:path}", response_model=SessionResponse, summary="Remove one uploaded file")
async def delete_upload(user_id: str, session_id: str, filename: str):
    session = await asyncio.to_thread(_need, user_id, session_id)
    name = filename.removeprefix("uploads/")
    hit = {u["name"] for u in _uploads(session) if name in (u["original"], u["name"])}
    if not hit:
        raise HTTPException(status_code=404, detail=f"Upload {filename} not found in session {session_id}")
    saved = await asyncio.to_thread(store.update, APP, user_id, session_id, lambda s: s["state"].update(
        uploads=[u for u in _uploads(s) if u["name"] not in hit])) or session
    for n in hit:
        await asyncio.to_thread(store.delete_file, APP, user_id, session_id, n)
    return SessionResponse(success=True, message=f"Removed {filename}",
                           data={"user_id": user_id, "session_id": session_id, "uploads": _uploads(saved)})


@router.get("/list_artifacts/{user_id}/{session_id}", response_model=SessionResponse, summary="List a chat's files")
async def list_artifacts(user_id: str, session_id: str, request: Request):
    """The current plan's files (each with a ready download `url`), the files uploaded since
    (`uploads/<name>`), and a link to the dashboard."""
    session = await asyncio.to_thread(_need, user_id, session_id)
    run_id = session["state"].get("run_id")
    names = await asyncio.to_thread(_available, run_id)
    arts = [{"filename": a.pop("name"), "kind": "plan", "versions": [0], "latest_version": 0, **a} for a in _attachments(run_id, names)]
    arts += [{"filename": "uploads/" + u["original"], "kind": "upload", "role": u["role"], "versions": [0],
              "latest_version": 0} for u in _uploads(session)]
    data = {"user_id": user_id, "session_id": session_id, "run_id": run_id, "artifacts": arts,
            "links": [{"title": "Dashboard", "url": links.dashboard(run_id)}] if names else []}
    return SessionResponse(success=True, message=f"Artifacts retrieved for session {session_id}",
                           data=links.render(data, base_url(request), user_id, session_id, _plans(session)))


async def _plan_file(run_id: str, filename: str, how: str) -> Response:
    from shared import exporters
    try:
        data, media, _ = await asyncio.to_thread(exporters.export, run_id, FILES[filename][0])
    except (KeyError, FileNotFoundError):
        raise HTTPException(status_code=404, detail=f"File {filename} not found for this plan")
    return Response(content=data, media_type=media, headers={"Content-Disposition": f"{how}; filename*=UTF-8''{quote(filename)}",
                                                             "Cache-Control": "private, max-age=300"})


_BYTES = {200: {"content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}, "description": "The file"}}


@router.get("/get_artifact/{user_id}/{session_id}/{filename:path}", summary="Download one of a chat's files (with the API key)",
            response_class=Response, responses=_BYTES)
async def get_artifact(user_id: str, session_id: str, filename: str, version: Optional[int] = None):
    """For server-side use. In the browser, use the `url` of an attachment instead."""
    session = await asyncio.to_thread(_need, user_id, session_id)
    if filename.startswith("uploads/"):
        u = next((u for u in _uploads(session) if u["original"] == filename[8:]), None)
        data = await asyncio.to_thread(store.read_file, APP, user_id, session_id, u["name"]) if u else None
        if data is None:
            raise HTTPException(status_code=404, detail=f"Artifact {filename} not found in session {session_id}")
        return Response(content=data, media_type=_mime("xlsx"), headers={
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(Path(u['original']).stem + '.xlsx')}"})
    filename = _ALIASES.get(filename, filename)
    run_id = session["state"].get("run_id")
    if filename not in FILES or not run_id:
        raise HTTPException(status_code=404, detail=f"Artifact {filename} not found in session {session_id}")
    return await _plan_file(run_id, filename, "inline")


@router.get("/", summary="About the agent")
async def root():
    """Name, description, example prompts and accepted file types, for the agent catalog."""
    return {"message": f"SupplyIQ {AGENT} API (AskAI contract)", "app_name": APP, "agent": AGENT, "description": DESCRIPTION,
            "example_prompts": ["What should I upload?", "build plan", *[q["message"] for q in QUESTIONS]],
            "upload": {k: v for k, v in _upload_meta().items() if k != "url"}}


@router.get("/health", summary="Health check")
async def health():
    return {"status": "healthy", "runner_initialized": True}


@router.get("/openapi.json", include_in_schema=False)
async def openapi_json():
    return JSONResponse(spec())


def spec() -> dict:
    """OpenAPI for the AskAI endpoints only (docs/askai_openapi.json is this, saved)."""
    from fastapi import FastAPI
    from fastapi.openapi.utils import get_openapi
    app = FastAPI()
    app.include_router(router, prefix="/askai", tags=["Agent API"])
    app.include_router(public, prefix="/askai", tags=["Links opened in the browser"])
    out = get_openapi(title=f"{AGENT} API", version="2.0.0", routes=app.routes,
                      description="See docs/ASKAI_INTEGRATION.md for the guide, every reply kind and examples.")
    out["components"]["securitySchemes"] = {"bearer": {"type": "http", "scheme": "bearer"},
                                            "apiKey": {"type": "apiKey", "in": "header", "name": "X-API-Key"},
                                            "userToken": {"type": "apiKey", "in": "header", "name": user_token.HEADER}}
    for path, ops in out["paths"].items():
        for op in ops.values():
            op["security"] = [] if "Links opened in the browser" in op.get("tags", []) else \
                [{"bearer": [], "userToken": []}, {"apiKey": [], "userToken": []}]
    return out


# --------------------------------------------------------------------------- #
# Opened from a link in a reply
# --------------------------------------------------------------------------- #
def page(title: str, body: str, status: int = 200) -> HTMLResponse:
    """A small stand-alone message page."""
    return HTMLResponse("<!DOCTYPE html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
                        f"<title>{html.escape(title)}</title><body style='font-family:system-ui,sans-serif;max-width:560px;margin:12vh auto;"
                        f"padding:0 24px;color:#14213d;line-height:1.5'><h2>{html.escape(title)}</h2><p>{html.escape(body)}</p></body></html>",
                        status_code=status, headers={"Referrer-Policy": "no-referrer", "Cache-Control": "no-store"})


def expired() -> HTMLResponse:
    return page("This link has expired", f"Go back to the chat and ask the {AGENT} for a new one, for example "
                                         "“open the dashboard” or “give me the files”.", 403)


@public.get("/files/{run_id}/{filename}", summary="Download a plan's file (signed link)", response_class=Response, responses=_BYTES)
async def plan_file(run_id: str, filename: str, t: str = ""):
    """The `url` of an attachment. Use it as given; it expires at `expires_at`."""
    if not links.verify("plan", run_id, t):
        return expired()
    return await _plan_file(run_id, filename, "attachment")


@public.get("/templates/{name}", summary="Download an Excel template", response_class=Response, responses=_BYTES)
async def template_file(name: str):
    data = await asyncio.to_thread(templates.build, name)
    if data is None:
        raise HTTPException(status_code=404, detail="Unknown template")
    return Response(content=data, media_type=_mime("xlsx"), headers={"Content-Disposition": f'attachment; filename="{name}"'})


@public.get("/upload_page/{user_id}/{session_id}", summary="Page to add files to a chat (signed link)", response_class=HTMLResponse)
async def upload_page(user_id: str, session_id: str, t: str = ""):
    """The `upload.url` in a reply's metadata. Open it in a new tab."""
    if not links.verify("upload", f"{user_id}/{session_id}", t):
        return expired()
    if await asyncio.to_thread(store.get, APP, user_id, session_id) is None:
        return page("Chat not found", "This chat was deleted. Start a new one and ask for a new upload link.", 404)
    text = (Path(__file__).resolve().parent / "static" / "upload_page.html").read_text(encoding="utf-8")
    text = (text.replace("{{AGENT}}", html.escape(AGENT)).replace("{{ACCEPT}}", ",".join(sorted(convert.SUPPORTED)))
            .replace("{{MAX_MB}}", str(MAX_FILE_MB)).replace("{{MAX_FILES}}", str(MAX_UPLOADS)))
    return HTMLResponse(text, headers={"Referrer-Policy": "no-referrer", "Cache-Control": "no-store"})


@public.post("/upload_page/{user_id}/{session_id}", include_in_schema=False)
async def upload_page_post(user_id: str, session_id: str, request: Request, t: str = "", files: list[UploadFile] = File(...)):
    if not links.verify("upload", f"{user_id}/{session_id}", t):
        raise HTTPException(status_code=403, detail="This upload link has expired. Ask for a new one in the chat.")
    return await _upload(user_id, session_id, files, request)
