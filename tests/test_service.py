"""Service guards: rate limits (ui/guards.py), ID tokens (shared/auth.py), the HTTP API for
what-if / diff / quality, and a static check that no module has an undefined name (pyflakes;
from the Stock POC's tests/test_static.py)."""
import ast
from pathlib import Path

import pytest

from shared import auth
from tests.conftest import ROOT
from ui import guards


def test_limiter_per_caller_and_service(monkeypatch):
    monkeypatch.setenv("RATE_LIMITS", "on")
    lim = guards.Limiter("run")
    lim.per_caller, lim.per_service = 2, 3
    assert lim.check("a") == 0 and lim.check("a") == 0
    assert lim.check("a") > 0                       # third from the same caller: refused
    assert lim.check("b") == 0                      # another caller still allowed
    assert lim.check("c") > 0                       # service-wide ceiling (3) reached
    monkeypatch.setenv("RATE_LIMITS", "off")
    assert lim.check("a") == 0


def test_limits_from_env(monkeypatch):
    monkeypatch.setenv("RATE_ASK", "3,9")
    assert guards._limits("ask") == (3, 9)
    monkeypatch.setenv("RATE_ASK", "nonsense")
    assert guards._limits("ask") == guards.DEFAULTS["ask"]


def test_no_id_token_for_http_or_when_off(monkeypatch):
    assert auth.id_token_for("http://localhost:8001/mcp") is None
    monkeypatch.setenv("AGENT_AUTH", "off")
    assert auth.id_token_for("https://adk-forecaster-x.a.run.app/mcp") is None
    assert auth.audience("https://adk-cost-x.a.run.app/mcp?x=1") == "https://adk-cost-x.a.run.app"


# ----------------------------------------------------------------------------- HTTP API

@pytest.fixture(scope="module")
def client():
    from fastapi.testclient import TestClient
    from ui.app import app
    return TestClient(app)


def test_api_whatif(client, demo_run):
    r = client.post("/api/whatif", json={"run_id": demo_run, "demand_scale": 1.1})
    assert r.status_code == 200 and r.json()["delta"]["units"] > 0
    assert client.post("/api/whatif", json={"run_id": demo_run, "service_level": 2}).status_code == 400
    assert client.post("/api/whatif", json={"run_id": "nope"}).status_code == 404


def test_api_whatif_rate_limited(client, demo_run, monkeypatch):
    monkeypatch.setenv("RATE_LIMITS", "on")
    monkeypatch.setattr(guards.WHATIF, "per_caller", 0)
    r = client.post("/api/whatif", json={"run_id": demo_run})
    assert r.status_code == 429 and "Retry-After" in r.headers


def test_api_diff_and_quality(client, demo_run):
    d = client.get(f"/api/diff?run_id={demo_run}&base={demo_run}").json()
    assert d["total_items"] == 0
    q = client.get(f"/api/quality?run_id={demo_run}").json()
    assert q["errors"] == 0 and q["rows_loaded"] > 0 and len(q["files"]) == 6


def test_api_dashboard_has_policy(client, demo_run):
    d = client.get(f"/api/dashboard?run_id={demo_run}").json()
    assert d["policy"]["rows"] and d["policy"]["settings"]["service_level"] == pytest.approx(0.95)
    assert "tf50" in d["facts"]["cols"]


# ----------------------------------------------------------------------------- static check

def _py_files():
    out = []
    for base in ("engine", "shared", "agents", "ui"):
        out += [p for p in (ROOT / base).rglob("*.py") if "__pycache__" not in p.parts]
    return sorted(out + [ROOT / "serve.py"])


@pytest.mark.parametrize("path", _py_files(), ids=lambda p: str(p.relative_to(ROOT)).replace("\\", "/"))
def test_no_undefined_names(path: Path):
    from pyflakes import checker, messages
    bad = (messages.UndefinedName, messages.UndefinedLocal, messages.UndefinedExport, messages.RedefinedWhileUnused,
           messages.DuplicateArgument, messages.ReturnOutsideFunction, messages.YieldOutsideFunction,
           messages.IsLiteral, messages.StringDotFormatMissingArgument, messages.PercentFormatMissingArgument)
    tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
    found = [m for m in checker.Checker(tree, filename=str(path)).messages if isinstance(m, bad)]
    assert not found, "\n".join(str(m) for m in found)


def test_assistant_tools_have_valid_declarations():
    """ADK builds a Gemini function declaration from each tool's signature; a bad default
    (e.g. int 0 for a float) only fails when the Assistant is first asked something."""
    from google.adk.tools import FunctionTool
    from google.genai import types
    from agents.analyst.agent import root_agent
    assert root_agent.tools
    for fn in root_agent.tools:
        decl = FunctionTool(fn)._get_declaration()
        assert decl.name == fn.__name__ and isinstance(decl, types.FunctionDeclaration)
