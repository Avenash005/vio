"""Browser login and session lifecycle endpoints for the single operator."""

from __future__ import annotations

import hmac

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, SecretStr

from app.core.sessions import OperatorSessionStore

router = APIRouter(prefix="/auth", tags=["authentication"])
COOKIE_NAME = "violet_session"


class LoginRequest(BaseModel):
    token: SecretStr


def _store(request: Request) -> OperatorSessionStore:
    return request.app.state.operator_sessions


def _origin_allowed(request: Request) -> bool:
    origin = request.headers.get("origin", "").rstrip("/")
    if not origin:
        return False
    allowed = request.app.state.allowed_origins
    return origin in allowed


@router.get("/status")
async def auth_status(request: Request) -> dict[str, object]:
    required = bool(request.app.state.auth_required)
    session = _store(request).get(request.cookies.get(COOKIE_NAME))
    return {
        "auth_required": required,
        "authenticated": not required or session is not None,
        "csrf_token": session.csrf_token if session else None,
    }


@router.post("/login")
async def login(payload: LoginRequest, request: Request, response: Response) -> dict[str, object]:
    if not _origin_allowed(request):
        raise HTTPException(status_code=403, detail="Authentication request rejected")
    client_ip = request.client.host if request.client else "unknown"
    store = _store(request)
    if not store.allow_attempt(client_ip):
        raise HTTPException(status_code=429, detail="Authentication temporarily unavailable")
    expected = request.app.state.operator_token
    candidate = payload.token.get_secret_value()
    if not expected or not hmac.compare_digest(candidate, expected):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    session_id, session = store.issue()
    response.set_cookie(
        COOKIE_NAME,
        session_id,
        httponly=True,
        secure=request.app.state.secure_cookies,
        samesite="strict",
        path="/",
        max_age=store.ttl_seconds,
    )
    return {"authenticated": True, "csrf_token": session.csrf_token, "expires_in": store.ttl_seconds}


@router.post("/logout")
async def logout(request: Request, response: Response) -> dict[str, bool]:
    if not _origin_allowed(request):
        raise HTTPException(status_code=403, detail="Authentication request rejected")
    session_id = request.cookies.get(COOKIE_NAME)
    session = _store(request).get(session_id)
    if session and not hmac.compare_digest(
        request.headers.get("x-violet-csrf", ""), session.csrf_token
    ):
        raise HTTPException(status_code=403, detail="Request rejected")
    _store(request).revoke(session_id)
    response.delete_cookie(COOKIE_NAME, path="/", secure=request.app.state.secure_cookies,
                           httponly=True, samesite="strict")
    return {"authenticated": False}
