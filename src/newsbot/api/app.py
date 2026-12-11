"""FastAPI uygulaması. API yapay zekayı ve dış siteleri hiç çağırmaz; o işler `jobs` ile worker'a gider."""

from __future__ import annotations

import secrets
import sqlite3
from collections.abc import Callable
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..clock import Clock
from ..db import _migration_files, connect
from ..observability import get_logger
from ..product.context import load_product_app
from ..product.settings import ProductSettings
from . import admin, auth, routes
from .deps import ApiState

log = get_logger(__name__)

API_PREFIX = "/api/v1"
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
DEFAULT_CODES = {401: "auth_required", 403: "forbidden", 404: "not_found", 409: "conflict", 429: "rate_limited"}


def latest_migration() -> int:
    return max(version for version, _ in _migration_files())


def create_app(
    settings: ProductSettings,
    *,
    connect_fn: Callable[[], sqlite3.Connection] | None = None,
    clock: Clock | None = None,
) -> FastAPI:
    api = ApiState(
        settings=settings, app=load_product_app(settings.config_dir), clock=clock or Clock(),
        connect=connect_fn or _file_connector(settings),
    )
    show_docs = settings.environment == "local"
    app = FastAPI(
        title="Haber ajanları API", version="1",
        docs_url=f"{API_PREFIX}/docs" if show_docs else None,
        openapi_url=f"{API_PREFIX}/openapi.json" if show_docs else None,
        redoc_url=None,
    )
    app.state.api = api

    allowed_origin = _origin(settings.web_base_url)

    @app.middleware("http")
    async def same_origin(request: Request, call_next):
        # Çerezle kimlik doğrulanan değiştirici isteklere başka sitelerden gelinmesin (CSRF).
        # Tarayıcı Origin göndermiyorsa (aynı köken GET/form dışı) Referer'a bakılır.
        if request.method in UNSAFE_METHODS:
            origin = request.headers.get("origin") or _origin(request.headers.get("referer", ""))
            if origin and origin != allowed_origin and origin != _origin(str(request.base_url)):
                return JSONResponse({"code": "cross_site", "detail": "Bu istek kabul edilmedi."}, status_code=403)
        return await call_next(request)

    # Her hata yanıtı {"code", "detail"} taşır: arayüz mesajı koddan seçer, `detail` yalnızca yedektir.
    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = getattr(exc, "code", None) or DEFAULT_CODES.get(exc.status_code, "request_failed")
        detail = exc.detail if isinstance(exc.detail, str) and exc.detail != "Not Found" else "Bulunamadı."
        return JSONResponse({"code": code, "detail": detail}, status_code=exc.status_code, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        fields = sorted({".".join(str(p) for p in error["loc"][1:]) for error in exc.errors()})
        return JSONResponse(
            {"code": "invalid_input", "detail": "Gönderilen bilgiler eksik ya da hatalı.", "fields": fields},
            status_code=422,
        )

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception) -> JSONResponse:
        # Kullanıcıya gösterilen destek kodu logdaki satırla aynıdır.
        reference = "req_" + secrets.token_hex(4)
        log.error(
            "unhandled api error", _event="api.error", path=request.url.path, error=type(exc).__name__,
            reference=reference, exc_info=True,
        )
        return JSONResponse(
            {"code": "server_error", "detail": "Beklenmeyen bir sorun oldu.", "reference": reference}, status_code=500
        )

    @app.get(f"{API_PREFIX}/health")
    async def health() -> dict:
        return {"ok": True}

    for router in (auth.router, routes.router, admin.router):
        app.include_router(router, prefix=API_PREFIX)
    return app


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else ""


def _file_connector(settings: ProductSettings) -> Callable[[], sqlite3.Connection]:
    if not settings.db_path.exists():
        raise RuntimeError(f"{settings.db_path} yok. Önce `haber seed` ya da `haber work` çalıştırın.")
    probe = connect(settings.db_path)
    try:
        version = probe.execute("PRAGMA user_version").fetchone()[0]
    finally:
        probe.close()
    if version < latest_migration():
        raise RuntimeError("Veritabanı güncel değil. Göçleri uygulamak için önce `haber work` ya da `haber seed` çalıştırın.")
    return lambda: connect(settings.db_path)
