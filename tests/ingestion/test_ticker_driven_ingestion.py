"""Verify ticker selection through the existing ingestion entry point."""

from argparse import Namespace
from datetime import date, datetime, timezone
import json
from pathlib import Path

import pytest

import stock_radar.ingestion.daily_ingestion as cli
import stock_radar.ingestion.daily_price_runner as daily
from stock_radar.ingestion.contracts.provider_config import ProviderConfig
from stock_radar.ingestion.contracts.provider_types import Provider
from stock_radar.ingestion.ticker_selection import normalize_tickers

NOW = datetime(2026, 12, 11, 7, tzinfo=timezone.utc)


@pytest.mark.parametrize("symbols", [["ABC/DEF"], [""]])
def test_invalid_ticker_selection(symbols: list[str]) -> None:
    with pytest.raises(ValueError, match="ticker"):
        normalize_tickers(symbols)


def test_unfamiliar_ticker_requires_calendar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "EVIDENCE", tmp_path)
    args = cli._parser().parse_args(["plan", "--ticker", "NEW"])
    with pytest.raises(ValueError, match="calendar venue"):
        cli._selected_inputs(args, NOW)


def test_historical_range_and_daily_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _empty_price_evidence(tmp_path, monkeypatch)
    command = "plan --historical --ticker GOOGL --venue XNAS --start 2025-12-01 --end 2025-12-05"
    historical = cli._parser().parse_args(command.split())
    inputs, identities = cli._selected_inputs(historical, NOW)
    plan = daily.plan_daily(inputs)
    assert identities[0].status == "RAW_ONLY_CALENDAR_APPROVAL"
    assert [w.window.end for w in plan.work] == [date(2025, 12, 5)]
    assert cli._manifest(plan)["attempt_budget"] == historical.budget


def test_daily_selection_is_single_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _empty_price_evidence(tmp_path, monkeypatch)
    args = cli._parser().parse_args(
        ["plan", "--ticker", "AAPL", "GOOGL", "--venue", "XNAS"]
    )
    inputs, _ = cli._selected_inputs(args, NOW)
    windows = [work.window for work in daily.plan_daily(inputs).work]
    assert {window.symbol for window in windows} == {"AAPL", "GOOGL"}
    assert all(window.start == window.end for window in windows)


def _empty_price_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calendar = cli._calendar("XNAS")
    historical = cli._historical_calendar("XNAS")
    monkeypatch.setattr(cli, "_historical_calendar", lambda mic: historical)
    tmp_path.chmod(0o700)
    monkeypatch.setattr(cli, "_calendar", lambda mic: calendar)
    monkeypatch.setattr(cli, "EVIDENCE", tmp_path)
    monkeypatch.setattr(cli, "RAW", tmp_path / "absent.sqlite")


def test_existing_archives_reused_by_mixed_plan(
    capsys: pytest.CaptureFixture[str],
) -> None:
    if not (cli.EVIDENCE / "googl-acceptance-daily.sqlite").is_file():
        pytest.skip("private acceptance evidence unavailable")
    args = cli._parser().parse_args(
        ["plan", "--ticker", "AAPL", "MSFT", "GOOGL", "SPY"]
    )
    assert cli._operate(args, NOW) == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert rows[0]["manifest"]["urls"] == []
    identities = {
        row["ticker"]: row["sec_identity"] for row in rows if "ticker" in row
    }
    assert identities["GOOGL"] == "RESOLVED"
    assert identities["SPY"] == "FUND_PERIODIC_FORMS_OUT_OF_SCOPE"


def test_mocked_mixed_execution_reuses_subset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _empty_price_evidence(tmp_path, monkeypatch)
    command = "plan --ticker AAPL GOOGL --venue XNAS --budget 2"
    plan = _selected_plan(command.split())
    assert len(plan.work) == 2
    with pytest.raises(ValueError, match="digest"):
        cli._execute(
            plan, cli._parser().parse_args(["execute", "--ticker", "GOOGL"])
        )
    result = daily.execute_daily(
        plan,
        daily.ExecutionApproval(plan, "mixed-tickers"),
        ProviderConfig(Provider.MASSIVE, 5, api_key="fixture", max_attempts=1),
        transport_factory=cli._FixtureTransport,
        clock=cli._FixtureClock(NOW),
    )
    assert result.http_attempts == 2
    assert [item.status for item in result.results[:2]] == ["RECONCILED"] * 2
    subset = _selected_plan(["plan", "--ticker", "GOOGL", "--venue", "XNAS"])
    assert not subset.blocked
    assert subset.work[0].window.start == date(2026, 12, 2)


def _selected_plan(command: list[str]) -> daily.DailyPlan:
    inputs, _ = cli._selected_inputs(cli._parser().parse_args(command), NOW)
    return daily.plan_daily(inputs)


def test_csv_combines_and_deduplicates_in_first_seen_order(
    tmp_path: Path,
) -> None:
    path = tmp_path / "tickers.csv"
    path.write_text(
        "company,ticker\nAlphabet, googl \nMicrosoft,msft\nApple,aapl\nAgain,GOOGL\n",
        encoding="utf-8-sig",
    )
    assert normalize_tickers([" msft ", "MSFT"], path) == (
        "MSFT",
        "GOOGL",
        "AAPL",
    )
    assert normalize_tickers(["aapl", "AAPL"]) == ("AAPL",)


@pytest.mark.parametrize(
    ("content", "row", "reason"),
    [
        (b"", 1, "ticker"),
        (b"symbol\nAAPL\n", 1, "ticker"),
        (b"ticker,ticker\nAAPL,AAPL\n", 1, "ticker"),
        (b"ticker\n", 2, "data row"),
        (b"ticker\nAAPL\n\n", 3, "CSV fields"),
        (b"ticker\nAAPL\n \n", 3, "valid ticker"),
        (b"ticker\nAAPL\nBRK/B\n", 3, "valid ticker"),
        (b'ticker\nAAPL\n"MSFT\n', 3, "malformed CSV"),
        (b"ticker\nAAPL\nMSFT,extra\n", 3, "CSV fields"),
        (b"ticker\nAAPL\n\xff\n", 3, "invalid UTF-8"),
    ],
)
def test_csv_reports_exact_invalid_row(
    tmp_path: Path,
    content: bytes,
    row: int,
    reason: str,
) -> None:
    path = tmp_path / "bad.csv"
    path.write_bytes(content)
    with pytest.raises(ValueError, match=rf"bad.csv: row {row}: .*{reason}"):
        normalize_tickers(["MSFT"], path)


def _file_args(path: Path, command: str) -> Namespace:
    return cli._parser().parse_args(
        [*command.split(), "--ticker-file", str(path)]
    )


def test_csv_historical_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _empty_price_evidence(tmp_path, monkeypatch)
    path = tmp_path / "tickers.csv"
    path.write_text("ticker\nGOOGL\n", encoding="utf-8")
    command = (
        "plan --historical --venue XNAS --start 2025-12-01 --end 2025-12-05"
    )
    inputs, selections = cli._selected_inputs(_file_args(path, command), NOW)
    assert [(item.symbol, item.status) for item in selections] == [
        ("GOOGL", "RAW_ONLY_CALENDAR_APPROVAL")
    ]
    assert [
        window.window.symbol for window in daily.plan_daily(inputs).work
    ] == ["GOOGL"]


def test_csv_edit_invalidates_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _empty_price_evidence(tmp_path, monkeypatch)
    path = tmp_path / "tickers.csv"
    path.write_text("ticker\nMSFT\n", encoding="utf-8")
    args = _file_args(
        path, "execute --ticker AAPL --ready-through 2026-12-10 --run-id csv"
    )
    initial, _ = cli._selected_inputs(args, NOW)
    args.approve = cli._fingerprint(daily.plan_daily(initial))
    path.write_text("ticker\n msft \nAAPL\n", encoding="utf-8")
    equivalent, _ = cli._selected_inputs(args, NOW)
    assert cli._fingerprint(daily.plan_daily(equivalent)) == args.approve
    path.write_text("ticker\nGOOGL\n", encoding="utf-8")
    args.venue = "XNAS"
    edited, _ = cli._selected_inputs(args, NOW)
    with pytest.raises(ValueError, match="exact manifest digest"):
        cli._execute(daily.plan_daily(edited), args)


def test_csv_preserves_interrupted_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _empty_price_evidence(tmp_path, monkeypatch)
    path = tmp_path / "tickers.csv"
    path.write_text("ticker\nMSFT\nAAPL\n", encoding="utf-8")
    inputs, selected = cli._selected_inputs(
        _file_args(path, "plan --budget 2"), NOW
    )
    assert [item.symbol for item in selected] == ["MSFT", "AAPL"]
    prior = daily.plan_daily(inputs)
    with daily._execution_lock(inputs.destination) as state:
        daily._write_intent(state, b'["interrupted", "daily-XNAS-AAPL"]')
    restarted = daily.plan_daily(inputs)
    assert restarted.work == prior.work
    assert restarted.uncertain_attempt
    assert cli._fingerprint(restarted) != cli._fingerprint(prior)


def test_no_ticker_options_still_use_cohort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        cli, "_operate_cohort", lambda args, now: len(cli.ROSTER)
    )
    assert cli._operate(cli._parser().parse_args(["plan"]), NOW) == len(
        cli.ROSTER
    )
