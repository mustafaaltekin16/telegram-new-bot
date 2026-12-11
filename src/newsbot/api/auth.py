"""Giriş: Google ile (OAuth yetkilendirme kodu akışı) ve yalnızca yerelde geliştirme girişi.

Google'ın kimlik belirteci, sunucu tarafından doğrudan Google'ın uç noktasından TLS ile alındığı
için imzası ayrıca doğrulanmaz; yayıncı, hedef kitle ve süre denetlenir.
"""

from __future__ import annotations

import base64
import json
import secrets
import sqlite3
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from ..db import tx
from ..observability import get_logger
from ..product.accounts import SESSION_DAYS, create_session, delete_session, upsert_user
from .deps import SESSION_COOKIE, Viewer, db, state, viewer

log = get_logger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_ISSUERS = {"accounts.google.com", "https://accounts.google.com"}
STATE_COOKIE = "hs_oauth"
LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}


def _secure(request: Request) -> bool:
    return state(request).settings.web_base_url.startswith("https://")


def set_session_cookie(request: Request, response: Response, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE, token, max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax",
        secure=_secure(request), path="/",
    )


def _safe_next(value: str | None) -> str:
    """Girişten sonra dönülecek yol: yalnızca sitenin kendi yolları (açık yönlendirme olmasın)."""
    if not value or not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/akis"
    return value


@router.get("/config")
async def auth_config(request: Request) -> dict:
    settings = state(request).settings
    return {"google": settings.google_login_enabled, "dev": settings.dev_login_enabled}


class DevLogin(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=200)
    name: str = Field(default="", max_length=80)


@router.post("/dev-login")
async def dev_login(body: DevLogin, request: Request, response: Response, conn: sqlite3.Connection = Depends(db)) -> dict:
    api = state(request)
    host = request.client.host if request.client else ""
    if not api.settings.dev_login_enabled or host not in LOCAL_HOSTS:
        raise HTTPException(404, "Bulunamadı.")
    with tx(conn):
        user = upsert_user(
            conn, email=body.email, name=body.name or body.email.split("@")[0], now=api.clock.now(),
            admin_emails=api.settings.admin_email_set,
        )
        token = create_session(conn, user["id"], api.clock.now())
    set_session_cookie(request, response, token)
    return {"ok": True}


@router.get("/google/start")
async def google_start(request: Request, next: str | None = None) -> RedirectResponse:
    settings = state(request).settings
    if not settings.google_login_enabled:
        raise HTTPException(404, "Google ile giriş henüz açılmadı.")
    nonce = secrets.token_urlsafe(24)
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": _redirect_uri(request),
        "response_type": "code",
        "scope": "openid email profile",
        "state": nonce,
        "prompt": "select_account",
    }
    response = RedirectResponse(f"{GOOGLE_AUTH_URL}?{urlencode(params)}", status_code=302)
    response.set_cookie(
        STATE_COOKIE, f"{nonce}|{_safe_next(next)}", max_age=600, httponly=True, samesite="lax",
        secure=_secure(request), path="/",
    )
    return response


def _redirect_uri(request: Request) -> str:
    return state(request).settings.web_base_url.rstrip("/") + "/api/v1/auth/google/callback"


@router.get("/google/callback")
async def google_callback(
    request: Request, code: str | None = None, conn: sqlite3.Connection = Depends(db),
) -> RedirectResponse:
    api = state(request)
    base = api.settings.web_base_url.rstrip("/")
    returned_state = request.query_params.get("state")
    stored = request.cookies.get(STATE_COOKIE, "")
    nonce, _, next_path = stored.partition("|")
    if not code or not nonce or not returned_state or not secrets.compare_digest(nonce, returned_state):
        return RedirectResponse(f"{base}/giris?hata=oturum", status_code=302)
    try:
        claims = await _exchange_code(request, code)
    except _LoginFailed as exc:
        log.warning("google login failed", _event="auth.google_failed", reason=str(exc))
        return RedirectResponse(f"{base}/giris?hata=google", status_code=302)
    with tx(conn):
        user = upsert_user(
            conn, email=claims["email"], name=claims.get("name", ""), now=api.clock.now(),
            admin_emails=api.settings.admin_email_set, google_sub=claims["sub"], avatar_url=claims.get("picture"),
        )
        token = create_session(conn, user["id"], api.clock.now())
    log.info("user signed in", _event="auth.signed_in", user_id=user["id"], method="google")
    response = RedirectResponse(f"{base}{_safe_next(next_path)}", status_code=302)
    set_session_cookie(request, response, token)
    response.delete_cookie(STATE_COOKIE, path="/")
    return response


class _LoginFailed(Exception):
    pass


async def _exchange_code(request: Request, code: str) -> dict:
    settings = state(request).settings
    async with httpx.AsyncClient(timeout=15) as http:
        try:
            response = await http.post(GOOGLE_TOKEN_URL, data={
                "code": code,
                "client_id": settings.google_client_id,
                "client_secret": settings.google_client_secret.get_secret_value(),
                "redirect_uri": _redirect_uri(request),
                "grant_type": "authorization_code",
            })
        except httpx.HTTPError as exc:
            raise _LoginFailed(type(exc).__name__) from exc
    if response.status_code != 200:
        raise _LoginFailed(f"token endpoint HTTP {response.status_code}")
    id_token = response.json().get("id_token", "")
    try:
        payload = id_token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError) as exc:
        raise _LoginFailed("malformed id_token") from exc
    now = state(request).clock.now().timestamp()
    if claims.get("iss") not in GOOGLE_ISSUERS or claims.get("aud") != settings.google_client_id:
        raise _LoginFailed("issuer or audience mismatch")
    if float(claims.get("exp", 0)) < now or not claims.get("email") or not claims.get("sub"):
        raise _LoginFailed("expired or incomplete token")
    if claims.get("email_verified") is not True:
        raise _LoginFailed("email not verified")
    return claims


@router.post("/logout")
async def logout(request: Request, response: Response, conn: sqlite3.Connection = Depends(db)) -> dict:
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        with tx(conn):
            delete_session(conn, token)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@router.get("/me")
async def me(who: Viewer = Depends(viewer)) -> dict:
    if who.user is None:
        return {"user": None}
    return {
        "user": {
            "id": who.user["id"], "email": who.user["email"], "name": who.user["name"],
            "avatar_url": who.user["avatar_url"], "is_admin": who.is_admin,
        }
    }
