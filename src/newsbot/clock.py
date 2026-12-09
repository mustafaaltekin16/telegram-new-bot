"""Saat soyutlaması. Tüm zamanlar veritabanında UTC ISO-8601 olarak tutulur."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc
PACIFIC = ZoneInfo("America/Los_Angeles")  # Gemini günlük kotası bu saat dilimine göre sıfırlanır

_ISO_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


class Clock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class FakeClock(Clock):
    """Testlerde zamanı elle ilerletmek için."""

    def __init__(self, start: datetime) -> None:
        self._now = start.astimezone(UTC)

    def now(self) -> datetime:
        return self._now

    def set(self, value: datetime) -> None:
        self._now = value.astimezone(UTC)

    def advance(self, **kwargs: float) -> None:
        self._now += timedelta(**kwargs)


def to_iso(value: datetime) -> str:
    """Sabit genişlikli biçim: metin olarak sıralanınca zamana göre de sıralanır."""
    return value.astimezone(UTC).strftime(_ISO_FORMAT)


def from_iso(value: str) -> datetime:
    return datetime.strptime(value, _ISO_FORMAT).replace(tzinfo=UTC)


def local_date(value: datetime, tz: ZoneInfo) -> str:
    return value.astimezone(tz).date().isoformat()


def pacific_date(value: datetime) -> str:
    return local_date(value, PACIFIC)


def local_day_start(value: datetime, tz: ZoneInfo) -> datetime:
    """Verilen anın yerel gününün başlangıcı (UTC olarak)."""
    local = value.astimezone(tz)
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
