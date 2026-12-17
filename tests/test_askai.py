"""The AskAI Stock Forecasting Agent (ui/askai.py): greeting -> upload -> build plan (streamed steps)
-> summary with links and files -> questions. Offline: the full run is replaced by the four agents'
tools called in order (as the MCP pipeline does), so no agent services, BigQuery or Gemini."""
import asyncio
import base64
import json
import re
import time
from urllib.parse import urlsplit

import pandas as pd
import pytest

from tests.conftest import DEMO_INPUTS, DEMO_MASTER, UPLOADS

U1 = "tester@company.com"


@pytest.fixture(scope="module")
def client():
    from fastapi.testclient import TestClient
    from ui.app import app
    with TestClient(app) as c:          # one event loop for all requests, as on a real server
        yield c


def _fake_run(run_id, files, pm_bytes, extra=None, pause=0.0):
    """full_run_lines without agent services: save the inputs, call each agent's tool, emit the same lines."""
    async def gen():
        from agents.remote_a2a.cost.tool import cost_plan
        from agents.remote_a2a.data_steward.tool import intake_sheets
        from agents.remote_a2a.forecaster.tool import forecast_consensus
        from agents.remote_a2a.stock_planner.tool import supply_risk
        from shared import run_store as S
        from ui import app as U
        for name, data in files:
            S.save_input(run_id, name, data)
        if pm_bytes:
            S.save_master(run_id, pm_bytes)
        yield json.dumps({"type": "start", "run_id": run_id, "files": len(files)}) + "\n"
        for key, fn in [("data_steward", intake_sheets), ("forecaster", forecast_consensus),
                        ("stock_planner", supply_risk), ("cost", cost_plan)]:
            yield json.dumps({"type": "step", "key": key, "state": "running", "text": "working"}) + "\n"
            await asyncio.sleep(pause)
            fn(run_id)
            yield json.dumps({"type": "step", "key": key, "state": "done", "text": "finished", "via": "mcp"}) + "\n"
        changes = U._record_changes(run_id, (extra or {}).get("base_run"))
        yield json.dumps({"type": "step", "key": "workbook", "state": "done", "text": "Workbook ready"}) + "\n"
        yield json.dumps({"type": "done", "run_id": run_id, "workbook": True, "ai_calls": {"pipeline": 0, "narrative": 0},
                          "changes": changes}) + "\n"
    return gen()


@pytest.fixture(autouse=True)
def offline_run(monkeypatch):
    from ui import app as U
    monkeypatch.setattr(U, "full_run_lines", _fake_run)
    monkeypatch.setenv("RATE_LIMITS", "off")


def _session(client, user=U1):
    r = client.post("/askai/create_session", json={"user_id": user})
    assert r.status_code == 200
    return r.json()["data"]["session"]["id"]


def _ask(client, sid, message, user=U1, **extra):
    r = client.post("/askai/query", json={"user_id": user, "session_id": sid, "message": message, **extra})
    assert r.status_code == 200, r.text
    return r.json()["data"]["ai_responses"]


def _stream(client, sid, message, user=U1):
    with client.stream("POST", "/askai/query/stream", json={"user_id": user, "session_id": sid, "message": message}) as r:
        assert r.status_code == 200
        events = [json.loads(line[6:]) for line in r.iter_lines() if line.startswith("data: ")]
    assert events[-1]["type"] == "complete"
    return [e["content"] for e in events if e["type"] == "ai_response"]


def _upload(client, sid, paths, user=U1, names=None):
    files = [("files", ((names or {}).get(p, p.name), p.read_bytes())) for p in paths]
    r = client.post(f"/askai/upload/{user}/{sid}", files=files)
    assert r.status_code == 200, r.text
    return r.json()["data"]


def _get(client, sid, user=U1):
    return client.get(f"/askai/get_session/{user}/{sid}").json()


def _path(url):
    u = urlsplit(url)
    return u.path + ("?" + u.query if u.query else "")


def _units(run_id):
    from shared import reports
    s = reports.build_summary(run_id)
    return s["consensus_units"], s["regions"]


@pytest.fixture(scope="module")
def built(client):
    """One chat with a finished plan on the six demo regions."""
    from ui import app as U
    old, U.full_run_lines = U.full_run_lines, _fake_run
    sid = _session(client)
    _upload(client, sid, [*DEMO_INPUTS, DEMO_MASTER], names={DEMO_MASTER: "product master.xlsx"})
    replies = _stream(client, sid, "build plan")
    U.full_run_lines = old
    return sid, replies


# ------------------------------------------------------------------ before a plan

def test_welcome_and_greeting(client):
    d = client.post("/askai/create_session", json={"user_id": U1}).json()["data"]
    assert d["welcome"]["metadata"]["kind"] == "intro" and d["session"]["events"] == []
    [r] = _ask(client, d["session"]["id"], "Hi")
    assert r["metadata"]["kind"] == "intro"
    assert "Stock Forecasting Agent" in r["text"] and "product master" in r["text"] and "build plan" in r["text"]
    assert "askai-link" not in json.dumps([r, d])
    for url in re.findall(r"\]\((http[^)]+)\)", r["text"]):            # both templates and the upload page open
        assert client.get(_path(url)).status_code == 200, url


def test_no_plan_yet_guides_instead_of_answering(client):
    sid = _session(client)
    for m in ("Which products run out in this plan?", "build plan", "open the dashboard", "give me the files"):
        [r] = _ask(client, sid, m)
        assert r["metadata"]["kind"] == "needs_files" and "build plan" in r["text"], m
        assert r["metadata"]["upload"]["url"].startswith("http")
    [r] = _ask(client, sid, "What should I upload?")
    assert r["metadata"]["kind"] == "upload_help" and "Team_Forecast" in r["text"] and len(r["metadata"]["attachments"]) == 2


def test_templates_are_accepted_by_the_agent(client):
    from shared import precheck, templates
    r = precheck.check_file("Europe plan.xlsx", templates.build(templates.REGION))
    assert r["role"] == "region" and r["regions"] == ["Europe"] and r["forecast_months"] == 3
    assert precheck.check_file("anything.xlsx", templates.build(templates.MASTER))["role"] == "master"


def test_uploads_are_checked(client, tmp_path):
    sid = _session(client)
    bad = tmp_path / "Brazil plan.csv"
    bad.write_text("Product,Units\nA,1\nB,2\n")
    d = _upload(client, sid, [bad, DEMO_INPUTS[0], DEMO_MASTER], names={DEMO_MASTER: "stock list.xlsx"})
    assert len(d["problems"]) == 1 and "missing required column" in d["problems"][0]
    region, master = d["uploaded"]
    assert region["regions"] == ["APAC"] and region["forecast_months"] == 6
    assert master["role"] == "master"                                 # recognised by its columns, not its name
    [r] = d["ai_responses"]
    assert r["metadata"]["ready_to_build"] and "APAC" in r["text"] and "Brazil plan.csv" in r["text"]


def test_every_demo_upload_format_is_read(client):
    sid = _session(client)
    d = _upload(client, sid, sorted((UPLOADS / "A_all_regions_mixed_formats").iterdir()))
    assert not d["problems"] and {r for u in d["uploaded"] for r in u.get("regions", [])} == {
        "APAC", "Europe", "Greater_China", "LATAM", "MEA", "North_America"}


def test_files_can_ride_on_a_query(client):
    sid = _session(client)
    att = [{"filename": p.name, "content_base64": base64.b64encode(p.read_bytes()).decode()} for p in DEMO_INPUTS[:2]]
    att.append({"filename": "notes.docx", "content_base64": base64.b64encode(b"x").decode()})
    [r] = _ask(client, sid, "", files=att)
    assert r["metadata"]["kind"] == "upload"
    assert len(r["metadata"]["uploaded"]) == 2 and len(r["metadata"]["problems"]) == 1
    assert client.delete(f"/askai/delete_upload/{U1}/{sid}/{DEMO_INPUTS[0].name}").status_code == 200
    _ask(client, sid, f"remove {DEMO_INPUTS[1].name}")
    assert _get(client, sid)["state"]["uploads"] == []
    _upload(client, sid, [DEMO_INPUTS[0]])
    _ask(client, sid, "clear the uploads")
    assert _get(client, sid)["state"]["uploads"] == []


def test_files_and_build_in_one_message(client):
    sid = _session(client)
    att = [{"filename": DEMO_INPUTS[0].name, "content_base64": base64.b64encode(DEMO_INPUTS[0].read_bytes()).decode()}]
    kinds = [r["metadata"]["kind"] for r in _ask(client, sid, "Here is my file, please build the plan", files=att)]
    assert kinds[0] == "upload" and kinds[-1] == "summary"


def test_corrected_file_replaces_the_earlier_one(client):
    sid = _session(client)
    _upload(client, sid, [DEMO_INPUTS[0]])
    d = _upload(client, sid, [DEMO_INPUTS[0]], names={DEMO_INPUTS[0]: "APAC corrected v2.xlsx"})
    assert [u["original"] for u in d["uploads"]] == ["APAC corrected v2.xlsx"]
    assert "Replaced" in d["ai_responses"][0]["text"]


# ------------------------------------------------------------------ building

def test_build_steps_and_summary(client, built):
    _, replies = built
    steps = [r["metadata"] for r in replies if r["metadata"]["kind"] == "step"]
    assert [s["step"] for s in steps if s["state"] == "done"] == ["data_steward", "forecaster", "stock_planner", "cost", "workbook"]
    assert all(s["total"] == 5 for s in steps)
    last = replies[-1]
    m = last["metadata"]
    assert m["kind"] == "summary" and "units" in last["text"] and f"/dashboard/{m['run_id']}?t=" in m["dashboard_url"]
    assert set(m["sources"]["regions"].values()) == {"upload"} and m["sources"]["master"] == "upload"
    assert m["actions"][0]["url"] == m["dashboard_url"] and "plan_summary.pdf" not in m["short_text"]
    for a in m["attachments"]:
        assert {"name", "title", "description", "format", "mime_type", "url", "expires_at"} <= set(a) and a["url"] in last["text"]
        r = client.get(_path(a["url"]))
        assert r.status_code == 200 and "attachment" in r.headers["content-disposition"] and len(r.content) > 500


def test_chat_reads_back_with_working_links(client, built):
    sid, _ = built
    s = _get(client, sid)
    assert s["state"]["build"]["status"] == "done" and s["state"]["uploads"] == [] and s["title"]
    assert "askai-link" not in json.dumps(s)
    last = next(e for e in reversed(s["events"]) if (e.get("metadata") or {}).get("kind") == "summary")
    assert client.get(_path(last["metadata"]["attachments"][0]["url"])).status_code == 200
    progress = [e for e in s["events"] if (e.get("metadata") or {}).get("kind") == "progress"]
    assert len(progress) == 1 and len(progress[0]["metadata"]["steps"]) == 5
    assert not [e for e in s["events"] if (e.get("metadata") or {}).get("kind") == "step"]
    titles = [x["title"] for x in client.get(f"/askai/list_sessions/{U1}").json()["data"]["sessions"]["sessions"] if x["id"] == sid]
    assert titles == [s["title"]]


def test_dashboard_and_files_by_chat(client, built):
    sid, replies = built
    run_id = replies[-1]["metadata"]["run_id"]
    [r] = _ask(client, sid, "open the dashboard")
    assert r["metadata"]["kind"] == "dashboard"
    page = client.get(_path(r["metadata"]["dashboard_url"]), follow_redirects=False)
    assert page.status_code == 302 and f"run={run_id}&solo=1&t=" in page.headers["location"]
    [r] = _ask(client, sid, "Can I get the data as csv?")
    assert [a["name"] for a in r["metadata"]["attachments"]] == ["consolidated_data.csv"]
    assert b"Region" in client.get(_path(r["metadata"]["attachments"][0]["url"])).content[:500]
    [r] = _ask(client, sid, "What is the summary document?")
    assert r["metadata"]["attachments"][0]["name"] == "plan_summary.pdf" and "What it is" in r["text"]
    [r] = _ask(client, sid, "show my plans")
    assert r["metadata"]["kind"] == "plans" and run_id in r["text"]
    d = client.get(f"/askai/list_artifacts/{U1}/{sid}").json()["data"]
    assert {"plan_summary.pdf", "consolidated_data.csv", "consolidated_data.json"} <= {a["filename"] for a in d["artifacts"]}
    assert client.get(f"/askai/get_artifact/{U1}/{sid}/consolidated_data.csv").status_code == 200


def test_rebuild_with_one_region_keeps_the_others(client):
    sid = _session(client)
    _upload(client, sid, [*DEMO_INPUTS, DEMO_MASTER])
    first = _stream(client, sid, "build plan")[-1]["metadata"]["run_id"]
    latam = next(p for p in DEMO_INPUTS if "LATAM" in p.name)
    d = _upload(client, sid, [latam])
    assert "earlier plan in this chat" in d["ai_responses"][0]["text"]
    m = _stream(client, sid, "yes")[-1]["metadata"]                   # "yes" answers the upload reply
    assert m["kind"] == "summary" and m["run_id"] != first
    assert m["sources"]["regions"]["LATAM"] == "upload" and m["sources"]["regions"]["Europe"] == "previous_plan"
    assert m["sources"]["master"] == "previous_plan"
    assert _units(m["run_id"]) == _units(first)                       # same data: the same plan, nothing lost or doubled
    from agents.analyst.tools import compare_plans
    from shared import run_store as S
    assert S.read_json(m["run_id"], "changes.json")["base"] == first
    assert "first plan" not in compare_plans(m["run_id"])
    # the first plan of a chat is never compared with somebody else's
    assert S.read_json(first, "changes.json")["base"] is None and "first plan" in compare_plans(first)


def test_shared_data_fills_what_the_chat_lacks(monkeypatch):
    from shared import bq_data
    europe = next(p for p in DEMO_INPUTS if "Europe" in p.name).read_bytes()
    monkeypatch.setattr(bq_data, "current_inputs", lambda: ([("region_Europe.xlsx", europe), ("region_APAC.xlsx", b"shared")], b"pm"))
    monkeypatch.setenv("SHARED_DATA", "on")
    files, pm, src = bq_data.fill_gaps([("region_01_APAC.xlsx", b"mine")], {"APAC"}, None)
    assert [n for n, _ in files] == ["region_01_APAC.xlsx", "region_Europe.xlsx"]
    assert src == {"regions": {"APAC": "upload", "Europe": "shared_data"}, "master": "shared_data"} and pm == b"pm"


def test_two_files_for_one_region_are_not_added_up(tmp_path):
    from engine import intake
    (tmp_path / "region_01_a.xlsx").write_bytes(DEMO_INPUTS[0].read_bytes())
    one = len(intake.run(tmp_path).data)
    (tmp_path / "region_02_b.xlsx").write_bytes(DEMO_INPUTS[0].read_bytes())
    both = intake.run(tmp_path)
    assert len(both.data) == one and any("later file" in i["Message"] for i in both.issues)


def _body(sid, message):
    from ui.askai import SessionQuery
    return SessionQuery(user_id=U1, session_id=sid, message=message)


def test_build_survives_a_lost_client_and_keeps_new_uploads(client, monkeypatch):
    """The reader leaves after the first step; a file is added meanwhile; a second build is refused."""
    from starlette.requests import Request

    from ui import app as U
    from ui import askai
    monkeypatch.setattr(U, "full_run_lines", lambda *a, **k: _fake_run(*a, **k, pause=0.4))
    sid = _session(client)
    _upload(client, sid, [DEMO_INPUTS[0]])
    req = Request({"type": "http", "method": "POST", "path": "/", "headers": [(b"host", b"test")], "scheme": "http",
                   "query_string": b"", "server": ("test", 80), "client": ("1.1.1.1", 1)})

    async def scenario():
        resp = await askai.query_stream(_body(sid, "build plan"), req)
        it = resp.body_iterator
        assert '"step": "start"' in await it.__anext__()
        await it.aclose()                                             # the client is gone
        await asyncio.sleep(0.3)
        live = askai._rendered(askai._need(U1, sid), "http://test")
        assert live["state"]["build"]["status"] == "running"
        out = await askai._start(_body(sid, "build plan"), req)
        assert (await out.get())["metadata"]["kind"] == "building"
        await asyncio.to_thread(askai.add_files, askai._need(U1, sid), [(DEMO_INPUTS[1].name, DEMO_INPUTS[1].read_bytes())])
        while askai._TASKS:
            await asyncio.sleep(0.05)

    asyncio.run(scenario())
    s = _get(client, sid)
    assert s["state"]["build"]["status"] == "done" and s["events"][-1]["metadata"]["kind"] == "summary"
    assert [u["original"] for u in s["state"]["uploads"]] == [DEMO_INPUTS[1].name]


def test_failed_build_keeps_the_files(client, monkeypatch):
    from ui import app as U

    def broken(run_id, files, pm, extra=None):
        async def gen():
            yield json.dumps({"type": "step", "key": "data_steward", "state": "running", "text": "working"}) + "\n"
            yield json.dumps({"type": "error", "text": "RuntimeError: boom"}) + "\n"
        return gen()
    monkeypatch.setattr(U, "full_run_lines", broken)
    sid = _session(client)
    _upload(client, sid, [DEMO_INPUTS[0]])
    last = _stream(client, sid, "build plan")[-1]
    assert last["metadata"]["kind"] == "error" and "Data Steward" in last["text"] and "boom" not in last["text"]
    s = _get(client, sid)["state"]
    assert s["build"]["status"] == "error" and len(s["uploads"]) == 1


def test_interrupted_build_is_not_running_forever(client):
    from shared import session_store as store
    sid = _session(client)
    store.update("supplyiq", U1, sid, lambda s: s["state"].update(build={"status": "running", "run_id": "x", "steps": [],
                                                                        "updated_at": time.time() - 999}))
    assert _get(client, sid)["state"]["build"]["status"] == "error"


# ------------------------------------------------------------------ questions

def test_questions_go_to_the_analyst_with_context(client, built, monkeypatch):
    from ui import askai
    seen = {}

    async def fake(run_id, question, history, emit=None, plans=None):
        seen.update(run_id=run_id, question=question, history=history)
        return "Respiclear Junior."
    monkeypatch.setattr(askai, "_ask_analyst", fake)
    sid, replies = built
    [r] = _ask(client, sid, "Hi, which products run out in this plan?")
    assert r["text"] == "Respiclear Junior." and r["metadata"]["kind"] == "answer" and r["metadata"]["suggestions"]
    assert seen["question"].startswith("which products") and seen["run_id"] == replies[-1]["metadata"]["run_id"]
    assert "askai-link" not in seen["history"] and "http" not in seen["history"]


def test_unsure_build_asks_first(client, built, monkeypatch):
    from ui import intents
    monkeypatch.setattr(intents, "classify", lambda *a, **k: "build")
    [r] = _ask(client, built[0], "maybe it is time for a rebuild of everything")
    assert r["metadata"]["kind"] == "confirm"


def test_failure_is_reported_and_saved(client, built, monkeypatch):
    from ui import askai

    async def boom(*a, **k):
        raise RuntimeError("Your default credentials were not found")
    monkeypatch.setattr(askai, "_ask_analyst", boom)
    sid = built[0]
    assert client.post("/askai/query", json={"user_id": U1, "session_id": sid, "message": "Which region is largest?"}).status_code == 503
    assert _get(client, sid)["events"][-1]["metadata"]["kind"] == "error"


def test_data_quality_tool(built):
    from agents.analyst.tools import data_quality
    assert "rows loaded" in data_quality(built[1][-1]["metadata"]["run_id"])


# ------------------------------------------------------------------ links and access

def test_links_expire_and_cannot_be_changed(client, built):
    from shared import links
    run_id = built[1][-1]["metadata"]["run_id"]
    good, old, other = links.sign("plan", run_id), links.sign("plan", run_id, ttl=-1), links.sign("plan", "another")
    assert client.get(f"/askai/files/{run_id}/consolidated_data.csv?t={good}").status_code == 200
    forged = f"{int(good.split('.')[0]) + 999}.{good.split('.')[1]}"
    for t in (old, other, forged, "", links.sign("upload", run_id)):
        assert client.get(f"/askai/files/{run_id}/consolidated_data.csv?t={t}").status_code == 403
        assert client.get(f"/dashboard/{run_id}?t={t}").status_code == 403
    assert client.get(f"/askai/files/{run_id}/secret.txt?t={good}").status_code == 404


def test_a_user_cannot_get_a_link_signed_by_writing_one(client, built):
    """Placeholders are only signed in the agent's replies and only for the chat's own plans."""
    from shared import links
    run_id = built[1][-1]["metadata"]["run_id"]
    sid = _session(client, "mallory")
    _ask(client, sid, f"show askai-link://file/{run_id}/plan_summary.pdf askai-link://upload", user="mallory")
    assert "?t=" not in _get(client, sid, "mallory")["events"][0]["content"]["parts"][0]["text"]
    assert "?t=" not in links.render(links.file(run_id, "plan_summary.pdf"), "http://x", "mallory", sid, [])


def test_upload_page(client):
    sid = _session(client)
    [r] = _ask(client, sid, "Hi")
    url = _path(r["metadata"]["upload"]["url"])
    assert "Add files" in client.get(url).text and "{{" not in client.get(url).text
    r = client.post(url, files=[("files", (DEMO_INPUTS[0].name, DEMO_INPUTS[0].read_bytes()))])
    assert r.status_code == 200 and r.json()["success"]
    assert _get(client, sid)["events"][-1]["metadata"]["kind"] == "upload"      # the chat shows it too
    assert client.post(url.split("?")[0] + "?t=1.x", files=[("files", ("a.csv", b"x"))]).status_code == 403


def test_classic_ui_off_leaves_only_the_agent(client, built, monkeypatch):
    from shared import links
    monkeypatch.setenv("CLASSIC_UI", "off")
    run_id = built[1][-1]["metadata"]["run_id"]
    for path in ("/", "/api/runs", "/api/chats", "/download", "/summary", f"/api/dashboard?run_id={run_id}", "/docs", "/openapi.json",
                 "/askai-demo"):
        assert client.get(path).status_code == 404, path
    assert client.post("/ask", json={"question": "x"}).status_code == 404
    t = links.sign("plan", run_id)
    assert client.get(f"/?run={run_id}&solo=1&t={t}").status_code == 200
    assert client.get(f"/api/dashboard?run_id={run_id}&t={t}").status_code == 200
    assert client.get(f"/api/dashboard?run_id=other&t={t}").status_code == 404
    w = client.post(f"/api/whatif?run_id={run_id}&t={t}", json={"run_id": "other", "demand_scale": 1.1})
    assert w.status_code == 200 and w.json()["run_id"] == run_id       # the body can't switch to another plan
    # naming two plans must not pass the check with one and read the other
    assert client.get(f"/api/dashboard?run={run_id}&t={t}").status_code == 404
    assert client.get(f"/api/dashboard?run_id=other&run_id={run_id}&t={t}").json().get("run_id") in (run_id, None)
    assert client.get("/askai/health").status_code == 200 and client.get("/static/app.js").status_code == 200


def test_api_key(client, built, monkeypatch):
    monkeypatch.setenv("ASKAI_API_KEY", "k1")
    assert client.get("/askai/health").status_code == 401
    assert client.get("/askai/health", headers={"X-API-Key": "k1"}).status_code == 200
    assert client.get("/askai/health", headers={"Authorization": "Bearer k1"}).status_code == 200
    assert client.get(_path(built[1][-1]["metadata"]["attachments"][0]["url"])).status_code == 200     # a link needs no key


def test_limits_are_per_user(client, monkeypatch):
    from ui import guards
    monkeypatch.setenv("RATE_LIMITS", "on")
    monkeypatch.setattr(guards, "ASK", guards.Limiter("ask"))
    guards.ASK.per_caller = 1
    a, b = _session(client, "ann"), _session(client, "bob")

    def ask(user, sid):
        return client.post("/askai/query", json={"user_id": user, "session_id": sid, "message": "hi"})
    assert ask("ann", a).status_code == 200
    r = ask("ann", a)
    assert r.status_code == 429 and "Retry-After" in r.headers
    assert ask("bob", b).status_code == 200


def test_bad_requests(client):
    sid = _session(client)

    def q(**k):
        return client.post("/askai/query", json={"user_id": U1, "session_id": sid, "message": " ", **k}).status_code
    assert q() == 422 and q(session_id="nope", message="hi") == 404
    assert client.post("/askai/create_session", json={"user_id": "../x"}).status_code == 400
    assert client.get("/dashboard/doesnotexist").status_code == 403
    assert client.delete(f"/askai/delete_session/{U1}/{sid}").status_code == 200
    assert client.get(f"/askai/get_session/{U1}/{sid}").status_code == 404


# ------------------------------------------------------------------ sessions

def test_concurrent_changes_are_all_kept():
    from concurrent.futures import ThreadPoolExecutor

    from shared import session_store as store
    s = store.create("supplyiq", "conc")

    def add(i):
        ev = store.event("user", f"m{i}", "e")
        store.update("supplyiq", "conc", s["id"], lambda x: (store.add_events(x, ev), store.add_events(x, ev)))
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(add, range(40)))
    assert len(store.get("supplyiq", "conc", s["id"])["events"]) == 40


def test_cloud_storage_update_retries_on_conflict(monkeypatch):
    """Cloud Storage: someone else writes between our read and our write -> read again, keep both."""
    from google.api_core import exceptions as gx

    from shared import run_store as S
    from shared import session_store as store
    box = {"gen": 1, "body": json.dumps({"id": "s", "appName": "supplyiq", "userId": "u", "state": {}, "events": []}), "clash": True}

    class Blob:
        name = "x"

        def __init__(self):
            self.generation = box["gen"]

        def download_as_text(self, if_generation_match=None):
            return box["body"]

        def upload_from_string(self, body, content_type=None, if_generation_match=None):
            if box.pop("clash", False):
                other = json.loads(box["body"])
                other["state"]["theirs"] = 1
                box.update(gen=box["gen"] + 1, body=json.dumps(other))
            if if_generation_match != box["gen"]:
                raise gx.PreconditionFailed("changed")
            box.update(gen=box["gen"] + 1, body=body)
    monkeypatch.setattr(S, "_IS_GCS", True)
    monkeypatch.setattr(S, "_blob", lambda *a: Blob())
    monkeypatch.setattr(S, "_bucket", lambda: type("B", (), {"get_blob": lambda self, n: Blob()})())
    out = store.update("supplyiq", "u", "s", lambda s: s["state"].update(mine=1))
    assert out["state"] == {"theirs": 1, "mine": 1} and json.loads(box["body"])["state"] == {"theirs": 1, "mine": 1}


def test_pdf_has_the_executive_summary(demo_run):
    import io

    import pdfplumber

    from shared import exporters
    from shared import run_store as S
    S.write_json(demo_run, "narrative.json", {"text": "HEADLINE\nDemand & supply are <balanced>.", "used_gemini": False, "model": ""})
    with pdfplumber.open(io.BytesIO(exporters.export(demo_run, "pdf")[0])) as pdf:
        text = pdf.pages[0].extract_text()
    assert "Executive summary" in text and "<balanced>" in text


def test_prior_rows_survive_the_round_trip(built):
    from shared import bq_data
    parts = bq_data.plan_regions(built[1][-1]["metadata"]["run_id"])
    assert set(parts) == {"APAC", "Europe", "Greater_China", "LATAM", "MEA", "North_America"}
    assert all(isinstance(p, pd.DataFrame) and "__source_file" not in p for p in parts.values())


def test_unknown_regions_products_and_horizon(client):
    """Nothing depends on the demo data: invented names, 4 plan months, other headers, no cost or lane
    columns in the regional files. The plan's figures must equal the ones added up here."""
    from engine import config as C
    from shared import reports
    start = pd.Period(C.planning_month(), "M")
    price, cogs, freight = {"QX-1": 50, "QX-2": 80}, {"QX-1": 10, "QX-2": 20}, {"QX-1": 2, "QX-2": 3}
    units = {}
    files = []
    for i, region in enumerate(("Zubrowka", "Wakanda", "Atlantis")):
        rows = []
        for j, sku in enumerate(price):
            for k in range(-12, 4):
                n = 101 + 37 * i + 53 * j + 7 * (k + 12)
                rows.append({"Territory": region, "Item Code": sku, "Brand": f"Glimmerol {j}", "Period": str(start + k),
                             "Final Forecast": n, "Baseline": n + 5, "Actuals": n if k < 0 else None, "Plant": "Gotham"})
                if k >= 0:
                    units[sku] = units.get(sku, 0) + n
        files.append(("files", (f"{region}.csv", pd.DataFrame(rows).to_csv(index=False).encode())))
    master = pd.DataFrame([{"SKU": s, "Product": f"Glimmerol {j}", "Unit_COGS": cogs[s], "Unit_Commute_Cost": freight[s],
                            "Unit_Price": price[s], "On_Hand_Units": 500, "Monthly_Capacity_Units": 99999,
                            "Safety_Stock_Units": 100, "Lead_Time_Months": 1, "Batch_Expiry_Month": "2099-01",
                            "Expiring_Units": 0} for j, s in enumerate(price)])
    files.append(("files", ("product master.csv", master.to_csv(index=False).encode())))
    sid = _session(client)
    assert client.post(f"/askai/upload/{U1}/{sid}", files=files).status_code == 200
    done = _ask(client, sid, "build plan")[-1]
    assert done["metadata"]["kind"] == "summary", done["text"]
    s = reports.build_summary(done["metadata"]["run_id"])
    assert (s["consensus_units"], s["regions"], s["skus"], s["months"]) == (sum(units.values()), 3, 2, 4)
    assert s["revenue"] == sum(units[k] * price[k] for k in price)
    assert s["landed"] == sum(units[k] * (cogs[k] + freight[k]) for k in price)
    assert f"{sum(units.values()):,} units" in done["text"]
    for a in done["metadata"]["attachments"]:
        assert client.get(_path(a["url"])).status_code == 200, a["name"]


# ----------------------------------------------------------------------------- replies word by word

def _events(client, sid, message, **extra):
    with client.stream("POST", "/askai/query/stream", json={"user_id": U1, "session_id": sid, "message": message, **extra}) as r:
        return [json.loads(line[6:]) for line in r.iter_lines() if line.startswith("data: ")]


def _typed(events, rid):
    """What a client shows: deltas added up, cleared by each activity."""
    text = ""
    for e in events:
        if e.get("reply_id") == rid:
            text = text + e["delta"] if e["type"] == "text_delta" else ""
    return text


@pytest.fixture
def analyst_model(monkeypatch):
    """The real analyst agent, runner and tools, with a scripted model that streams as Gemini does."""
    from google.adk.models import BaseLlm, LlmResponse
    from google.genai import types
    from agents.analyst.agent import root_agent

    class Scripted(BaseLlm):
        fail: bool = False

        async def generate_content_async(self, llm_request, stream=False):
            answered = any(p.function_response for c in llm_request.contents for p in c.parts or [])
            run_id = re.search(r"run_id=(\w+)", str(llm_request.contents)).group(1)
            msg = lambda *p: types.Content(role="model", parts=list(p))          # noqa: E731
            if not answered:
                if stream:
                    yield LlmResponse(content=msg(types.Part(text="Let me check. ")), partial=True)
                call = types.FunctionCall(name="query_demand_supply", args={"run_id": run_id, "region": "North_America", "month": "2026-12"})
                yield LlmResponse(content=msg(types.Part(text="Let me check. "), types.Part(function_call=call)))
                return
            words = ["**North America** plans", " the most:\n\n| Region | Units |\n", "|---|---|\n| North America | 54,065 |"]
            for i, w in enumerate(words if stream else []):
                yield LlmResponse(content=msg(types.Part(text="hidden reasoning", thought=True)), partial=True)
                yield LlmResponse(content=msg(types.Part(text=w)), partial=True)
                if self.fail:
                    raise RuntimeError("503 overloaded")
            yield LlmResponse(content=msg(types.Part(text="".join(words))))
    model = Scripted(model="scripted")
    monkeypatch.setattr(root_agent, "model", model)
    return model


def test_answer_is_streamed_with_its_lookups(client, built, analyst_model):
    sid = built[0]
    ev = _events(client, sid, "Which region plans the most demand?", stream_text=True)
    final = [e["content"] for e in ev if e["type"] == "ai_response"]
    assert len(final) == 1 and ev[-1]["type"] == "complete" and ev[-1]["total_events"] == 1
    final = final[0]
    acts = [e for e in ev if e["type"] == "activity"]
    assert [a["state"] for a in acts] == ["running", "done"]
    assert acts[0]["label"] == "Checking demand and supply: North America, Dec 2026"
    assert len([e for e in ev if e["type"] == "text_delta"]) > 5
    assert _typed(ev, final["id"]) == final["text"] and final["text"].startswith("**North America**")
    assert "hidden reasoning" not in json.dumps(ev)
    assert final["metadata"]["activity"] == [{"label": acts[0]["label"]}]
    saved = _get(client, sid)["events"][-1]
    assert saved["id"] == final["id"] and saved["metadata"]["activity"] == final["metadata"]["activity"]


def test_without_stream_text_nothing_new_is_sent(client, built, analyst_model):
    ev = _events(client, built[0], "Which region plans the most demand?")
    assert [e["type"] for e in ev] == ["ai_response", "complete"]
    [r] = _ask(client, built[0], "Which region plans the most demand?", stream_text=True)      # /query: one whole answer
    assert r["text"].startswith("**North America**")


def test_ready_made_replies_are_typed_too(client, built):
    sid = built[0]
    for message in ("Hi", "open the dashboard", "give me the summary in excel"):
        ev = _events(client, sid, message, stream_text=True)
        r = next(e["content"] for e in ev if e["type"] == "ai_response")
        deltas = [e["delta"] for e in ev if e["type"] == "text_delta"]
        assert len(deltas) > 1 and "".join(deltas) == (r["metadata"].get("short_text") or r["text"])
        assert not any(d.count("](") != len(re.findall(r"\]\([^)\s]*\)", d)) for d in deltas)     # no link is cut in two


def test_failure_halfway_ends_with_an_error(client, built, analyst_model):
    analyst_model.fail = True
    ev = _events(client, built[0], "Which region plans the most demand?", stream_text=True)
    assert any(e["type"] == "text_delta" for e in ev) and (ev[-1]["type"], ev[-1]["code"]) == ("error", 503)
    assert _get(client, built[0])["events"][-1]["metadata"]["kind"] == "error"


def test_answers_before_a_plan_are_streamed(client, monkeypatch):
    from ui import intents

    def gemini(prompt, schema=None, timeout_s=20, on_text=None):
        for t in ("The Data Steward ", "reads your files."):
            on_text and on_text(t)
        return "The Data Steward reads your files."
    monkeypatch.setattr(intents, "gemini", gemini)
    ev = _events(client, _session(client), "How do you make the forecast?", stream_text=True)
    r = next(e["content"] for e in ev if e["type"] == "ai_response")
    assert r["text"].startswith("The Data Steward reads your files.\n\n") and _typed(ev, r["id"]) == r["text"]


# ----------------------------------------------------------------------------- how Gemini really streams

@pytest.fixture
def gemini_wire(monkeypatch):
    """The agent's own model class, with the network replaced by what Gemini sends when it streams: after a
    function call comes one more, empty chunk (found on the live service: ADK took it for the end of the answer)."""
    from google.adk.models import LlmResponse
    from google.adk.models.google_llm import Gemini
    from google.genai import types
    seen = {"stream": [], "broken": False}

    async def wire(self, llm_request, stream=False):
        seen["stream"].append(stream)
        msg = lambda *p: types.Content(role="model", parts=list(p))              # noqa: E731
        if not any(p.function_response for c in llm_request.contents for p in c.parts or []):
            run_id = re.search(r"run_id=(\w+)", str(llm_request.contents)).group(1)
            yield LlmResponse(content=msg(types.Part(function_call=types.FunctionCall(name="query_planning_data", args={"run_id": run_id}))))
            if stream:
                yield LlmResponse(content=msg(types.Part(text="")))
            return
        if stream and seen["broken"]:
            yield LlmResponse(content=msg(types.Part(text="")))
            return
        for w in ("North America ", "plans the most.") if stream else ():
            yield LlmResponse(content=msg(types.Part(text=w)), partial=True)
        yield LlmResponse(content=msg(types.Part(text="North America plans the most.")))
        if stream:
            yield LlmResponse(content=msg(types.Part(text="")))
    monkeypatch.setattr(Gemini, "generate_content_async", wire)
    return seen


def test_streamed_answer_after_a_lookup(client, built, gemini_wire):
    ev = _events(client, built[0], "Which region plans the most demand?", stream_text=True)
    r = next(e["content"] for e in ev if e["type"] == "ai_response")
    assert r["text"] == "North America plans the most." == _typed(ev, r["id"])
    assert gemini_wire["stream"] == [True, True] and [a["label"] for a in r["metadata"]["activity"]] == ["Reading the plan's figures"]


def test_empty_stream_falls_back_to_a_whole_answer(client, built, gemini_wire):
    gemini_wire["broken"] = True
    ev = _events(client, built[0], "Which region plans the most demand?", stream_text=True)
    r = next(e["content"] for e in ev if e["type"] == "ai_response")
    assert r["text"] == "North America plans the most." == _typed(ev, r["id"]) and gemini_wire["stream"][-1] is False


def test_build_ends_when_the_last_step_was_slow(client, monkeypatch):
    """The live timing: the workbook takes a while, then its "done" and the end arrive together. On Python
    3.11 (the server's) the cancelled progress saver carried on, and the summary never came."""
    from ui import app as U

    def slow(*a, **k):
        async def gen():
            async for line in _fake_run(*a, **k):
                if '"workbook", "state": "done"' in line:
                    yield json.dumps({"type": "step", "key": "workbook", "state": "running", "text": "working"}) + "\n"
                    await asyncio.sleep(3.5)
                yield line
        return gen()
    monkeypatch.setattr(U, "full_run_lines", slow)
    sid = _session(client)
    _upload(client, sid, [*DEMO_INPUTS, DEMO_MASTER], names={DEMO_MASTER: "product master.xlsx"})
    t0 = time.time()
    replies = _stream(client, sid, "build plan")
    assert replies[-1]["metadata"]["kind"] == "summary" and time.time() - t0 < 40
    updated = _get(client, sid)["state"]["build"]
    time.sleep(2)
    assert updated["status"] == "done" and _get(client, sid)["state"]["build"] == updated      # nothing writes it any more
