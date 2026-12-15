"""Service-to-service identity: Google-signed ID tokens on calls from the orchestrator to the
agents, so the agent services can be private (Cloud Run IAM: only the orchestrator's service
account holds roles/run.invoker on them).

Ported in spirit from the Stock POC (github.com/SathvikJasti/stock-forecasting-poc, branch
v2-workspaces-dashboard, shared/auth.py: id_token_for). The token's audience is the agent's
origin (https://adk-forecaster-....run.app). On Cloud Run the token comes from the metadata
server; on a laptop calling http://localhost there is no token and none is needed.

Attaching a token to a public service is harmless, so this is always on for https URLs;
AGENT_AUTH=off turns it off.

    httpx.AsyncClient(auth=IdTokenAuth())     # A2A client, /agents check
    streamablehttp_client(url, auth=IdTokenAuth())   # MCP pipeline
"""
from __future__ import annotations

import os
import threading
import time
from urllib.parse import urlsplit

import httpx

from shared.cloud_log import get_logger

log = get_logger("auth")
TOKEN_TTL = 45 * 60                # Google ID tokens live 60 min; refresh well before
_cache: dict[str, tuple[float, str]] = {}
_lock = threading.Lock()
_failed: set[str] = set()


def _enabled() -> bool:
    return os.environ.get("AGENT_AUTH", "on").lower() not in ("off", "0", "false")


def audience(url: str) -> str:
    u = urlsplit(url)
    return f"{u.scheme}://{u.netloc}"


def id_token_for(url: str) -> str | None:
    """A Google ID token for `url`'s origin, cached; None for http:// or when none can be
    made (no metadata server / no service-account credentials)."""
    if not _enabled() or not url.startswith("https://"):
        return None
    aud = audience(url)
    now = time.time()
    with _lock:
        hit = _cache.get(aud)
        if hit and hit[0] > now:
            return hit[1]
        if aud in _failed:
            return None
    try:
        import google.auth.transport.requests
        import google.oauth2.id_token
        tok = google.oauth2.id_token.fetch_id_token(google.auth.transport.requests.Request(), aud)
    except Exception as exc:  # noqa: BLE001 - e.g. user credentials on a laptop
        with _lock:
            if aud not in _failed:
                log.warning("auth: no ID token for %s (%s): calling without one", aud, type(exc).__name__)
            _failed.add(aud)
        return None
    with _lock:
        _cache[aud] = (now + TOKEN_TTL, tok)
    return tok


class IdTokenAuth(httpx.Auth):
    """httpx auth: adds `Authorization: Bearer <ID token>` for the request's origin."""

    def auth_flow(self, request: httpx.Request):
        if "authorization" not in request.headers:
            tok = id_token_for(str(request.url))
            if tok:
                request.headers["Authorization"] = f"Bearer {tok}"
        yield request
