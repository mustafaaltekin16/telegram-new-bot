"""Merkezi loglama kurulumu ve yönetici uyarıları.

Log satırları structlog ile üretilir: mesaj statiktir, değişkenler ayrı alanlardır.
Olay adı `_event=` anahtarıyla verilir ve çıktıda `event` alanına yazılır.
"""

from __future__ import annotations

import logging
import sqlite3
import sys
from datetime import datetime

import structlog

from . import __version__
from .clock import to_iso
from .db import kv_get

SERVICE_NAME = "newsbot"
LOG_LEVEL_KEY = "log_level"

_environment = "local"


def _add_service_fields(_logger: object, _method: str, event_dict: dict) -> dict:
    event_dict["service.name"] = SERVICE_NAME
    event_dict["service.version"] = __version__
    event_dict["environment"] = _environment
    return event_dict


def setup_logging(level: str, environment: str) -> None:
    global _environment
    _environment = environment

    renderer: structlog.typing.Processor
    if environment == "local":
        renderer = structlog.dev.ConsoleRenderer(colors=False)
    else:
        renderer = structlog.processors.JSONRenderer(ensure_ascii=False)

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            _add_service_fields,
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.EventRenamer("message", "_event"),
            renderer,
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )
    logging.basicConfig(format="%(message)s", stream=sys.stderr, level=_to_level(level), force=True)
    # Bot token'ı Telegram istek URL'lerinde geçer; HTTP istemci logları bu yüzden kısılır.
    for noisy in ("httpx", "httpcore", "aiogram", "aiohttp", "asyncio", "google_genai", "trafilatura", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _to_level(name: str) -> int:
    return logging.getLevelNamesMapping().get(name.upper(), logging.INFO)


def apply_dynamic_log_level(conn: sqlite3.Connection, default: str) -> None:
    """Yeniden deploy etmeden seviye değiştirmek için: `newsbot loglevel DEBUG` kv'ye yazar."""
    wanted = _to_level(kv_get(conn, LOG_LEVEL_KEY) or default)
    root = logging.getLogger()
    if root.level != wanted:
        root.setLevel(wanted)


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)


def alert_admin(conn: sqlite3.Connection, admin_ids: list[int], key: str, text: str, now: datetime, tz) -> None:
    """Yöneticiye özel mesaj kuyruğa alır. Aynı anahtar için günde en fazla bir uyarı gider."""
    if not admin_ids:
        return
    local_day = now.astimezone(tz).date().isoformat()
    for admin_id in admin_ids:
        conn.execute(
            "INSERT OR IGNORE INTO outbox (dedup_key, kind, chat_id, text_html, silent, state, created_at) "
            "VALUES (?, 'admin', ?, ?, 0, 'pending', ?)",
            (f"admin:{key}:{admin_id}:{local_day}", str(admin_id), text, to_iso(now)),
        )
