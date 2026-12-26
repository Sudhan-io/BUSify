"""
routes_auth.py — Login and logout endpoints that issue/revoke JWT tokens.

POST /api/auth/token
  Body: { "username": "transport_officer", "password": "..." }
  Returns: { "access_token": "...", "token_type": "bearer", ... }

POST /api/auth/logout
  Header: Authorization: Bearer <token>
  Revokes the token's jti immediately.
"""

import hmac
import os
import threading
import time
from collections import deque
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from backend.app.auth.auth_service import create_access_token, require_auth, revoke_token
from backend.app.config import settings

router = APIRouter(prefix="/auth", tags=["Authentication"])

_LOGIN_RATE_LIMIT = 10
_LOGIN_WINDOW_SECONDS = 60.0
_MAX_TRACKED_IPS = 4096
_login_attempts_lock = threading.Lock()
_login_attempts: dict[str, deque[float]] = {}
_DUMMY_PASSWORD_BYTES = b"busify-dummy-password-padding-for-constant-time-compare"


def _check_login_rate_limit(client_ip: str) -> None:
    now = time.monotonic()
    cutoff = now - _LOGIN_WINDOW_SECONDS
    with _login_attempts_lock:
        if len(_login_attempts) >= _MAX_TRACKED_IPS and client_ip not in _login_attempts:
            stale_ips = [ip for ip, dq in _login_attempts.items() if not dq or dq[-1] < cutoff]
            for ip in stale_ips:
                _login_attempts.pop(ip, None)
            if len(_login_attempts) >= _MAX_TRACKED_IPS:
                _login_attempts.pop(next(iter(_login_attempts)), None)

        dq = _login_attempts.setdefault(client_ip, deque())
        while dq and dq[0] < cutoff:
            dq.popleft()
        if len(dq) >= _LOGIN_RATE_LIMIT:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many login attempts. Please wait a minute before retrying.",
                headers={"Retry-After": str(int(_LOGIN_WINDOW_SECONDS))},
            )
        dq.append(now)


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=256)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in_minutes: int
    role: str
    name: str


_STATIC_CREDENTIALS = {
    "transport_officer": {
        "password_env_var": "TRANSPORT_OFFICER_PASSWORD",
        "role": "transport_officer",
        "name": "VSB Transport Officer",
    },
    "admin": {
        "password_env_var": "ADMIN_PASSWORD",
        "role": "admin",
        "name": "System Administrator",
    },
}


@router.post("/token", response_model=TokenResponse)
def login(payload: LoginRequest, request: Request):
    """
    Issues a signed JWT token for authenticated transport officers and admins.
    Enforces bounded per-IP rate limiting and constant-time UTF-8 verification.
    """
    client_ip = request.client.host if request.client else "unknown"
    _check_login_rate_limit(client_ip)

    provided_bytes = payload.password.encode("utf-8", errors="replace")
    user = _STATIC_CREDENTIALS.get(payload.username)
    if not user:
        hmac.compare_digest(provided_bytes, _DUMMY_PASSWORD_BYTES)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    expected_password = (
        getattr(settings, user["password_env_var"], None)
        or os.environ.get(user["password_env_var"], "")
    )
    expected_bytes = expected_password.encode("utf-8") if expected_password else _DUMMY_PASSWORD_BYTES
    match = hmac.compare_digest(provided_bytes, expected_bytes)
    if not expected_password or not match:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = create_access_token(
        {
            "sub": payload.username,
            "role": user["role"],
            "name": user["name"],
        }
    )

    return TokenResponse(
        access_token=token,
        token_type="bearer",
        expires_in_minutes=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES,
        role=user["role"],
        name=user["name"],
    )


@router.post("/logout")
def logout(user: Annotated[dict, Depends(require_auth)]):
    """Revokes the caller's current JWT token immediately."""
    revoke_token(user)
    return {"success": True, "message": "Signed out successfully."}
