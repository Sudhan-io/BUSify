"""
auth_service.py — JWT Bearer Token Middleware for BUSify

Protects all state-changing endpoints (POST, PUT, DELETE).
Read-only GET endpoints remain publicly accessible for student-facing features.

Usage:
    from backend.app.auth.auth_service import require_auth, create_access_token

    # Protect a route:
    @router.post("/buses", dependencies=[Depends(require_auth)])

    # Generate a token (from a login endpoint):
    token = create_access_token({"sub": "transport_officer", "role": "admin"})
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated, Optional

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from backend.app.config import settings

logger = logging.getLogger(__name__)

JWT_ISSUER = "busify-api"
JWT_AUDIENCE = "busify-clients"
_MAX_REVOKED_JTIS = 10_000

_revocation_lock = threading.Lock()
_revoked_jtis: dict[str, float] = {}

# ─── Bearer token extractors ───────────────────────────────────────────────────
_bearer_scheme = HTTPBearer(auto_error=False)
_optional_bearer_scheme = HTTPBearer(auto_error=False)


def _prune_revoked_locked(now_ts: float) -> None:
    expired = [jti for jti, exp_ts in _revoked_jtis.items() if exp_ts <= now_ts]
    for jti in expired:
        _revoked_jtis.pop(jti, None)
    # Hard upper bound even if all tokens remain unexpired
    while len(_revoked_jtis) >= _MAX_REVOKED_JTIS:
        oldest_jti = min(_revoked_jtis, key=_revoked_jtis.get)
        _revoked_jtis.pop(oldest_jti, None)


def revoke_token(payload: dict) -> None:
    """Adds a token's jti to the bounded in-memory revocation map until exp."""
    jti = payload.get("jti")
    exp = payload.get("exp")
    if not jti:
        return
    now_ts = time.time()
    exp_ts = float(exp) if isinstance(exp, (int, float)) else (now_ts + settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60)
    with _revocation_lock:
        _prune_revoked_locked(now_ts)
        _revoked_jtis[str(jti)] = exp_ts


def _is_token_revoked(jti: str) -> bool:
    now_ts = time.time()
    with _revocation_lock:
        exp_ts = _revoked_jtis.get(jti)
        if exp_ts is None:
            return False
        if exp_ts <= now_ts:
            _revoked_jtis.pop(jti, None)
            return False
        return True


# ─── Token creation ────────────────────────────────────────────────────────────
def create_access_token(data: dict) -> str:
    """
    Creates a signed HS256 JWT access token with jti, iss, aud, iat, and exp.
    """
    now = datetime.now(tz=timezone.utc)
    expire = now + timedelta(minutes=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES)
    payload = data.copy()
    payload.update({
        "jti": uuid.uuid4().hex,
        "iss": JWT_ISSUER,
        "aud": JWT_AUDIENCE,
        "iat": now,
        "exp": expire,
    })
    return jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)


def _decode_and_validate(token: str) -> dict:
    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET,
            algorithms=[settings.JWT_ALGORITHM],
            issuer=JWT_ISSUER,
            audience=JWT_AUDIENCE,
            options={"require": ["exp", "sub", "iat", "jti"]},
        )
    except jwt.ExpiredSignatureError:
        logger.warning("Rejected expired JWT token.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has expired. Please log in again.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    except jwt.InvalidTokenError as exc:
        logger.warning("Rejected invalid JWT token: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if _is_token_revoked(str(payload["jti"])):
        logger.warning("Rejected revoked JWT token.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has been revoked. Please log in again.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return payload


# ─── Token validation dependencies ────────────────────────────────────────────
def require_auth(
    credentials: Annotated[Optional[HTTPAuthorizationCredentials], Depends(_bearer_scheme)] = None,
) -> dict:
    """Validates JWT Bearer tokens; raises HTTP 401 if missing, expired, revoked, or invalid."""
    if credentials is None or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return _decode_and_validate(credentials.credentials)


def get_optional_user(
    credentials: Annotated[Optional[HTTPAuthorizationCredentials], Depends(_optional_bearer_scheme)] = None,
) -> Optional[dict]:
    """Returns decoded JWT payload when a Bearer token is supplied, or None when absent."""
    if credentials is None or not credentials.credentials:
        return None
    return _decode_and_validate(credentials.credentials)


def require_admin(
    payload: Annotated[dict, Depends(require_auth)],
) -> dict:
    """Enforces transport_officer or admin role."""
    if payload.get("role") not in ("admin", "transport_officer"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions. Transport Officer or Admin role required.",
        )
    return payload


def require_super_admin(
    payload: Annotated[dict, Depends(require_auth)],
) -> dict:
    """Enforces strict 'admin' role for global multi-institution changes."""
    if payload.get("role") != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions. System Administrator role required.",
        )
    return payload
