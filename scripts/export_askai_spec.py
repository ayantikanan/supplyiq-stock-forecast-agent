"""Write the machine-readable API description for the AskAI UI team from the code itself:

    docs/askai_openapi.json               OpenAPI 3, the AskAI endpoints only
    docs/askai_postman_collection.json    Postman collection: set the variables, run top to bottom

    .venv/Scripts/python.exe scripts/export_askai_spec.py

Run it after changing an endpoint in ui/askai.py; tests/test_askai_spec.py fails when it was forgotten.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
OPENAPI = ROOT / "docs" / "askai_openapi.json"
POSTMAN = ROOT / "docs" / "askai_postman_collection.json"


def _req(name: str, method: str, path: str, body: dict | None = None, form: list | None = None, save: list[str] | None = None,
         note: str = "", auth: bool = True) -> dict:
    r: dict = {"method": method, "url": "{{base_url}}" + path, "description": note,
               "header": [{"key": "X-API-Key", "value": "{{api_key}}"}, {"key": "X-User-Token", "value": "{{user_token}}"}] if auth else []}
    if body is not None:
        r["header"].append({"key": "Content-Type", "value": "application/json"})
        r["body"] = {"mode": "raw", "raw": json.dumps(body, indent=2)}
    if form:
        r["body"] = {"mode": "formdata", "formdata": form}
    item: dict = {"name": name, "request": r}
    if save:
        item["event"] = [{"listen": "test", "script": {"type": "text/javascript", "exec": save}}]
    return item


def postman() -> dict:
    ids = {"user_id": "{{user_id}}", "session_id": "{{session_id}}"}
    us = "{{user_id}}/{{session_id}}"
    say = lambda name, msg, note="": _req(name, "POST", "/query", {**ids, "message": msg}, note=note)      # noqa: E731
    return {
        "info": {"name": "Stock Forecasting Agent (AskAI)", "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json",
                 "description": "Set base_url, api_key and user_id (and user_token when the service checks it), then run from top to bottom. See docs/ASKAI_INTEGRATION.md."},
        "variable": [{"key": "base_url", "value": "http://localhost:8080/askai"}, {"key": "api_key", "value": ""}, {"key": "user_token", "value": ""},
                     {"key": "user_id", "value": "john.smith@example.com"}, {"key": "session_id", "value": ""}],
        "item": [
            _req("1. Health", "GET", "/health"),
            _req("2. About the agent", "GET", "/"),
            _req("3. Start a chat", "POST", "/create_session", {"user_id": "{{user_id}}"},
                 save=["pm.collectionVariables.set('session_id', pm.response.json().data.session.id);"], note="Saves session_id for the next calls."),
            say("4. Greeting", "Hi"),
            _req("5. Upload files", "POST", f"/upload/{us}", form=[{"key": "files", "type": "file", "src": []}],
                 note="Choose the files in data/demo_uploads/A_all_regions_mixed_formats."),
            _req("6. Build the plan (stream)", "POST", "/query/stream", {**ids, "message": "build plan"}, note="Server-Sent Events, one to two minutes."),
            say("7. Ask a question", "Which products may run out?"),
            say("8. Get the dashboard link", "open the dashboard"),
            say("9. Get the summary in Excel", "give me the summary in excel"),
            _req("10. Read the chat", "GET", f"/get_session/{us}"),
            _req("11. List the user's chats", "GET", "/list_sessions/{{user_id}}"),
            _req("12. List the chat's files", "GET", f"/list_artifacts/{us}"),
            _req("13. Download a file (server side)", "GET", f"/get_artifact/{us}/plan_summary.pdf"),
            _req("14. Remove an upload", "DELETE", f"/delete_upload/{us}/LATAM plan.ods", note="Only while the file waits for a build."),
            _req("15. Delete the chat", "DELETE", f"/delete_session/{us}"),
        ]}


def render() -> dict[Path, str]:
    os.environ.setdefault("BQ_DATASET", "")
    from ui.app import app  # noqa: F401 - registers everything the router needs
    from ui.askai import spec
    return {p: json.dumps(d, indent=2, ensure_ascii=False) + "\n" for p, d in ((OPENAPI, spec()), (POSTMAN, postman()))}


if __name__ == "__main__":
    for path, text in render().items():
        path.write_text(text, encoding="utf-8", newline="\n")
        print("wrote", path.relative_to(ROOT))
