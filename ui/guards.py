"""Rate limits for the costly endpoints: full pipeline runs, Gemini questions and what-ifs.

Ported in spirit from the Stock POC (github.com/SathvikJasti/stock-forecasting-poc, branch
v2-workspaces-dashboard, services/orchestrator/guards.py): a sliding one-minute window per
caller and one for the whole service, answered with HTTP 429 + Retry-After. The caller is the
first address in X-Forwarded-For (Cloud Run's front end sets it), else the socket peer.

Limits are per instance (in memory): with N Cloud Run instances the service-wide ceiling is
N x the figure here, which is fine as a guard against a runaway client or a loop, not as a
billing control. Tune with env RATE_<NAME>="per_caller,per_service" (per minute), e.g.
RATE_RUN="6,30"; RATE_LIMITS=off turns every limit off (tests, load tests).

Use as a route dependency:  @app.post("/demo_stream", dependencies=[Depends(guards.RUN)])
"""
from __future__ import annotations

import os
import threading
import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request

WINDOW = 60.0
DEFAULTS = {"run": (6, 30), "ask": (20, 120), "whatif": (60, 300), "upload": (30, 200)}


def _limits(name: str) -> tuple[int, int]:
    raw = os.environ.get(f"RATE_{name.upper()}", "")
    try:
        a, b = (int(x) for x in raw.split(","))
        return a, b
    except ValueError:
        return DEFAULTS[name]


def caller(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


class Limiter:
    def __init__(self, name: str):
        self.name = name
        self.per_caller, self.per_service = _limits(name)
        self._hits: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def _take(self, key: str, limit: int, now: float) -> float:
        """Record a hit for `key`; 0 when allowed, else seconds until a slot frees."""
        q = self._hits[key]
        while q and now - q[0] >= WINDOW:
            q.popleft()
        if len(q) >= limit:
            return WINDOW - (now - q[0])
        q.append(now)
        return 0.0

    def check(self, who: str) -> float:
        if os.environ.get("RATE_LIMITS", "on").lower() in ("off", "0", "false"):
            return 0.0
        now = time.monotonic()
        with self._lock:
            # check the service-wide window first without recording, so one caller's refused
            # requests never use up everyone else's budget
            svc = self._hits["*"]
            while svc and now - svc[0] >= WINDOW:
                svc.popleft()
            if len(svc) >= self.per_service:
                return WINDOW - (now - svc[0])
            wait = self._take(who, self.per_caller, now)
            if wait:
                return wait
            svc.append(now)
            if len(self._hits) > 5000:          # forget idle callers
                for k in [k for k, q in self._hits.items() if k != "*" and (not q or now - q[-1] >= WINDOW)]:
                    del self._hits[k]
            return 0.0

    async def __call__(self, request: Request) -> None:
        self.enforce(caller(request))

    def enforce(self, who: str) -> None:
        """Count one request for `who`; HTTP 429 when over the limit. The chat agent passes the user
        id: behind the AskAI backend every user arrives from the same address."""
        wait = self.check(who)
        if wait:
            raise HTTPException(status_code=429, headers={"Retry-After": str(int(wait) + 1)},
                                detail=f"Too many {self.name} requests: please wait {int(wait) + 1} s and try again.")


RUN = Limiter("run")          # full pipeline runs and single-agent runs (agents + BigQuery + Gemini summary)
ASK = Limiter("ask")          # Assistant / AskAI questions (Gemini)
WHATIF = Limiter("whatif")    # what-if reruns (CPU only)
UPLOAD = Limiter("upload")    # files added to a chat (converted and checked: CPU)
