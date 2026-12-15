"""The AskAI Stock Forecast Agent (ui/askai.py): greeting -> upload -> build plan (streamed steps)
-> summary with a dashboard link and files. Offline: the full run is replaced by the four agents'
tools called in order (as the MCP pipeline does), so no agent services, BigQuery or Gemini."""
import base64
import json

import pytest

from tests.conftest import DEMO_INPUTS, DEMO_MASTER


@pytest.fixture(scope="module")
def client():
    from fastapi.testclient import TestClient
    from ui.app import app
    return TestClient(app)


@pytest.fixture(autouse=True)
def offline_run(monkeypatch):
    """full_run_lines without agent services: save the inputs, call each agent's tool, emit the same lines."""
    from ui import app as U

    def fake(run_id, files, pm_bytes, extra=None):
        async def gen():
            from agents.remote_a2a.cost.tool import cost_plan
            from agents.remote_a2a.data_steward.tool import intake_sheets
            from agents.remote_a2a.forecaster.tool import forecast_consensus
            from agents.remote_a2a.stock_planner.tool import supply_risk
            from shared import run_store as S
            for name, data in files:
                S.save_input(run_id, name, data)
            if pm_bytes:
                S.save_master(run_id, pm_bytes)
            yield json.dumps({"type": "start", "run_id": run_id, "files": len(files)}) + "\n"
            for key, fn in [("data_steward", intake_sheets), ("forecaster", forecast_consensus),
                            ("stock_planner", supply_risk), ("cost", cost_plan)]:
                yield json.dumps({"type": "step", "key": key, "state": "running", "text": "working"}) + "\n"
                fn(run_id)
                yield json.dumps({"type": "step", "key": key, "state": "done", "text": "finished", "via": "mcp"}) + "\n"
            yield json.dumps({"type": "step", "key": "workbook", "state": "done", "text": "Workbook ready"}) + "\n"
            yield json.dumps({"type": "done", "run_id": run_id, "workbook": True,
                              "ai_calls": {"pipeline": 0, "narrative": 0},
                              "changes": {"headline": "First plan: nothing to compare yet."}}) + "\n"
        return gen()

    monkeypatch.setattr(U, "full_run_lines", fake)
    monkeypatch.setenv("RATE_LIMITS", "off")


def _session(client, user="tester"):
    r = client.post("/askai/create_session", json={"user_id": user})
    assert r.status_code == 200
    return r.json()["data"]["session"]["id"]


def _ask(client, sid, message, user="tester", **extra):
    r = client.post("/askai/query", json={"user_id": user, "session_id": sid, "message": message, **extra})
    assert r.status_code == 200, r.text
    return r.json()["data"]["ai_responses"]


def _stream(client, sid, message, user="tester"):
    with client.stream("POST", "/askai/query/stream",
                       json={"user_id": user, "session_id": sid, "message": message}) as r:
        assert r.status_code == 200
        events = [json.loads(line[6:]) for line in r.iter_lines() if line.startswith("data: ")]
    assert events[-1]["type"] == "complete"
    return [e["content"] for e in events if e["type"] == "ai_response"]


def test_greeting_says_what_it_is_and_what_to_upload(client):
    sid = _session(client)
    [r] = _ask(client, sid, "Hi")
    assert r["metadata"]["kind"] == "intro"
    assert "Stock Forecast Agent" in r["text"] and "product master" in r["text"] and "build plan" in r["text"]


def test_no_plan_yet_guides_instead_of_answering(client):
    sid = _session(client)
    [r] = _ask(client, sid, "Which products may run out?")
    assert r["metadata"]["kind"] == "needs_files" and "build plan" in r["text"]
    [r] = _ask(client, sid, "build plan")
    assert r["metadata"]["kind"] == "needs_files"


def test_upload_build_summary_dashboard_and_files(client):
    sid = _session(client)
    files = [("files", (p.name, p.read_bytes())) for p in DEMO_INPUTS]
    files.append(("files", ("product master.xlsx", DEMO_MASTER.read_bytes())))
    up = client.post(f"/askai/upload/tester/{sid}", files=files)
    assert up.status_code == 200, up.text
    d = up.json()["data"]
    assert len(d["uploaded"]) == len(DEMO_INPUTS) + 1 and not d["problems"]
    assert [u for u in d["uploads"] if u["role"] == "master"]
    assert "build plan" in d["ai_responses"][0]["text"]

    arts = client.get(f"/askai/list_artifacts/tester/{sid}").json()["data"]["artifacts"]
    assert any(a["filename"] == "uploads/product master.xlsx" for a in arts)

    replies = _stream(client, sid, "build plan")
    steps = [r["metadata"] for r in replies if r["metadata"]["kind"] == "step"]
    assert [s["step"] for s in steps if s["state"] == "done"] == ["data_steward", "forecaster", "stock_planner", "cost", "workbook"]
    assert all(s["total"] == 5 for s in steps)
    summary = replies[-1]
    assert summary["metadata"]["kind"] == "summary"
    run_id = summary["metadata"]["run_id"]
    assert summary["metadata"]["dashboard_url"].endswith(f"/dashboard/{run_id}")
    assert "plan_summary.pdf" in summary["text"] and "units" in summary["text"]

    s = client.get(f"/askai/get_session/tester/{sid}").json()
    assert s["state"]["run_id"] == run_id and s["state"]["uploads"] == []
    assert s["events"][-1]["content"]["parts"][0]["text"] == summary["text"]

    data = client.get(f"/askai/list_artifacts/tester/{sid}").json()["data"]
    names = {a["filename"] for a in data["artifacts"]}
    assert {"plan_summary.pdf", "consolidated_data.csv"} <= names
    assert data["links"][0]["url"].endswith(f"/dashboard/{run_id}")
    csv = client.get(f"/askai/get_artifact/tester/{sid}/consolidated_data.csv")
    assert csv.status_code == 200 and b"Region" in csv.content[:500]

    [r] = _ask(client, sid, "open the dashboard")
    assert r["metadata"]["kind"] == "dashboard" and run_id in r["metadata"]["dashboard_url"]
    [r] = _ask(client, sid, "give me the files")
    assert r["metadata"]["kind"] == "files"

    page = client.get(f"/dashboard/{run_id}", follow_redirects=False)
    assert page.status_code == 302 and f"run={run_id}" in page.headers["location"] and "solo=1" in page.headers["location"]


def test_files_can_ride_on_a_query(client):
    sid = _session(client)
    att = [{"filename": p.name, "content_base64": base64.b64encode(p.read_bytes()).decode()} for p in DEMO_INPUTS[:2]]
    att.append({"filename": "notes.docx", "content_base64": base64.b64encode(b"x").decode()})
    [r] = _ask(client, sid, "", files=att)
    assert r["metadata"]["kind"] == "upload"
    assert len(r["metadata"]["uploaded"]) == 2 and len(r["metadata"]["problems"]) == 1
    assert client.delete(f"/askai/delete_upload/tester/{sid}/{DEMO_INPUTS[0].name}").status_code == 200
    [r] = _ask(client, sid, "clear the uploads")
    assert client.get(f"/askai/get_session/tester/{sid}").json()["state"]["uploads"] == []


def test_bad_requests(client):
    sid = _session(client)
    assert client.post("/askai/query", json={"user_id": "tester", "session_id": sid, "message": " "}).status_code == 422
    assert client.post("/askai/query", json={"user_id": "tester", "session_id": "nope", "message": "hi"}).status_code == 404
    assert client.get("/dashboard/doesnotexist").status_code == 404
    assert client.delete(f"/askai/delete_session/tester/{sid}").status_code == 200
