"""Isolated NVDA acceptance with mocked provider HTTP and real persistence."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
import sqlite3

import pytest

import stock_radar.ingestion.daily_ingestion as cli
import stock_radar.ingestion.daily_price_runner as daily
from stock_radar.ingestion.contracts.filing_record import SecPrimaryDocument
from stock_radar.ingestion.contracts.http_responses import HttpResponse
from stock_radar.ingestion.contracts.massive_reference import (
    DatedTickerReference,
    NVDA_ACCEPTANCE_ID,
)
from stock_radar.ingestion.contracts.ingestion_requests import IngestionRequest
from stock_radar.ingestion.contracts.provider_types import Scope
from stock_radar.ingestion.persistence.financial_readback import (
    FinancialFilter,
    read_financial_facts,
    read_sec_filings,
)
from stock_radar.ingestion.persistence.sqlite_store import SqliteCanonicalStore
from stock_radar.ingestion.raw_capture.sec_admission import (
    SecAdmissionSelection,
)
from stock_radar.ingestion.raw_capture.sqlite_store import read_raw_archive
from stock_radar.ingestion.sec_evidence_plan import (
    SecEvidencePolicy,
    plan_sec_issuer_evidence,
)
from stock_radar.ingestion.ticker_selection import resolve_tickers
from stock_radar.ingestion.transport.http_transport import TransportError
from test_googl_acceptance import (
    CLOCK,
    DAILY_FIRST,
    DAILY_LAST,
    HIST_FIRST,
    HIST_LAST,
    _acquire,
    _assert_sec_admission,
    _execute_plan,
    _point,
    _prices,
    _reference_request,
    _reference_response,
    _sec_facts,
    _sec_request,
    _sec_root,
    fixture_commit_clock,
)

CIK = "0001045810"
SYMBOL = "NVDA"
ACCESSION = "0001045810-26-999999"


def _nvda_body(response: HttpResponse) -> HttpResponse:
    return replace(
        response,
        body=response.body.replace(b"0001652044", CIK.encode())
        .replace(b"GOOGL", b"NVDA")
        .replace(b"Alphabet Inc. Class A", b"NVIDIA Corporation"),
    )


def _capture_references(path: Path) -> None:
    for day in (HIST_FIRST, HIST_LAST, DAILY_LAST):
        target = DatedTickerReference(
            SYMBOL, day, NVDA_ACCEPTANCE_ID, "XNAS", "USD", "CS", CIK
        )
        payload, transport = _acquire(
            path,
            _reference_request(target),
            _nvda_body(_reference_response(day)),
        )
        assert transport.requests[0].page.url == target.page.url
        assert any(
            payload in row.receipt.raw_payload_ids
            for row in read_raw_archive(path)
        )


def _inputs(command: str) -> daily.DailyInputs:
    args = cli._parser().parse_args([*command.split(), "--ticker", SYMBOL])
    return cli._selected_inputs(args, CLOCK)[0]


def test_nvda_cli_reference_history_and_incremental(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reference = tmp_path / "nvda-reference.sqlite"
    _capture_references(reference)
    (identity,) = resolve_tickers(
        (SYMBOL,), {}, (reference,), DAILY_LAST, None
    )
    assert (identity.cik, identity.mic, identity.security_type) == (
        CIK,
        "XNAS",
        "CS",
    )
    assert cli._selected_cik(identity, CLOCK)[0] == CIK
    _isolated_evidence(tmp_path, monkeypatch)
    historical = _inputs(
        "plan --historical --start 2025-12-01 --end 2026-11-30"
    )
    _check_historical(historical)
    incremental = _inputs("plan")
    _check_incremental(incremental)
    _check_price_admission(incremental, tmp_path)
    assert all(SYMBOL not in group.split() for group in cli.ROSTER.values())


def _isolated_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calendars = cli._calendar("XNAS"), cli._historical_calendar("XNAS")
    monkeypatch.setattr(cli, "_calendar", lambda mic: calendars[0])
    monkeypatch.setattr(cli, "_historical_calendar", lambda mic: calendars[1])
    monkeypatch.setattr(cli, "EVIDENCE", tmp_path.resolve())
    tmp_path.chmod(0o700)


def _check_historical(inputs: daily.DailyInputs) -> None:
    plan = daily.plan_daily(inputs)
    (work,) = plan.work
    assert len(work.window.sessions) == 251
    assert (
        str(cli._manifest(plan)["urls"]).find(
            "/NVDA/range/1/day/2025-12-01/2026-11-30"
        )
        >= 0
    )
    response = _nvda_body(_prices(work.window.sessions))
    result = _execute_plan(plan, "nvda-history", [response])
    assert result.results[0].status == "RECONCILED"
    (run,) = read_raw_archive(inputs.destination)
    assert run.batch and run.batch.payloads[0].response.body == response.body
    assert not daily.plan_daily(inputs).work


def _check_incremental(inputs: daily.DailyInputs) -> None:
    plan = daily.plan_daily(inputs)
    assert len(plan.work) == 8
    responses = [
        _nvda_body(_prices((DAILY_FIRST,))),
        TransportError("fixture"),
    ]
    first = _execute_plan(plan, "nvda-interrupted", responses)
    assert [row.status for row in first.results[:2]] == [
        "RECONCILED",
        "FAILED",
    ]
    pending = daily.plan_daily(inputs)
    assert len(pending.work) == 7
    replay = _execute_plan(
        pending,
        "nvda-recovery",
        [_nvda_body(_prices(row.window.sessions)) for row in pending.work],
    )
    assert all(row.status == "RECONCILED" for row in replay.results)
    assert not daily.plan_daily(inputs).work


def _check_price_admission(inputs: daily.DailyInputs, tmp_path: Path) -> None:
    db = tmp_path / "isolated.sqlite"
    store = SqliteCanonicalStore(db)
    request = _last_price_request(inputs.destination)
    args = (
        inputs.targets[0],
        inputs.destination,
        request.run_id,
        request.request_id,
        db,
    )
    assert daily.admit_daily_capture(*args, ()) is None
    point = replace(_point(DAILY_LAST), source_symbol=SYMBOL)
    receipt = daily.admit_daily_capture(*args, (point,))
    assert receipt is not None and receipt == daily.admit_daily_capture(
        *args, (point,)
    )
    stored = store.read_assessment(receipt.assessment_ids[0])
    assert stored.disposition.available_at is None


def _last_price_request(path: Path) -> IngestionRequest:
    return next(
        row.request
        for row in read_raw_archive(path)
        if row.request.start_date == DAILY_LAST
    )


def _nvda_sec_response(scope: Scope) -> HttpResponse:
    return _nvda_body(_sec_root() if scope is Scope.FILINGS else _sec_facts())


def _sec_capture(path: Path, scope: Scope, name: str) -> str:
    base = _sec_request(scope, name)
    request = replace(base, request=replace(base.request, ciks=(CIK,)))
    payload, _ = _acquire(path, request, _nvda_sec_response(scope))
    return payload


def test_nvda_sec_admission_views_and_primary_document(
    tmp_path: Path,
    fixture_commit_clock: None,
) -> None:
    db = tmp_path / "isolated.sqlite"
    store = SqliteCanonicalStore(db)
    root = _sec_capture(db, Scope.FILINGS, "nvda-root")
    facts = _sec_capture(db, Scope.FINANCIAL_FACTS, "nvda-facts")
    _check_discovered_document(db)
    filing = SecAdmissionSelection(
        CIK, HIST_FIRST, HIST_LAST, root, root, ACCESSION, 0
    )
    fact = replace(
        filing,
        source_payload_id=facts,
        fact_branch=("us-gaap", "Assets", "USD"),
    )
    _assert_sec_admission(store, db, "nvda-filing", filing)
    _check_metric_replay(store, fact)
    _check_relational_reads(db, root, facts)


def _check_metric_replay(
    store: SqliteCanonicalStore,
    fact: SecAdmissionSelection,
) -> None:
    receipt = store.commit_archived_financial_metrics(
        "nvda-facts", fact, frozenset({"Assets"})
    )
    assert receipt == store.commit_archived_financial_metrics(
        "nvda-facts", fact, frozenset({"Assets"})
    )

    saved = store.read_assessment(receipt.assessment_ids[0])
    assert saved.sec_admission is not None


def _check_discovered_document(db: Path) -> None:
    policy = SecEvidencePolicy(
        HIST_FIRST, HIST_LAST, CLOCK, timedelta(days=1), timedelta(days=30)
    )
    plan = plan_sec_issuer_evidence(CIK, policy, (db,))
    doc = next(
        item for item in plan.missing_documents if item.accession == ACCESSION
    )
    target = SecPrimaryDocument(CIK, doc.accession, doc.primary_document)
    _capture_nvda_document(db, target, doc.url)
    replanned = plan_sec_issuer_evidence(CIK, policy, (db,))
    assert doc not in replanned.missing_documents


def _capture_nvda_document(
    db: Path, target: SecPrimaryDocument, url: str
) -> None:
    base = _sec_request(Scope.FILINGS, "nvda-primary")
    request = replace(
        base.request,
        ciks=(CIK,),
        scope=Scope.PRIMARY_FILING_DOCUMENT,
        primary_document=target,
    )
    response = HttpResponse(
        200, (("content-type", "text/html"),), b"<html>fixture</html>"
    )
    _, transport = _acquire(db, replace(base, request=request), response)
    assert transport.requests[0].page.url == url


def _check_relational_reads(db: Path, root: str, facts: str) -> None:
    (fact,) = read_financial_facts(
        db, CIK, FinancialFilter(canonical_metric="assets")
    )
    (filing,) = read_sec_filings(db, CIK, ACCESSION)
    assert (fact.value, fact.unit, fact.raw_payload_id) == (
        Decimal("100"),
        "USD",
        facts,
    )
    assert fact.accession_number == filing.accession_number == ACCESSION
    assert filing.raw_payload_id == root
    assert fact.pit_status == filing.pit_status == "pit_unknown"
    assert fact.available_at is filing.available_at is None
    assert not read_financial_facts(db, CIK, as_of=CLOCK)
    assert not read_sec_filings(db, CIK, as_of=CLOCK)
    with sqlite3.connect(db) as conn:
        assert conn.execute("pragma integrity_check").fetchall() == [("ok",)]
        assert conn.execute("pragma foreign_key_check").fetchall() == []
