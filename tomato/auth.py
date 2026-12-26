import time
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

import jwt
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .errors import Problem
from .models import Role

scheme = HTTPBearer(auto_error=False)
ROLES = {"restaurant", "rider", "customer", "admin"}


@dataclass(frozen=True)
class Identity:
    id: UUID
    role: Role
    expires: int

    def require(self, *roles):
        if self.role not in roles:
            raise Problem(403, "forbidden", "Role cannot perform this action")

    def own_rider(self, rider_id):
        self.require("rider")
        if self.id != rider_id:
            raise Problem(403, "forbidden", "Rider identity mismatch")


def issue(cfg, actor_id, role):
    now = int(time.time())
    return jwt.encode(
        {
            "sub": str(actor_id),
            "role": role,
            "iss": "tomato",
            "aud": "tomato-api",
            "iat": now,
            "exp": now + cfg.token_hours * 3600,
        },
        cfg.jwt_secret,
        algorithm="HS256",
    )


async def authenticate(
    request: Request, cred: Annotated[HTTPAuthorizationCredentials | None, Depends(scheme)]
):
    try:
        if cred is None:
            raise ValueError
        claims = jwt.decode(
            cred.credentials,
            request.app.state.cfg.jwt_secret,
            algorithms=["HS256"],
            audience="tomato-api",
            issuer="tomato",
            options={"require": ["sub", "role", "iat", "exp", "iss", "aud"]},
        )
        if claims["role"] not in ROLES:
            raise ValueError
        return Identity(UUID(claims["sub"]), claims["role"], int(claims["exp"]))
    except (ValueError, TypeError, jwt.InvalidTokenError) as exc:
        raise Problem(401, "invalid_token", "Missing, invalid or expired bearer token") from exc


User = Annotated[Identity, Depends(authenticate)]


class RateLimiter:
    """Per-process token buckets for expensive support calls and hot writes."""

    def __init__(self):
        self.buckets = {}
        self.cleanup_at = 0.0

    def check(self, key, burst, per_second):
        now = time.monotonic()
        if now > self.cleanup_at:
            self.buckets = {k: v for k, v in self.buckets.items() if now - v[1] < 600}
            self.cleanup_at = now + 60
        tokens, last = self.buckets.get(key, (burst, now))
        available = min(burst, tokens + (now - last) * per_second)
        if available < 1:
            raise Problem(429, "rate_limited", "Too many requests. Please retry shortly.")
        self.buckets[key] = (available - 1, now)
