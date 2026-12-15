"""Keep calendar-dependent unit tests independent of private archives."""

from datetime import date
import pytest


@pytest.fixture(autouse=True)
def public_calendar_dependencies(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = {
        "test_daily_price_runner",
        "test_price_session_coverage",
        "test_ticker_driven_ingestion",
        "test_googl_acceptance",
        "test_nvda_acceptance",
    }
    module = request.module
    if module.__name__.split(".")[-1] not in names:
        return
    import stock_radar.ingestion.daily_ingestion as cli
    import test_price_session_coverage as coverage
    from synthetic_fixtures import calendar

    historical = lambda mic="XNAS": calendar(
        mic, date(2025, 12, 1), date(2026, 11, 30)
    )
    december = lambda mic="XNAS": calendar(
        mic, date(2026, 12, 1), date(2026, 12, 31)
    )
    monkeypatch.setattr(cli, "_calendar", december)
    monkeypatch.setattr(cli, "_historical_calendar", historical)
    if module.__name__.endswith("test_googl_acceptance"):
        monkeypatch.setattr(module, "_calendar", december)
        monkeypatch.setattr(module, "_historical_calendar", historical)

    if module.__name__.endswith("test_nvda_acceptance"):
        from test_sec_issuer_resolution import _archive

        mapping = _archive(
            request.getfixturevalue("tmp_path") / "sec-mapping",
            [(1045810, "NVIDIA Corporation", "NVDA", "Nasdaq")],
        )
        monkeypatch.setattr(cli, "_selection_mapping", lambda: mapping)
