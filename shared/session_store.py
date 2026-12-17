"""Chat sessions for outside chat apps (the AskAI gateway, ui/askai.py), kept in the run-store:
Cloud Storage on Cloud Run, a local folder on a laptop.

Sessions are NOT kept in memory, because Cloud Run may answer create_session and the next
query from different instances. Each session is one JSON file:

    <RUN_STORE>/_sessions/<app>/<user_id>/<session_id>.json

in the shape of an ADK session (camelCase, as ADK's session.model_dump(by_alias=True) writes it),
which is what AskAI already reads from its other agents:

    {"id", "appName", "userId", "state": {...}, "events": [...], "lastUpdateTime": <epoch seconds>}

Each event: {"id", "invocationId", "author", "timestamp", "content": {"role", "parts": [{"text"}]},
"metadata": {...}}. `metadata` (agent replies only) and the session's `title` are additions to ADK's shape.

Change a stored session only with update(): a build, an upload and a question can touch the same
chat at the same time, and update() re-reads and retries instead of overwriting the other change.
"""
from __future__ import annotations

import json
import random
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Callable
from pathlib import Path

from shared import run_store as S
from shared.cloud_log import get_logger

log = get_logger("supplyiq.sessions")

_ROOT = "_sessions"
_LOCK = threading.RLock()          # local folder: one process, so a lock is enough (reads too: no half-written file)
_SAFE = re.compile(r"^[A-Za-z0-9._@-]{1,128}$")


def valid_id(x: str) -> bool:
    """User and session ids become path parts: letters, digits and . _ @ - only."""
    return bool(_SAFE.match(x or "")) and ".." not in x


def _local(app: str, user_id: str, session_id: str = "") -> Path:
    d = Path(S.RUN_STORE) / _ROOT / app / user_id
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{session_id}.json" if session_id else d


def save(session: dict) -> dict:
    session["lastUpdateTime"] = time.time()
    body = json.dumps(session)
    app, user, sid = session["appName"], session["userId"], session["id"]
    if S._IS_GCS:
        S._blob(_ROOT, app, user, f"{sid}.json").upload_from_string(body, content_type="application/json")
    else:
        with _LOCK:
            _local(app, user, sid).write_text(body, encoding="utf-8")
    return session


_TRIES = 12


def update(app: str, user_id: str, session_id: str, change: Callable[[dict], None]) -> dict | None:
    """Apply `change` to the newest stored session and save it. On Cloud Storage the write only
    succeeds if nobody else wrote in between; otherwise the session is read again and `change`
    is applied again, so `change` must be safe to repeat. Returns the saved session, or None
    when it no longer exists (deleted meanwhile)."""
    if not (valid_id(user_id) and valid_id(session_id)):
        return None
    if not S._IS_GCS:
        with _LOCK:
            s = get(app, user_id, session_id)
            if s is None:
                return None
            change(s)
            return save(s)
    from google.api_core import exceptions as gx
    for i in range(_TRIES):
        blob = S._bucket().get_blob(S._blob(_ROOT, app, user_id, f"{session_id}.json").name)
        if blob is None:
            return None
        generation = blob.generation
        try:
            s = json.loads(blob.download_as_text(if_generation_match=generation))
            change(s)
            s["lastUpdateTime"] = time.time()
            blob.upload_from_string(json.dumps(s), content_type="application/json", if_generation_match=generation)
            return s
        except (gx.PreconditionFailed, gx.NotFound, gx.TooManyRequests):     # changed meanwhile, or written too often
            time.sleep(min(2.0, 0.15 * 2 ** i) * (0.5 + random.random() / 2))
    raise RuntimeError("the chat is being changed by too many requests at once")


def add_events(session: dict, *events: dict) -> None:
    """Append events once each (an update may be applied twice) and title the chat."""
    have = {e.get("id") for e in session["events"]}
    session["events"] += [e for e in events if e["id"] not in have]
    if not session.get("title"):
        first = next((e for e in session["events"] if e["author"] == "user"), None)
        if first:
            session["title"] = " ".join(first["content"]["parts"][0]["text"].split())[:80]


def create(app: str, user_id: str, state: dict | None = None) -> dict:
    return save({"id": uuid.uuid4().hex, "appName": app, "userId": user_id,
                 "state": dict(state or {}), "events": [], "lastUpdateTime": time.time()})


def get(app: str, user_id: str, session_id: str) -> dict | None:
    if not (valid_id(user_id) and valid_id(session_id)):
        return None
    if S._IS_GCS:
        blob = S._blob(_ROOT, app, user_id, f"{session_id}.json")
        return json.loads(blob.download_as_text()) if blob.exists() else None
    p = _local(app, user_id, session_id)
    with _LOCK:
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def delete(app: str, user_id: str, session_id: str) -> bool:
    if not (valid_id(user_id) and valid_id(session_id)):
        return False
    if S._IS_GCS:
        blob = S._blob(_ROOT, app, user_id, f"{session_id}.json")
        if not blob.exists():
            return False
        blob.delete()
        clear_files(app, user_id, session_id)
        return True
    p = _local(app, user_id, session_id)
    if not p.exists():
        return False
    p.unlink()
    clear_files(app, user_id, session_id)
    return True


# --------------------------------------------------------------------------- #
# Files a user uploads into a chat, kept next to the session until a plan is built:
#     <RUN_STORE>/_sessions/<app>/<user_id>/<session_id>_files/<name>
# --------------------------------------------------------------------------- #
_NAME = re.compile(r"[^A-Za-z0-9._ ()-]+")


def safe_name(name: str) -> str:
    """A file name that is safe as a path part (no folders, no odd characters)."""
    base = Path(str(name or "file").replace("\\", "/")).name
    return (_NAME.sub("_", base).strip(" .") or "file")[:120]


def _files_dir(app: str, user_id: str, session_id: str) -> Path:
    d = _local(app, user_id) / f"{session_id}_files"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _files_prefix(app: str, user_id: str, session_id: str) -> str:
    _, prefix = S._gcs_split()
    return "/".join(p for p in [prefix, _ROOT, app, user_id, f"{session_id}_files"] if p) + "/"


def save_file(app: str, user_id: str, session_id: str, name: str, data: bytes) -> str:
    name = safe_name(name)
    if S._IS_GCS:
        S._blob(_ROOT, app, user_id, f"{session_id}_files", name).upload_from_string(data)
    else:
        (_files_dir(app, user_id, session_id) / name).write_bytes(data)
    return name


def read_file(app: str, user_id: str, session_id: str, name: str) -> bytes | None:
    name = safe_name(name)
    if S._IS_GCS:
        blob = S._blob(_ROOT, app, user_id, f"{session_id}_files", name)
        return blob.download_as_bytes() if blob.exists() else None
    p = _files_dir(app, user_id, session_id) / name
    return p.read_bytes() if p.exists() else None


def delete_file(app: str, user_id: str, session_id: str, name: str) -> None:
    name = safe_name(name)
    if S._IS_GCS:
        blob = S._blob(_ROOT, app, user_id, f"{session_id}_files", name)
        if blob.exists():
            blob.delete()
    else:
        (_files_dir(app, user_id, session_id) / name).unlink(missing_ok=True)


def clear_files(app: str, user_id: str, session_id: str) -> None:
    """Best-effort: a file that can't be removed now (locked by a sync tool, say) is left behind."""
    try:
        if S._IS_GCS:
            for blob in S._bucket().list_blobs(prefix=_files_prefix(app, user_id, session_id)):
                blob.delete()
        else:
            d = _local(app, user_id) / f"{session_id}_files"
            if d.exists():
                for p in d.iterdir():
                    p.unlink(missing_ok=True)
                d.rmdir()
    except Exception:  # noqa: BLE001 - the session no longer lists them, which is what matters
        pass


def _load(name: str, read: Callable[[], str]) -> dict | None:
    """One stored chat, or None: a chat deleted meanwhile, or a damaged one, must not hide the others."""
    try:
        return json.loads(read())
    except Exception as exc:  # noqa: BLE001
        log.warning("chat %s left out of the list: %s", name, exc)
        return None


def list_for(app: str, user_id: str) -> list[dict]:
    """The user's sessions without their events (as ADK's list_sessions returns them), newest first."""
    if not valid_id(user_id):
        return []
    out = []
    if S._IS_GCS:
        _, prefix = S._gcs_split()
        key = "/".join(p for p in [prefix, _ROOT, app, user_id] if p) + "/"
        blobs = [b for b in S._bucket().list_blobs(prefix=key)
                 if b.name.endswith(".json") and "/" not in b.name[len(key):]]      # not an uploaded file in <session>_files/
        if blobs:
            with ThreadPoolExecutor(max_workers=min(16, len(blobs))) as pool:
                out = [s for s in pool.map(lambda b: _load(b.name, b.download_as_text), blobs) if s]
    else:
        with _LOCK:
            out = [s for p in _local(app, user_id).glob("*.json")
                   if (s := _load(p.name, lambda p=p: p.read_text(encoding="utf-8")))]
    for s in out:
        s["events"] = []
    return sorted(out, key=lambda s: s.get("lastUpdateTime") or 0, reverse=True)


def event(author: str, text: str, invocation_id: str, metadata: dict | None = None) -> dict:
    """One ADK-shaped event: the user's message (author "user") or an agent's reply."""
    return {"id": uuid.uuid4().hex[:8], "invocationId": invocation_id, "author": author, "timestamp": time.time(),
            "content": {"role": "user" if author == "user" else "model", "parts": [{"text": text}]},
            **({"metadata": metadata} if metadata else {})}
