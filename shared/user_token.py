"""Who the user is, proved by the AskAI backend: a short-lived JWT in the X-User-Token header.

The API key only proves that AskAI is calling. This token proves for which user, and for which
agent, so a token made for another agent is refused here.

    claims   sub  the user id, the same value as user_id in the call
             aud  ASKAI_USER_TOKEN_AUDIENCE (default "stock-forecasting-agent")
             exp  at most one hour ahead
    signed   HMAC (HS256, HS384 or HS512) with ASKAI_USER_TOKEN_SECRET

Checked only when ASKAI_USER_TOKEN_SECRET is set; until then the agent trusts the user_id it is given.
"""
from __future__ import annotations

import os
import time

import jwt

HEADER = "X-User-Token"
MAX_AGE_S = 3600
LEEWAY_S = 30                 # clocks differ a little


def _secret() -> str:
    return os.environ.get("ASKAI_USER_TOKEN_SECRET", "").strip()


def audience() -> str:
    return os.environ.get("ASKAI_USER_TOKEN_AUDIENCE", "").strip() or "stock-forecasting-agent"


def required() -> bool:
    return bool(_secret())


def user_of(token: str) -> str:
    """The user a token was made for. Raises ValueError with a reason that is safe to return."""
    if not token:
        raise ValueError(f"Missing {HEADER} header.")
    try:
        claims = jwt.decode(token, _secret(), algorithms=["HS256", "HS384", "HS512"], audience=audience(), leeway=LEEWAY_S,
                            options={"require": ["sub", "aud", "exp"]})
    except jwt.ExpiredSignatureError:
        raise ValueError("The user token has expired.") from None
    except jwt.InvalidAudienceError:
        raise ValueError("The user token is for another agent.") from None
    except jwt.PyJWTError:
        raise ValueError("The user token is not valid.") from None
    if float(claims["exp"]) > time.time() + MAX_AGE_S + LEEWAY_S:
        raise ValueError("The user token is valid for too long: at most one hour.")
    return str(claims["sub"])
