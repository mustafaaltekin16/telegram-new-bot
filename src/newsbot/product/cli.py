"""`haber` komutu: web ürününün worker'ı, API'si ve bakım komutları.

Telegram botundan (`newsbot`) tamamen ayrıdır: ayrı veritabanı (`data/web/`), Telegram göndericisi yok.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from ..clock import Clock, pacific_date
from ..db import kv_get, tx
from ..observability import get_logger, setup_logging
from ..pipeline import LAST_TICK_KEY
from ..scheduler import AlreadyRunning, SingleInstance
from .channels import load_templates, seed_templates
from .context import build_product_context, load_product_app, open_db
from .settings import ProductSettings
from .worker import run_forever, tick

log = get_logger(__name__)


def cmd_seed(settings: ProductSettings, _args: argparse.Namespace) -> int:
    """Göçleri uygular ve config/web/channels.yaml'daki şablonları veritabanına yazar."""
    conn = open_db(settings)
    try:
        app = load_product_app(settings.config_dir)
        with tx(conn):
            result = seed_templates(conn, app, load_templates(settings.config_dir), Clock().now())
    finally:
        conn.close()
    print(f"Şablonlar: {result['templates_created']} yeni, {result['templates_updated']} güncellendi.")
    return 0


async def _with_context(settings: ProductSettings, body) -> int:
    ctx = build_product_context(settings)
    try:
        return await body(ctx)
    finally:
        await ctx.http.aclose()
        ctx.conn.close()


def _lock(settings: ProductSettings) -> SingleInstance:
    return SingleInstance(settings.web_data_dir / "worker.lock")


def cmd_work(settings: ProductSettings, _args: argparse.Namespace) -> int:
    async def body(ctx) -> int:
        if ctx.llm is None:
            log.warning("no llm provider key; matching falls back to keyword rules", _event="worker.no_llm")
        await run_forever(ctx)
        return 0

    try:
        with _lock(settings):
            return asyncio.run(_with_context(settings, body))
    except AlreadyRunning:
        print("Worker zaten çalışıyor.", file=sys.stderr)
        return 1


def cmd_once(settings: ProductSettings, args: argparse.Namespace) -> int:
    async def body(ctx) -> int:
        summary = await tick(ctx, force=args.force)
        print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
        return 0

    try:
        with _lock(settings):
            return asyncio.run(_with_context(settings, body))
    except AlreadyRunning:
        print("Worker çalışıyorken tek döngü çalıştırılamaz.", file=sys.stderr)
        return 1


def cmd_serve(settings: ProductSettings, args: argparse.Namespace) -> int:
    try:
        import uvicorn
    except ImportError:
        print("API için web bağımlılıkları gerekli: pip install -e \".[web]\"", file=sys.stderr)
        return 1
    from ..api.app import create_app

    try:
        app = create_app(settings)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    uvicorn.run(app, host=settings.api_host, port=settings.api_port, log_level="warning", reload=False)
    return 0


def cmd_status(settings: ProductSettings, _args: argparse.Namespace) -> int:
    if not settings.db_path.exists():
        print(f"{settings.db_path} yok. Önce `haber seed` çalıştırın.")
        return 1
    conn = open_db(settings, apply_migrations=False)
    try:
        now = Clock().now()
        print(f"Son döngü: {kv_get(conn, LAST_TICK_KEY) or 'hiç'}")
        for label, sql in (
            ("Kullanıcı", "SELECT COUNT(*) FROM users"),
            ("Şablon", "SELECT COUNT(*) FROM channels WHERE account_id IS NULL"),
            ("Ajan", "SELECT COUNT(*) FROM channels WHERE account_id IS NOT NULL"),
            ("Hikâye", "SELECT COUNT(*) FROM stories"),
            ("Eşleşme", "SELECT COUNT(*) FROM channel_stories WHERE matched = 1"),
            ("Bekleyen iş", "SELECT COUNT(*) FROM jobs WHERE status IN ('queued', 'running')"),
        ):
            print(f"{label + ':':<14}{conn.execute(sql).fetchone()[0]}")
        print("Bugünkü yapay zeka kullanımı:")
        rows = conn.execute(
            "SELECT provider, SUM(requests), SUM(http_429) FROM llm_usage WHERE pacific_date = ? GROUP BY provider",
            (pacific_date(now),),
        ).fetchall()
        for provider, requests, limited in rows or [("-", 0, 0)]:
            print(f"  {provider:<12}{requests:>5} istek, {limited} sınır aşımı")
    finally:
        conn.close()
    return 0


COMMANDS = {
    "seed": (cmd_seed, "Veritabanını hazırlar ve şablon kanalları yükler."),
    "work": (cmd_work, "Worker: toplar, eşleştirir, yazar; kullanıcı işlerini yapar."),
    "once": (cmd_once, "Tek döngü çalıştırır ve özetini yazar."),
    "serve": (cmd_serve, "API'yi başlatır (127.0.0.1:8000)."),
    "status": (cmd_status, "Kısa durum özeti."),
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="haber", description="Haber ajanları web ürünü")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, (_handler, help_text) in COMMANDS.items():
        command = sub.add_parser(name, help=help_text)
        if name == "once":
            command.add_argument(
                "--force", action="store_true", help="Bekleme sürelerini yok say (eşleştirme ve yazım hemen çalışır)."
            )
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    settings = ProductSettings()
    quiet = args.command in ("seed", "status")
    setup_logging("WARNING" if quiet and settings.log_level == "INFO" else settings.log_level, settings.environment)
    try:
        return COMMANDS[args.command][0](settings, args)
    except KeyboardInterrupt:
        return 130
    except Exception:
        log.critical("command crashed", _event="app.crashed", command=args.command, exc_info=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
