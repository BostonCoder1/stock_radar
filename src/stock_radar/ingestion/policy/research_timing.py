"""Declared academic research calendar and availability timing policy."""

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")

POLICY = "academic-next-session-v1"

HOLIDAYS = set(
    "2024-01-01 2024-01-15 2024-02-19 2024-03-29 2024-05-27 2024-06-19 2024-07-04 2024-09-02 2024-11-28 2024-12-25 2025-01-01 2025-01-09 2025-01-20 2025-02-17 2025-04-18 2025-05-26 2025-06-19 2025-07-04 2025-09-01 2025-11-27 2025-12-25 2026-01-01 2026-01-19 2026-02-16 2026-04-03 2026-05-25 2026-06-19 2026-07-03 2026-09-07 2026-11-26 2026-12-25 2027-01-01".split()
)


def next_session(day: date) -> datetime:
    """Conservative following research session open; DST follows IANA timezone."""
    day += timedelta(days=1)
    while day.weekday() >= 5 or day.isoformat() in HOLIDAYS:
        day += timedelta(days=1)
    return datetime.combine(day, time(9, 30), EASTERN).astimezone(timezone.utc)
