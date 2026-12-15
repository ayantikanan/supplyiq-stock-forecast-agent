"""Signed, expiring links for things a chat reply opens in a new browser tab (the dashboard, a
file download, the upload page). A new tab cannot send an API key, so the link itself proves
it came from the agent.

    token = "<expiry epoch>.<HMAC-SHA256 of kind|id|expiry>"      as ?t=<token>

    kind "plan"     id = run_id                  the plan's dashboard and its files
    kind "upload"   id = user_id/session_id      adding files to one chat

Settings: LINK_SECRET (one value for every instance; on Cloud Run from Secret Manager) and
LINK_TTL_DAYS (default 7).

A chat is stored with placeholders (askai-link://...) instead of real links, and the links are
signed when the chat is read (render), so a chat opened months later still has working links.
Only the chat's own plans and its own upload page are ever signed.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import time
from datetime import datetime, timezone
from urllib.parse import quote

from shared.cloud_log import get_logger

log = get_logger("supplyiq.links")

_SCHEME = "askai-link://"
EXPIRES = _SCHEME + "expires"
UPLOAD = _SCHEME + "upload"
_PLACEHOLDER = re.compile(r"askai-link://(?:(dashboard)/([A-Za-z0-9_-]{1,40})|(file)/([A-Za-z0-9_-]{1,40})/([A-Za-z0-9._-]+)"
                          r"|(template)/([A-Za-z0-9._-]+)|(upload)|(expires))")
_fallback: str | None = None


def _secret() -> bytes:
    global _fallback
    s = os.environ.get("LINK_SECRET", "").strip()
    if s:
        return s.encode()
    if _fallback is None:
        if os.environ.get("K_SERVICE"):          # Cloud Run: never a guessable default
            log.error("LINK_SECRET is not set: links stop working when this instance stops. Set it from Secret Manager.")
            _fallback = secrets.token_hex(32)
        else:
            _fallback = "local-development-only"
    return _fallback.encode()


def ttl_seconds() -> int:
    try:
        return max(60, int(float(os.environ.get("LINK_TTL_DAYS", "7")) * 86400))
    except ValueError:
        return 7 * 86400


def _sig(kind: str, ident: str, exp: int) -> str:
    return hmac.new(_secret(), f"{kind}|{ident}|{exp}".encode(), hashlib.sha256).hexdigest()[:40]


def sign(kind: str, ident: str, ttl: int | None = None) -> str:
    exp = int(time.time()) + (ttl_seconds() if ttl is None else ttl)
    return f"{exp}.{_sig(kind, ident, exp)}"


def verify(kind: str, ident: str, token: str | None) -> bool:
    m = re.fullmatch(r"(\d{1,12})\.([0-9a-f]{40})", token or "")
    if not m or int(m.group(1)) < time.time():
        return False
    return hmac.compare_digest(m.group(2), _sig(kind, ident, int(m.group(1))))


# --------------------------------------------------------------------------- #
# Placeholders
# --------------------------------------------------------------------------- #
def dashboard(run_id: str) -> str:
    return f"{_SCHEME}dashboard/{run_id}"


def file(run_id: str, name: str) -> str:
    return f"{_SCHEME}file/{run_id}/{name}"


def template(name: str) -> str:
    return f"{_SCHEME}template/{name}"


def render(obj, base: str, user_id: str, session_id: str, plans: list[str]):
    """`obj` (text, dict or list) with every placeholder replaced by a signed link."""
    exp = int(time.time()) + ttl_seconds()
    tok = lambda kind, ident: f"{exp}.{_sig(kind, ident, exp)}"       # noqa: E731

    def one(m: re.Match) -> str:
        if m.group(1):
            rid = m.group(2)
            return f"{base}/dashboard/{rid}?t={tok('plan', rid)}" if rid in plans else f"{base}/dashboard/{rid}"
        if m.group(3):
            rid, name = m.group(4), m.group(5)
            return f"{base}/askai/files/{rid}/{quote(name)}" + (f"?t={tok('plan', rid)}" if rid in plans else "")
        if m.group(6):
            return f"{base}/askai/templates/{quote(m.group(7))}"
        if m.group(8):
            return (f"{base}/askai/upload_page/{quote(user_id)}/{session_id}"
                    f"?t={tok('upload', user_id + '/' + session_id)}")
        return datetime.fromtimestamp(exp, timezone.utc).isoformat(timespec="seconds")

    if isinstance(obj, str):
        return _PLACEHOLDER.sub(one, obj) if _SCHEME in obj else obj
    if isinstance(obj, dict):
        return {k: render(v, base, user_id, session_id, plans) for k, v in obj.items()}
    if isinstance(obj, list):
        return [render(v, base, user_id, session_id, plans) for v in obj]
    return obj


def plain(text: str) -> str:
    """The text without links (for the model's context): [label](askai-link://...) -> label."""
    text = re.sub(r"\[([^\]]*)\]\(askai-link://[^)]*\)", r"\1", text)
    return _PLACEHOLDER.sub("", text)
