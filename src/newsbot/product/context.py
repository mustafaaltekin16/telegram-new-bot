"""Ürün sürecinin yapılandırması ve çalışma bağlamı."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import httpx
import yaml

from ..clock import Clock
from ..collect import make_http_client
from ..config import AppConfig, SourceConfig, load_config
from ..db import connect, migrate
from ..llm.pool import LLMPool, build_pool, load_llm_config
from ..managed_sources import refresh_sources
from ..pipeline import Context
from .settings import ProductSettings

# Üründe toplama ayarları gazeteden farklıdır: yeni bir kanal boş başlamasın diye ilk çekimde daha
# çok haber alınır; bilgisayar uykudan kalkınca biriken haberler sel sayılmasın diye eşik yüksektir
# (aynı haber URL'sinden zaten tekilleşir).
PRODUCT_SCORING = {
    "bootstrap_max_items": 15,
    "bootstrap_max_age_hours": 72,
    "flood_guard_items": 200,
    "max_item_age_hours": 96,
}


def load_product_app(config_dir: Path) -> AppConfig:
    app = load_config(config_dir)
    web_file = config_dir / "web" / "sources.yaml"
    raw = yaml.safe_load(web_file.read_text(encoding="utf-8")) if web_file.exists() else {}
    raw = raw or {}
    extra = [SourceConfig(**entry) for entry in raw.get("sources", [])]
    taken = {source.id for source in app.sources}
    clash = [source.id for source in extra if source.id in taken]
    if clash:
        raise ValueError(f"web/sources.yaml: gazete kaynaklarıyla çakışan kimlikler: {clash}")
    patches: dict[str, dict] = raw.get("patch", {}) or {}
    sources = [
        source.model_copy(update=patches[source.id]) if source.id in patches else source for source in app.sources
    ] + extra
    scoring = app.scoring.model_copy(update=PRODUCT_SCORING)
    return app.model_copy(update={"sources": sources, "scoring": scoring})


def open_db(settings: ProductSettings, *, memory: bool = False, apply_migrations: bool = True) -> sqlite3.Connection:
    """Veritabanını açar. Göçleri yalnızca worker uygular; API göç yapılmamış veritabanıyla başlamaz."""
    conn = connect(":memory:" if memory else settings.db_path)
    if apply_migrations:
        migrate(conn, None if memory else settings.db_path)
    return conn


def build_product_context(
    settings: ProductSettings,
    *,
    conn: sqlite3.Connection | None = None,
    clock: Clock | None = None,
    http: httpx.AsyncClient | None = None,
    llm: LLMPool | None = None,
    use_llm_config: bool = True,
) -> Context:
    clock = clock or Clock()
    conn = conn or open_db(settings)
    if llm is None and use_llm_config:
        llm = build_pool(load_llm_config(settings.config_dir / "llm.yaml"), settings.api_keys, conn, clock)
    ctx = Context(
        settings=settings.core_settings(),
        app=load_product_app(settings.config_dir),
        conn=conn,
        clock=clock,
        # Kullanıcıların girdiği siteler de çekildiği için her istek, yönlendirmeler dahil, denetlenir.
        http=http or make_http_client(public_only=True),
        llm=llm,
        sender=None,
        receiver=None,
        on_story_touched=None,
    )
    refresh_sources(ctx)
    return ctx
