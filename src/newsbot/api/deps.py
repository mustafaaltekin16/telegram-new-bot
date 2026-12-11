"""İstek başına veritabanı bağlantısı, oturum ve yetki."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request

from ..clock import Clock
from ..config import AppConfig
from ..managed_sources import effective_sources
from ..product.accounts import account_ids, personal_account, session_user
from ..product.settings import ProductSettings

SESSION_COOKIE = "hs_session"


class ApiError(HTTPException):
    """Arayüzün mesajı seçtiği kararlı kodla hata. `detail` yedek metindir; arayüz koda bakar."""

    def __init__(self, status_code: int, code: str, detail: str) -> None:
        super().__init__(status_code, detail)
        self.code = code


@dataclass
class ApiState:
    settings: ProductSettings
    app: AppConfig  # dosyadaki kaynaklar; kullanıcı kaynakları istek başına veritabanından eklenir
    clock: Clock
    connect: callable  # () -> sqlite3.Connection
    close_connections: bool = True


def state(request: Request) -> ApiState:
    return request.app.state.api


async def db(request: Request) -> AsyncIterator[sqlite3.Connection]:
    api = state(request)
    conn = api.connect()
    try:
        yield conn
    finally:
        if api.close_connections:
            conn.close()


# Bağımlılıklar async tanımlıdır: senkron olanları FastAPI iş parçacığı havuzunda çalıştırır,
# SQLite bağlantısı ise açıldığı iş parçacığında kullanılmalıdır.
async def app_config(request: Request, conn: sqlite3.Connection = Depends(db)) -> AppConfig:
    """Kaynak listesi kullanıcıların eklediği sitelerle birlikte (kaynak adları kartlarda gösterilir)."""
    base = state(request).app
    return base.model_copy(update={"sources": effective_sources(base.sources, conn)})


@dataclass
class Viewer:
    user: sqlite3.Row | None
    accounts: set[int]
    account_id: int | None

    @property
    def user_id(self) -> int | None:
        return self.user["id"] if self.user is not None else None

    @property
    def is_admin(self) -> bool:
        return self.user is not None and self.user["role"] == "admin"


async def viewer(request: Request, conn: sqlite3.Connection = Depends(db)) -> Viewer:
    user = session_user(conn, request.cookies.get(SESSION_COOKIE), state(request).clock.now())
    if user is None:
        return Viewer(None, set(), None)
    return Viewer(user, account_ids(conn, user["id"]), personal_account(conn, user["id"]))


async def signed_in(who: Viewer = Depends(viewer)) -> Viewer:
    if who.user is None:
        raise ApiError(401, "auth_required", "Bu işlem için giriş yapın.")
    return who


async def admin(who: Viewer = Depends(signed_in)) -> Viewer:
    if not who.is_admin:
        raise ApiError(403, "admin_only", "Bu sayfa yalnızca yöneticilere açık.")
    return who
