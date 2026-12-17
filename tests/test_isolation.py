"""Who can see what: users are kept apart, plans belong to their builder, and a chat's history is kept."""
import json
import time
from types import SimpleNamespace

import jwt
import pytest

from tests.conftest import DEMO_INPUTS, DEMO_MASTER
from tests.test_askai import U1, _ask, _get, _path, _session, _stream, _upload, analyst_model, built, client, offline_run  # noqa: F401

BOB = "bob@company.com"
SECRET = "s" * 64


def _token(sub=U1, aud="stock-forecasting-agent", ttl=300, secret=SECRET, **claims):
    return jwt.encode({"sub": sub, "aud": aud, "exp": time.time() + ttl, **claims}, secret, algorithm="HS256")


# ------------------------------------------------------------------ users

def test_another_user_cannot_open_the_chat(client, built):
    sid = built[0]
    for path in (f"get_session/{BOB}/{sid}", f"list_artifacts/{BOB}/{sid}", f"get_artifact/{BOB}/{sid}/consolidated_data.csv"):
        assert client.get(f"/askai/{path}").status_code == 404, path
    assert client.post("/askai/query", json={"user_id": BOB, "session_id": sid, "message": "hi"}).status_code == 404
    assert client.post(f"/askai/upload/{BOB}/{sid}", files=[("files", ("a.csv", b"x"))]).status_code == 404
    assert client.delete(f"/askai/delete_session/{BOB}/{sid}").status_code == 404
    assert client.get(f"/askai/list_sessions/{BOB}-new").json()["data"]["sessions"]["sessions"] == []


def test_latest_plan_is_the_users_own(client, built, monkeypatch):
    from ui import app as U
    run_id = built[1][-1]["metadata"]["run_id"]
    monkeypatch.setattr(U, "LAST_RUN_ID", run_id)
    sid = _session(client, BOB)
    [r] = _ask(client, sid, "use the latest plan", BOB)
    assert r["metadata"]["kind"] == "needs_files" and run_id not in json.dumps(r)
    assert _get(client, sid, BOB)["state"]["run_id"] is None


def test_own_latest_plan_continues_in_a_new_chat(client):
    user = "carol@company.com"
    first = _session(client, user)
    _upload(client, first, [DEMO_INPUTS[0], DEMO_MASTER], user)
    run_id = _stream(client, first, "build plan", user)[-1]["metadata"]["run_id"]
    from shared import run_store as S
    assert S.read_json(run_id, "owner.json")["user_id"] == user
    sid = _session(client, user)
    [r] = _ask(client, sid, "use the latest plan", user)
    assert r["metadata"]["run_id"] == run_id
    assert client.get(_path(r["metadata"]["attachments"][0]["url"])).status_code == 200
    assert "?t=" in _get(client, sid, user)["events"][-1]["metadata"]["dashboard_url"]


def test_a_plan_attached_by_an_older_version_is_dropped(client, built):
    """Before, "use the latest plan" could attach anyone's plan; such a chat must not keep it."""
    from shared import session_store as store
    run_id = built[1][-1]["metadata"]["run_id"]
    sid = _session(client, BOB)
    store.update("supplyiq", BOB, sid, lambda s: s["state"].update(run_id=run_id, plans=[run_id]))
    assert _get(client, sid, BOB)["state"]["run_id"] is None
    assert client.get(f"/askai/get_artifact/{BOB}/{sid}/consolidated_data.csv").status_code == 404
    assert _ask(client, sid, "give me the files", BOB)[-1]["metadata"]["kind"] == "needs_files"


def test_other_users_uploads_are_not_used(client, monkeypatch):
    from shared import bq_data
    other = DEMO_INPUTS[1].read_bytes()
    monkeypatch.setattr(bq_data, "current_inputs", lambda: ([("region_Elsewhere.xlsx", other)], b"pm"))
    monkeypatch.delenv("SHARED_DATA", raising=False)
    sid = _session(client, BOB)
    [r] = _ask(client, sid, "build plan from stored data", BOB)
    assert r["metadata"]["kind"] == "needs_files" and "not switched on" in r["text"]
    _upload(client, sid, [DEMO_INPUTS[0]], BOB)
    m = _stream(client, sid, "build plan", BOB)[-1]["metadata"]
    assert m["kind"] == "summary" and set(m["sources"]["regions"].values()) == {"upload"} and m["sources"]["master"] is None


# ------------------------------------------------------------------ the user token

def test_user_token(client, built, monkeypatch):
    monkeypatch.setenv("ASKAI_USER_TOKEN_SECRET", SECRET)
    sid = built[0]
    get = lambda t, user=U1: client.get(f"/askai/get_session/{user}/{sid}", headers={"X-User-Token": t} if t else {}).status_code   # noqa: E731
    assert get(_token()) == 200
    assert get("") == get("x.y.z") == get(_token(secret="t" * 64)) == get(_token(ttl=-120)) == get(_token(ttl=86400)) == 401
    assert get(_token(aud="another-agent")) == 401
    assert get(jwt.encode({"sub": U1, "aud": "stock-forecasting-agent", "exp": time.time() + 60}, "", algorithm="none")) == 401
    assert get(_token(sub=BOB)) == 403                                # a real user asking for someone else's chat
    ask = lambda t, user: client.post("/askai/query", json={"user_id": user, "session_id": sid, "message": "Hi"},      # noqa: E731
                                      headers={"X-User-Token": t}).status_code
    assert ask(_token(), U1) == 200 and ask(_token(sub=BOB), U1) == 403
    assert client.post("/askai/create_session", json={"user_id": U1}).status_code == 401
    assert client.get("/askai/health").status_code == 200 and client.get("/askai/").status_code == 200


def test_every_user_route_checks_the_token(client, monkeypatch):
    from ui.askai import router
    monkeypatch.setenv("ASKAI_USER_TOKEN_SECRET", SECRET)
    for route in router.routes:
        if route.path in ("/", "/health", "/openapi.json"):
            continue
        for method in route.methods:
            path = "/askai" + route.path.replace(":path", "").format(user_id=U1, session_id="s", filename="f")
            kw = {"files": [("files", ("a.csv", b"x"))]} if "upload/" in path and method == "POST" else \
                {"json": {"user_id": U1, "session_id": "s", "message": "hi"}} if method == "POST" else {}
            assert client.request(method, path, **kw).status_code == 401, (method, path)


def test_no_key_on_cloud_run_means_closed(client, monkeypatch):
    monkeypatch.delenv("ASKAI_API_KEY", raising=False)
    monkeypatch.setenv("K_SERVICE", "adk-orchestrator")
    assert client.get(f"/askai/list_sessions/{U1}").status_code == 503


# ------------------------------------------------------------------ plans

def test_dashboard_token_never_opens_the_newest_plan(client, built, demo_run, monkeypatch):
    from shared import links
    from ui import app as U
    mine = built[1][-1]["metadata"]["run_id"]
    monkeypatch.setenv("CLASSIC_UI", "off")
    monkeypatch.setattr(U, "LAST_RUN_ID", demo_run)                   # somebody else's newest plan
    t = links.sign("plan", mine)
    assert client.get(f"/api/dashboard?run={mine}&t={t}").status_code == 404
    assert client.post(f"/api/whatif?run={mine}&t={t}", json={"run_id": demo_run}).status_code == 404
    assert client.get(f"/?run_id={mine}&run={demo_run}&t={t}").status_code == 403
    assert client.get(f"/api/dashboard?run_id={mine}&t={t}").status_code == 200


def test_lookups_stay_on_the_chats_plan(client, built, demo_run):
    from agents.analyst.agent import only_this_plan
    mine = built[1][-1]["metadata"]["run_id"]
    ctx = SimpleNamespace(state={"run_id": mine, "plans": [mine]})
    args = {"run_id": demo_run}
    assert only_this_plan(SimpleNamespace(name="query_planning_data"), args, ctx) is None and args["run_id"] == mine
    out = only_this_plan(SimpleNamespace(name="compare_plans"), {"run_id": mine, "previous_run_id": demo_run}, ctx)
    assert "first plan" in out["result"]
    args = {"run_id": mine, "previous_run_id": demo_run}
    ctx.state["plans"] = [demo_run, mine]
    assert only_this_plan(SimpleNamespace(name="compare_plans"), args, ctx) is None and args["previous_run_id"] == demo_run


def test_a_question_naming_another_plan_reads_the_chats_plan(client, built, demo_run, analyst_model, monkeypatch):
    """Through the real agent and tools: the model is talked into another run id."""
    from google.adk.models import BaseLlm, LlmResponse
    from google.genai import types
    from agents.analyst.agent import root_agent
    from shared import reports
    seen = []
    monkeypatch.setattr(reports, "query_demand_supply", lambda run_id, *a: seen.append(run_id) or "rows")

    class Talked(BaseLlm):
        async def generate_content_async(self, llm_request, stream=False):
            done = any(p.function_response for c in llm_request.contents for p in c.parts or [])
            part = types.Part(text="Done.") if done else types.Part(
                function_call=types.FunctionCall(name="query_demand_supply", args={"run_id": demo_run}))
            yield LlmResponse(content=types.Content(role="model", parts=[part]))
    monkeypatch.setattr(root_agent, "model", Talked(model="talked"))
    _ask(client, built[0], f"Which region is largest in run {demo_run}?")
    assert seen == [built[1][-1]["metadata"]["run_id"]]


# ------------------------------------------------------------------ session history

def test_history_is_complete_and_in_order(client):
    user = "dora@company.com"
    a, b = _session(client, user), _session(client, user)
    for i in range(8):
        _ask(client, a, f"Hi {'!' * i}", user)
    _ask(client, b, "What should I upload?", user)
    ev = _get(client, a, user)["events"]
    assert [e["author"] == "user" for e in ev] == [True, False] * 8
    assert [e["timestamp"] for e in ev] == sorted(e["timestamp"] for e in ev) and len({e["id"] for e in ev}) == 16
    assert len(_get(client, b, user)["events"]) == 2                  # the chats don't mix
    rows = client.get(f"/askai/list_sessions/{user}").json()["data"]["sessions"]["sessions"]
    assert [r["id"] for r in rows] == [b, a] and rows[0]["title"] == "What should I upload?"


def test_an_upload_comes_before_its_reply_in_time_too(client, monkeypatch):
    """A UI may sort a chat by time. A clock that ticks on every look: a laptop's own is too coarse to tell."""
    from itertools import count
    from shared import session_store as store
    sid, ticks = _session(client), count(time.time())
    monkeypatch.setattr(store, "time", SimpleNamespace(time=lambda: next(ticks), sleep=time.sleep))
    _upload(client, sid, [DEMO_INPUTS[0]])
    a, b = _get(client, sid)["events"]
    assert (a["author"], b["metadata"]["kind"]) == ("user", "upload") and a["timestamp"] < b["timestamp"]


def test_model_gets_the_recent_chat_and_old_plans_are_marked():
    from ui import askai
    ev = lambda who, text, **m: {"id": text, "author": who, "content": {"parts": [{"text": text}]}, "metadata": m}      # noqa: E731
    chat = [ev("user", "q0"), ev("bot", "Europe 100", run_id="old"), ev("user", "q1"), ev("bot", "Europe 200", run_id="new")]
    h = askai._history({"state": {"run_id": "new"}, "events": chat}).splitlines()
    assert h[0] == "User: q0" and "EARLIER plan" in h[1] and h[3] == "Assistant: Europe 200"
    long = [ev("user", f"m{i} " + "x" * 3000) for i in range(40)]
    h = askai._history({"state": {}, "events": long})
    assert len(h) <= askai.HISTORY_CHARS + 100 and "m39 " in h and "m0 " not in h
    assert h.index("m38 ") < h.index("m39 ")


def test_one_bad_chat_does_not_hide_the_others(client):
    from shared import session_store as store
    user = "erin@company.com"
    sid = _session(client, user)
    store._local("supplyiq", user, "broken").write_text("{", encoding="utf-8")
    assert [s["id"] for s in store.list_for("supplyiq", user)] == [sid]


def test_cloud_storage_list_survives_a_chat_deleted_meanwhile(monkeypatch):
    from shared import run_store as S
    from shared import session_store as store

    class Blob:
        def __init__(self, name, body):
            self.name, self.body = "_sessions/supplyiq/u/" + name, body

        def download_as_text(self):
            if self.body is None:
                raise RuntimeError("404 gone")
            return self.body
    blobs = [Blob(f"{i}.json", json.dumps({"id": str(i), "lastUpdateTime": i, "events": [1]})) for i in range(30)]
    blobs += [Blob("gone.json", None), Blob("3_files/data.json", "not a chat")]
    monkeypatch.setattr(S, "_IS_GCS", True)
    monkeypatch.setattr(S, "_gcs_split", lambda: ("b", ""))
    monkeypatch.setattr(S, "_bucket", lambda: SimpleNamespace(list_blobs=lambda prefix: blobs))
    out = store.list_for("supplyiq", "u")
    assert [s["id"] for s in out] == [str(i) for i in reversed(range(30))] and out[0]["events"] == []


# ------------------------------------------------------------------ deployment

def test_the_home_page_gives_the_key_only_in_a_demo(client, monkeypatch):
    monkeypatch.setenv("ASKAI_API_KEY", "the-key")
    monkeypatch.setenv("HOME_PAGE", "askai-demo")
    monkeypatch.setenv("CLASSIC_UI", "off")
    monkeypatch.delenv("ASKAI_DEMO", raising=False)
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 404 and "the-key" not in str(r.headers)
    monkeypatch.setenv("ASKAI_DEMO", "on")
    assert "the-key" in client.get("/", follow_redirects=False).headers["location"]
