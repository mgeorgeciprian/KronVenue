"""Europe/Bucharest wall time by the EU rule (EET +02:00, EEST +03:00 from the last Sunday of March 01:00 UTC to the
last Sunday of October 01:00 UTC). No tzdata needed (Windows Python ships none); the same rule as pages.ro_local."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

UTC = timezone.utc


def _last_sunday_utc(year: int, month: int) -> datetime:
    d = datetime(year, month, 31, 1, 0, tzinfo=UTC)
    return d - timedelta(days=(d.weekday() + 1) % 7)


def is_summer(dt_utc: datetime) -> bool:
    dt_utc = dt_utc.astimezone(UTC)
    return _last_sunday_utc(dt_utc.year, 3) <= dt_utc < _last_sunday_utc(dt_utc.year, 10)


def offset(dt_utc: datetime) -> timedelta:
    return timedelta(hours=3 if is_summer(dt_utc) else 2)


def to_local(dt: datetime) -> datetime:
    """An aware datetime -> naive Bucharest wall time."""
    u = dt.astimezone(UTC)
    return (u + offset(u)).replace(tzinfo=None)


def local_to_utc(naive: datetime) -> datetime:
    """Naive Bucharest wall time -> aware UTC. In the October overlap the summer reading wins; a time that does not
    exist (the March gap) is read as winter time, which lands one hour later, as clocks do."""
    naive = naive.replace(tzinfo=None)
    summer = (naive - timedelta(hours=3)).replace(tzinfo=UTC)
    if is_summer(summer):
        return summer
    return (naive - timedelta(hours=2)).replace(tzinfo=UTC)


def local_aware(dt: datetime) -> datetime:
    """An aware datetime in Bucharest time with its real offset (for ISO output such as 2026-11-27T19:00:00+02:00)."""
    u = dt.astimezone(UTC)
    return u.astimezone(timezone(offset(u)))


def local_date(dt: datetime) -> date:
    return to_local(dt).date()


def day_start_utc(d: date) -> datetime:
    return local_to_utc(datetime(d.year, d.month, d.day))
