"""Exercise validation without real credentials or live HTTP."""

import json
from pathlib import Path

import pytest
from acquisition_helpers import FakeClock, ScriptedTransport, json_response
from quality.test_price_bars import _STAMP

from stock_radar.ingestion.contracts.http_responses import HttpResponse

from stock_radar.ingestion import validation_runner as runner
from stock_radar.ingestion.contracts.provider_config import ProviderConfig
from stock_radar.ingestion.contracts.provider_types import Provider
from stock_radar.ingestion.contracts.raw_capture import (
    RawBatchUnavailableError,
)
from stock_radar.ingestion.persistence.sqlite_store import SqliteCanonicalStore
from stock_radar.ingestion.raw_capture.sqlite_store import SqliteRawStore


def _assertion(
    symbol: str = "BRK.B",
    start: str = "2026-01-05",
    end: str = "2026-01-16",
    identity: str = "fixture-listing",
) -> dict[str, object]:
    bounds = {"effective_from": start, "effective_to": end}
    return {
        **bounds,
        "provider": "massive",
        "source_symbol": symbol,
        "security_id": identity,
        "source_identity": identity,
        "exchange": "XNYS",
        "currency": "USD",
        "listing_evidence": {
            **bounds,
            "authority": "fixture-authority",
            "assertion_id": identity,
            "revision": "v1",
            "evidence_reference": "fixture-evidence:v1",
        },
    }


def _manifest(
    path: Path, *assertions: dict[str, object], kind: str = "fixture"
) -> Path:
    path.write_text(
        json.dumps({"evidence_kind": kind, "assertions": assertions})
    )
    return path


def _arguments(
    tmp_path: Path, *symbols: str, manifest: Path | None = None
) -> list[str]:
    arguments = ["--db", str(tmp_path / "validation.sqlite")]
    if symbols:
        arguments.extend(("--symbols", *symbols))
    if manifest is not None:
        arguments.extend(("--manifest", str(manifest)))
    return arguments


def _forbid_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("preflight touched live configuration or transport")

    monkeypatch.setattr(runner, "_live_config", forbidden)
    monkeypatch.setattr(runner, "UrllibTransport", forbidden)


def test_missing_manifest_blocks_initial_symbols_without_transport(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_execution(monkeypatch)
    assert runner.main(_arguments(tmp_path)) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "BLOCKED"
    assert [row["symbol"] for row in report["securities"]] == [
        "AAPL",
        "MSFT",
        "GOOGL",
        "BRK.B",
        "META",
    ]
    assert {row["reason"] for row in report["securities"]} == {
        "missing_identity_manifest"
    }
    assert not (tmp_path / "validation.sqlite").exists()


@pytest.mark.parametrize(
    ("symbol", "assertions", "status"),
    [
        ("MISSING", [_assertion()], "BLOCKED"),
        ("BRK.B", [_assertion()], "PASS"),
        ("BRK/B", [_assertion()], "BLOCKED"),
        (
            "BRK.B",
            [_assertion(end="2026-01-09"), _assertion(start="2026-01-11")],
            "BLOCKED",
        ),
        (
            "BRK.B",
            [_assertion(), _assertion(identity="fixture-competitor")],
            "BLOCKED",
        ),
        (
            "BRK.B",
            [
                _assertion(),
                _assertion(
                    start="2026-01-10",
                    end="2026-01-10",
                    identity="fixture-competitor",
                ),
            ],
            "BLOCKED",
        ),
    ],
)
def test_preflight_identity_resolution(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    symbol: str,
    assertions: list[dict[str, object]],
    status: str,
) -> None:
    _forbid_execution(monkeypatch)
    manifest = _manifest(tmp_path / "assertions.json", *assertions)
    code = runner.main(_arguments(tmp_path, symbol, manifest=manifest))
    assert code == (0 if status == "PASS" else 2)
    assert json.loads(capsys.readouterr().out)["status"] == status
    assert not (tmp_path / "validation.sqlite").exists()


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        (["--start", "2026-02-02"], "invalid_symbol_or_date_window"),
        (["--rate", "0"], "invalid_request_budget"),
        (["--attempts", "4"], "invalid_request_budget"),
        (["--pages", "3"], "invalid_request_budget"),
        (["--rate", "synthetic-secret-marker"], "invalid_arguments"),
    ],
)
def test_bad_preflight_configuration_is_sanitized(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
    reason: str,
) -> None:
    assert runner.main(_arguments(tmp_path) + extra) == 2
    output = capsys.readouterr().out
    assert json.loads(output)["reason"] == reason
    assert "synthetic-secret-marker" not in output


@pytest.mark.parametrize(
    ("kind", "approval", "symbol"),
    [
        ("fixture", True, "BRK.B"),
        ("caller-approved", False, "BRK.B"),
        ("caller-approved", True, "MISSING"),
    ],
)
def test_cli_cannot_reach_live_without_all_gates(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    approval: bool,
    symbol: str,
) -> None:
    _forbid_execution(monkeypatch)
    manifest = _manifest(tmp_path / "assertions.json", _assertion(), kind=kind)
    args = _arguments(tmp_path, symbol, manifest=manifest) + ["--mode", "live"]
    if approval:
        args.append("--approve-live")
    assert runner.main(args) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "BLOCKED"
    assert not (tmp_path / "validation.sqlite").exists()


def test_output_path_never_opens_existing_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "validation.sqlite"
    path.write_text("synthetic contents")
    assert runner.main(_arguments(tmp_path)) == 2
    assert (
        json.loads(capsys.readouterr().out)["reason"] == "unsafe_database_path"
    )
    assert path.read_text() == "synthetic contents"


def _scripted_plan(
    tmp_path: Path, *symbols: str, extra: tuple[str, ...] = ()
) -> runner.ValidationPlan:
    manifest = _manifest(
        tmp_path / "assertions.json",
        *(
            _assertion(symbol, identity=f"fixture-{symbol}")
            for symbol in symbols
        ),
    )
    options = runner._parser().parse_args(
        _arguments(tmp_path, *symbols, manifest=manifest) + list(extra)
    )
    return runner.preflight(options)


def _scripted_config(plan: runner.ValidationPlan) -> ProviderConfig:
    return ProviderConfig(
        Provider.MASSIVE,
        plan.rate,
        api_key="scripted-placeholder",
        max_attempts=plan.attempts,
    )


def _price_response() -> HttpResponse:
    row = {
        "t": _STAMP + 3 * 86400000,
        "o": 10,
        "h": 11,
        "l": 10,
        "c": 11,
        "v": 1,
    }
    return json_response({"status": "OK", "ticker": "BRK.B", "results": [row]})


def test_scripted_verified_run(tmp_path: Path) -> None:
    plan = _scripted_plan(tmp_path, "BRK.B")
    transport = ScriptedTransport([_price_response()])
    (report,) = runner._run_validation(
        plan, _scripted_config(plan), transport, FakeClock()
    )
    assert report["status"] == "PASS" and report["readback_matches"] is True
    assert report["quality"] == {"INVALID": 0, "PIT_UNKNOWN": 1}
    assert len(transport.requests) == 1
    reopened = SqliteCanonicalStore(plan.database)
    audit = reopened.read_write("security-1")
    assert len(audit.assessment_ids) == 1
    row = reopened.read_assessment(audit.assessment_ids[0])
    assert row.candidate.source_symbol == "BRK.B"
    assert row.disposition.available_at is None


def test_retry_ceiling_retains_failed_raw_and_stops_before_next_symbol(
    tmp_path: Path,
) -> None:
    plan = _scripted_plan(tmp_path, "AAPL", "MSFT", extra=("--attempts", "2"))
    response = json_response(
        {"marker": "sentinel-private-response"}, status=503
    )
    transport = ScriptedTransport([response, response])
    failed, deferred = runner._run_validation(
        plan, _scripted_config(plan), transport, FakeClock()
    )
    assert failed["status"] == "FAIL" and deferred["status"] == "DEFERRED"
    assert (
        failed["attempts"]
        == failed["raw_payloads"]
        == len(transport.requests)
        == 2
    )
    assert failed["responses"] == [503, 503]
    assert "sentinel-private-response" not in repr(failed)
    _assert_raw_gate(plan.database)


def _assert_raw_gate(path: Path) -> None:
    with pytest.raises(
        RawBatchUnavailableError, match="complete raw run is unavailable"
    ):
        SqliteRawStore(path).load_complete_batch("validation", "security-1")


def test_page_ceiling_retains_partial_capture(tmp_path: Path) -> None:
    plan = _scripted_plan(tmp_path, "BRK.B", extra=("--pages", "1"))
    url = (
        "https://api.massive.com/v2/aggs/ticker/BRK.B/range/1/day/"
        "2026-01-05/2026-01-16?cursor=fixture"
    )
    response = json_response({"status": "OK", "results": [], "next_url": url})
    transport = ScriptedTransport([response])
    (report,) = runner._run_validation(
        plan, _scripted_config(plan), transport, FakeClock()
    )
    assert report["status"] == "FAIL"
    assert report["reason"] == "page_limit"
    assert report["raw_payloads"] == len(transport.requests) == 1
    _assert_raw_gate(plan.database)


@pytest.mark.parametrize(
    ("location", "key", "value"),
    [
        ("manifest", "unexpected", "synthetic-private-marker"),
        ("assertion", "schema_version", 999),
        ("assertion", "schema_version", True),
        ("assertion", "unexpected", "synthetic-private-marker"),
        ("assertion", "listing_evidence", ["synthetic-private-marker"]),
        ("assertion", "issuer_evidence", ["synthetic-private-marker"]),
        ("listing_evidence", "unexpected", "synthetic-private-marker"),
        ("issuer_evidence", "unexpected", "synthetic-private-marker"),
        ("listing_evidence", "open_ended", True),
        ("issuer_evidence", "open_ended", True),
        ("listing_evidence", "effective_from", "2026-01-17"),
        ("issuer_evidence", "effective_to", "2026-01-12"),
    ],
)
def test_malformed_manifest_fails_closed_before_any_live_setup(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    location: str,
    key: str,
    value: object,
) -> None:
    _forbid_execution(monkeypatch)
    manifest = tmp_path / "assertions.json"
    manifest.write_text(json.dumps(_manifest_with_field(location, key, value)))
    arguments = _arguments(tmp_path, "BRK.B", manifest=manifest)
    assert runner.main([*arguments, "--mode", "live", "--approve-live"]) == 2
    report = capsys.readouterr().out
    assert json.loads(report)["status"] == "BLOCKED"
    assert json.loads(report)["reason"] == "invalid_identity_manifest"
    assert "synthetic-private-marker" not in report
    assert not (tmp_path / "validation.sqlite").exists()


def _manifest_with_field(
    location: str, key: str, value: object
) -> dict[str, object]:
    assertion = _assertion()
    listing = dict(assertion["listing_evidence"])
    issuer = {**listing, "authority": "fixture-issuer"}
    assertion.update(
        listing_evidence=listing,
        issuer_evidence=issuer,
        issuer_cik="0000001234",
    )
    manifest = {"evidence_kind": "caller-approved", "assertions": [assertion]}
    targets = {
        "manifest": manifest,
        "assertion": assertion,
        "listing_evidence": listing,
        "issuer_evidence": issuer,
    }
    targets[location][key] = value
    return manifest


def test_complete_manifest_preserves_supported_optional_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_execution(monkeypatch)
    manifest = _manifest(
        tmp_path / "assertions.json", _optional_evidence_assertion()
    )
    options = runner._parser().parse_args(
        _arguments(tmp_path, "BRK.B", manifest=manifest)
    )
    plan = runner.preflight(options)
    (record,) = plan.assertions
    assert plan.ready
    assert record.schema_version == 1
    assert record.effective_to is None
    assert record.evidence.open_ended
    assert record.evidence.provider is Provider.MASSIVE
    assert record.issuer_cik == "0000001234"
    assert record.issuer_evidence is not None
    assert record.issuer_evidence.provider is Provider.SEC_EDGAR
    assert record.issuer_evidence.evidence_reference == "fixture-evidence:v1"


def _optional_evidence_assertion() -> dict[str, object]:
    assertion = _assertion()
    listing = dict(assertion["listing_evidence"])
    listing.update(open_ended=True, effective_to=None, provider="massive")
    issuer = {
        **listing,
        "authority": "fixture-issuer",
        "provider": "sec_edgar",
    }
    assertion.update(
        effective_to=None,
        schema_version=1,
        listing_evidence=listing,
        issuer_cik="0000001234",
        issuer_evidence=issuer,
    )
    return assertion
