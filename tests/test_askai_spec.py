"""What the UI team was given must match the code: the exported API files and the guide."""
import json

from scripts.export_askai_spec import OPENAPI, POSTMAN, render
from tests.conftest import ROOT

GUIDE = (ROOT / "docs" / "ASKAI_INTEGRATION.md").read_text(encoding="utf-8")


def test_exported_files_are_current():
    for path, text in render().items():
        assert json.loads(path.read_text(encoding="utf-8")) == json.loads(text), f"run scripts/export_askai_spec.py ({path.name})"


def test_spec_has_only_the_agent_api():
    paths = json.loads(OPENAPI.read_text(encoding="utf-8"))["paths"]
    assert all(p.startswith("/askai/") for p in paths) and "/askai/query/stream" in paths
    assert json.loads(POSTMAN.read_text(encoding="utf-8"))["item"]


def test_guide_covers_every_endpoint_and_reply_kind():
    import re
    for p in json.loads(OPENAPI.read_text(encoding="utf-8"))["paths"]:
        assert p.removeprefix("/askai") in GUIDE, p
    code = (ROOT / "ui" / "askai.py").read_text(encoding="utf-8")
    kinds = set(re.findall(r'"kind": "(\w+)"', code)) | set(re.findall(r'_plan_meta\("(\w+)"', code))
    missing = [k for k in kinds - {"plan"} if f"`{k}`" not in GUIDE]
    assert not missing, missing
