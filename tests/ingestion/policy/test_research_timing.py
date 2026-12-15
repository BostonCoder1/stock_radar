"""Research calendar policy handles holidays, weekends and time zones."""

from stock_radar.ingestion.policy.research_timing import next_session


def test_research_calendar_handles_holiday_weekend_and_dst() -> None:
    from datetime import date

    assert (
        next_session(date(2026, 7, 2)).isoformat()
        == "2026-07-06T13:30:00+00:00"
    )
    assert (
        next_session(date(2025, 12, 24)).isoformat()
        == "2025-12-26T14:30:00+00:00"
    )
