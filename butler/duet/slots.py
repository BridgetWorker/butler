"""Check-in slots: wall-clock `start + k * interval` inside the window, built with zoneinfo (DST-safe)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc


@dataclass(frozen=True)
class Slot:
    key: str            # 'YYYY-MM-DDTHH:MM' local slot start
    local_day: str
    start: datetime     # UTC


def _minutes(value: str) -> int:
    hour, minute = value.split(':')
    return int(hour) * 60 + int(minute)


def slots_for_day(day: date, tz, start: str, end: str, interval_min: int) -> list[datetime]:
    """UTC slot starts for one local day. Nonexistent local times are skipped; ambiguous ones use fold=0."""
    zone = ZoneInfo(tz) if isinstance(tz, str) else tz
    out, minute, last = [], _minutes(start), _minutes(end)
    while minute <= last:
        naive = datetime(day.year, day.month, day.day, minute // 60, minute % 60)
        aware = naive.replace(tzinfo=zone, fold=0)
        as_utc = aware.astimezone(UTC)
        if as_utc.astimezone(zone).replace(tzinfo=None) == naive:  # round trip fails for a skipped hour
            out.append(as_utc)
        minute += interval_min
    return out


def current_slot(now: datetime, tz, start: str, end: str, interval_min: int, grace_min: int = 60) -> Slot | None:
    """The slot `now` falls into: [slot, slot + grace). Missed slots are not back-filled."""
    zone = ZoneInfo(tz) if isinstance(tz, str) else tz
    local_day = now.astimezone(zone).date()
    chosen = None
    for slot_utc in slots_for_day(local_day, zone, start, end, interval_min):
        if slot_utc <= now < slot_utc + timedelta(minutes=grace_min):
            chosen = slot_utc
    if chosen is None:
        return None
    local = chosen.astimezone(zone)
    return Slot(local.strftime('%Y-%m-%dT%H:%M'), local_day.isoformat(), chosen)
