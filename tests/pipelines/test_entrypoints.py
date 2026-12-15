"""Operational adapters preserve domain calls and never write audit inputs."""

from hashlib import sha256
import json
import sqlite3
from stock_radar.pipelines import historical_ingestion, data_quality


def test_historical_scope_is_delegated_without_changing_explicit_options(
    monkeypatch,
):
    calls = []
    monkeypatch.setattr(
        historical_ingestion,
        "ingestion_main",
        lambda args: calls.append(args) or 7,
    )
    assert historical_ingestion.main(["plan", "--ticker", "AAPL"]) == 7
    assert calls == [["plan", "--ticker", "AAPL", "--historical"]]
    historical_ingestion.main(["plan", "--historical"])
    assert calls[-1].count("--historical") == 1


def test_quality_reads_persisted_values_without_modifying_database(
    tmp_path, capsys
):
    path = tmp_path / "audit.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE stock_prices(ticker TEXT,session_date TEXT,research_pit_status TEXT)"
        )
        connection.execute(
            "INSERT INTO stock_prices VALUES ('AAPL','2026-01-02','PIT_ASSUMED')"
        )
    before = sha256(path.read_bytes()).hexdigest()
    assert data_quality.main(["--database", str(path)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["counts"]["stock_prices"] == 1
    assert report["research_pit_classifications"]["stock_prices"] == {
        "PIT_ASSUMED": 1
    }
    assert report["coverage"][0]["first_date"] == "2026-01-02"
    assert report["integrity"] == ["ok"]
    assert sha256(path.read_bytes()).hexdigest() == before


def test_missing_private_database_is_reported_without_creating_it(
    tmp_path, capsys
):
    path = tmp_path / "missing.sqlite"
    assert data_quality.main(["--database", str(path)]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "unavailable"
    assert not path.exists()


def test_daily_dry_run_is_independent_of_private_calendar_files(
    tmp_path, monkeypatch, capsys
):
    import stock_radar.ingestion.daily_ingestion as service

    def unavailable_calendar(mic):
        raise AssertionError("dry-run must not read private calendars")

    monkeypatch.setattr(service, "_calendar", unavailable_calendar)
    assert service.main(["dry-run"]) == 0
    report = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert report["label"] == "SYNTHETIC_OFFLINE_INGESTION_DEMO"
    assert report["mocked_attempts"] == report["central_raw_runs"] == 11
    assert report["canonical"] == 1
    assert report["missing_after"] == 0
    assert report["outcomes"] == ["RECONCILED"] * 11
