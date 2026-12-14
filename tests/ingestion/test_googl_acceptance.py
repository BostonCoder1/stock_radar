"""GOOGL-only acceptance fixtures exercise the existing ingestion interfaces."""

from dataclasses import replace
from datetime import date, datetime, time, timezone, tzinfo
from pathlib import Path
import sqlite3

import pytest

from acquisition_helpers import (
    FakeClock,
    ScriptedTransport,
    json_response,
    validated_request,
)
import stock_radar.ingestion.daily_price_runner as daily
from stock_radar.ingestion.contracts.ingestion_requests import IngestionRequest
from stock_radar.ingestion.acquisition.workflow import Acquirer
from stock_radar.ingestion.contracts.acquisition_policy import (
    AcquisitionPolicy,
)
from stock_radar.ingestion.contracts.errors import PolicyError
from stock_radar.ingestion.contracts.filing_record import SecPrimaryDocument
from stock_radar.ingestion.sec_evidence_plan import (
    SecEvidencePolicy,
    plan_sec_issuer_evidence,
)
from stock_radar.ingestion.contracts.http_responses import HttpResponse
from stock_radar.ingestion.contracts.ingestion_requests import ValidatedInput
from stock_radar.ingestion.contracts.massive_reference import (
    DatedTickerReference,
    GOOGL_ACCEPTANCE_ID,
)
from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.contracts.security_master import (
    IdentityEvidence,
    SecurityMaster,
)
from stock_radar.ingestion.daily_ingestion import ROSTER, _calendar
from stock_radar.ingestion.normalization.sec.admission import (
    normalize_archived_sec_row,
)
from stock_radar.ingestion.persistence.price_readback import (
    _historical_calendar,
)
from stock_radar.ingestion.persistence.sqlite_store import SqliteCanonicalStore
from stock_radar.ingestion.price_session_coverage import (
    PlanningPolicy,
    PriceScope,
    load_sessions,
    plan_price_sessions,
)
from stock_radar.ingestion.raw_capture.sec_admission import (
    SecAdmissionSelection,
)
from stock_radar.ingestion.raw_capture.sqlite_store import (
    SqliteRawStore,
    read_raw_archive,
)
from stock_radar.ingestion.raw_capture.workflow import capture_raw
from stock_radar.ingestion.transport.http_transport import TransportError

SYMBOL = "GOOGL"
CIK = "0001652044"
HIST_FIRST = date(2025, 12, 1)
HIST_LAST = date(2026, 11, 30)
DAILY_FIRST = date(2026, 12, 1)
DAILY_LAST = date(2026, 12, 10)
CLOCK = datetime(2026, 12, 11, 7, tzinfo=timezone.utc)
COMMON = ("XNAS", "USD", "CS", CIK)
ACCESSION = "0001652044-26-999999"


def _acquire(
    path: Path, request: ValidatedInput, response: HttpResponse
) -> tuple[str, ScriptedTransport]:
    transport = ScriptedTransport([response])
    result = Acquirer(
        transport, AcquisitionPolicy(max_pages=1), FakeClock()
    ).acquire(request)
    receipt = capture_raw(result, SqliteRawStore(path))
    assert receipt.attempt_count == receipt.page_count == 1
    return receipt.raw_payload_ids[0], transport


def _reference(
    day: date, run_id: str = GOOGL_ACCEPTANCE_ID
) -> DatedTickerReference:
    return DatedTickerReference(SYMBOL, day, run_id, *COMMON)


def _reference_request(target: DatedTickerReference) -> ValidatedInput:
    seeded = validated_request(attempts=1)
    request = replace(
        seeded.request,
        scope=Scope.TICKER_REFERENCE,
        symbols=(target.symbol,),
        run_id=target.authorization_id,
        request_id=target.request_id,
        start_date=target.requested_date,
        end_date=target.requested_date,
        ticker_reference=target,
    )
    return ValidatedInput(request, seeded.config)


def _reference_response(day: date) -> HttpResponse:
    return json_response(
        dict(
            status="OK",
            results=dict(
                ticker=SYMBOL,
                date=day.isoformat(),
                primary_exchange="XNAS",
                currency_name="usd",
                type="CS",
                cik=CIK,
                name="Alphabet Inc. Class A",
                share_class_figi="BBG000000001",
                composite_figi="BBG000000002",
            ),
        )
    )


@pytest.mark.parametrize("day", (HIST_FIRST, HIST_LAST, DAILY_LAST))
def test_googl_reference_capture(tmp_path: Path, day: date) -> None:
    path = tmp_path / "reference.sqlite"
    payload, transport = _acquire(
        path, _reference_request(_reference(day)), _reference_response(day)
    )
    (run,) = read_raw_archive(path)
    assert (
        run.batch and run.batch.payloads[0].reference.raw_payload_id == payload
    )
    assert (
        transport.requests[0].page.url
        == f"https://api.massive.com/v3/reference/tickers/{SYMBOL}?date={day}"
    )


def test_scoped_reference_does_not_expand_production_roster() -> None:
    assert SYMBOL not in {
        x for group in ROSTER.values() for x in group.split()
    }
    with pytest.raises(PolicyError, match="outside approved cohort"):
        _reference(HIST_FIRST, "regular-production")
    with pytest.raises(PolicyError, match="acceptance scope"):
        _reference(DAILY_FIRST)
    with pytest.raises(PolicyError, match="acceptance scope"):
        DatedTickerReference("AAPL", HIST_FIRST, GOOGL_ACCEPTANCE_ID, *COMMON)
    with pytest.raises(PolicyError, match="acceptance scope"):
        replace(_reference(HIST_FIRST), expected_cik="0000320193")


def _bar_time(day: date) -> int:
    return (
        int(
            datetime.combine(
                day, time(5 if day < date(2026, 12, 7) else 2), timezone.utc
            ).timestamp()
        )
        * 1000
    )


def _prices(days: tuple[date, ...]) -> HttpResponse:
    return json_response(
        dict(
            status="OK",
            ticker=SYMBOL,
            adjusted=False,
            results=[
                dict(t=_bar_time(day), o=10, h=12, l=9, c=11, v=100)
                for day in days
            ],
        )
    )


@pytest.fixture
def historical(tmp_path: Path) -> tuple[Path, daily.DailyTarget]:
    cal = _historical_calendar("XNAS")
    if not cal.dates.path.is_file():
        pytest.skip("licensed project exchange calendar unavailable")
    days = tuple(s.day for s in load_sessions(cal))
    assert len(days) == 251
    seed = validated_request(attempts=1)
    request = replace(
        seed.request,
        symbols=(SYMBOL,),
        start_date=HIST_FIRST,
        end_date=HIST_LAST,
    )
    archive = tmp_path / "history.sqlite"
    _, transport = _acquire(
        archive, ValidatedInput(request, seed.config), _prices(days)
    )
    _check_history_url(transport)
    return archive, daily.DailyTarget(
        PriceScope(SYMBOL, "XNAS", HIST_FIRST, HIST_LAST), cal
    )


def _check_history_url(transport: ScriptedTransport) -> None:
    assert transport.requests[0].page.url.endswith(
        "/GOOGL/range/1/day/2025-12-01/2026-11-30?adjusted=false&sort=asc&limit=5000"
    )


def _point(day: date) -> SecurityMaster:
    proof = IdentityEvidence(
        "fixture", "googl-point", "v1", "fixture-googl", day, day
    )
    return SecurityMaster(
        "fixture-googl",
        Provider.MASSIVE,
        SYMBOL,
        "fixture-class-a",
        proof,
        "XNAS",
        "USD",
        day,
        day,
    )


def test_historical_point_admission_and_raw_reuse(
    tmp_path: Path,
    historical: tuple[Path, daily.DailyTarget],
) -> None:
    archive, target = historical
    policy = PlanningPolicy(CLOCK, HIST_LAST, HIST_FIRST, DAILY_LAST, 1, 1)
    coverage = plan_price_sessions(
        target.scope, target.calendar, policy, (archive,)
    )
    assert not (coverage.missing or coverage.windows)
    assert len(coverage.captures[0].covered) == 251
    (run,) = read_raw_archive(archive)
    _check_point_admission(tmp_path, target, archive, run.request, HIST_FIRST)


def _check_point_admission(
    tmp_path: Path,
    target: daily.DailyTarget,
    archive: Path,
    request: IngestionRequest,
    day: date,
) -> None:
    db = tmp_path / "central.sqlite"
    store = SqliteCanonicalStore(db)
    args = target, archive, request.run_id, request.request_id, db
    assert daily.admit_daily_capture(*args, ()) is None
    assert len(read_raw_archive(db)) == 1
    bindings = (_point(day),)
    receipt = daily.admit_daily_capture(*args, bindings)
    assert (
        receipt is not None
        and daily.admit_daily_capture(*args, bindings) == receipt
    )
    (assessment_id,) = receipt.assessment_ids
    stored = store.read_assessment(assessment_id)
    assert stored.disposition.available_at is None
    assert stored.disposition.classification.value == "pit_unknown"


def _daily_inputs(path: Path) -> daily.DailyInputs:
    cal = _calendar("XNAS")
    if not cal.dates.path.is_file():
        pytest.skip("project incremental exchange calendar unavailable")
    target = daily.DailyTarget(
        PriceScope(SYMBOL, "XNAS", DAILY_FIRST, DAILY_LAST), cal
    )
    policy = PlanningPolicy(CLOCK, DAILY_LAST, HIST_FIRST, DAILY_LAST, 8, 8)
    return daily.DailyInputs((target,), policy, path, 5, single_session=True)


def _execute_plan(
    plan: daily.DailyPlan,
    run_id: str,
    responses: list[HttpResponse | TransportError],
) -> daily.DailyResult:
    config = validated_request(attempts=1).config
    transport = ScriptedTransport(responses)
    return daily.execute_daily(
        plan,
        daily.ExecutionApproval(plan, run_id),
        config,
        transport_factory=lambda: transport,
        clock=FakeClock(),
    )


def test_daily_restart_reuses_committed_googl_capture(tmp_path: Path) -> None:
    inputs = _daily_inputs(tmp_path.resolve() / "daily.sqlite")
    plan = daily.plan_daily(inputs)
    assert not plan.blocked and len(plan.work) == 8
    _interrupt_daily(plan)
    pending = daily.plan_daily(inputs)
    assert (
        len(pending.work) == 7 and pending.work[0].window.start > DAILY_FIRST
    )
    _finish_daily(pending)
    _check_daily_replay(inputs, tmp_path)


def _check_daily_replay(inputs: daily.DailyInputs, tmp_path: Path) -> None:
    settled = daily.plan_daily(inputs)
    assert (
        not settled.work
        and _execute_plan(settled, "googl-repeat", []).http_attempts == 0
    )
    successful = [
        run for run in read_raw_archive(inputs.destination) if run.batch
    ]
    assert len(successful) == 8
    last = next(
        run.request
        for run in successful
        if run.request.start_date == DAILY_LAST
    )
    _check_point_admission(
        tmp_path, inputs.targets[0], inputs.destination, last, DAILY_LAST
    )


def _interrupt_daily(plan: daily.DailyPlan) -> None:
    first = _execute_plan(
        plan,
        "googl-first",
        [_prices((DAILY_FIRST,)), TransportError("fixture interruption")],
    )
    assert first.http_attempts == 2
    assert [r.status for r in first.results[:2]] == ["RECONCILED", "FAILED"]


def _finish_daily(pending: daily.DailyPlan) -> None:
    later = _execute_plan(
        pending,
        "googl-recovery",
        [_prices(r.window.sessions) for r in pending.work],
    )
    assert later.http_attempts == 7 and all(
        r.status == "RECONCILED" for r in later.results
    )


def _sec_request(scope: Scope, name: str) -> ValidatedInput:
    seed = validated_request(Provider.SEC_EDGAR, scope, attempts=1)
    return replace(
        seed,
        request=replace(
            seed.request,
            run_id=name,
            ciks=(CIK,),
            start_date=HIST_FIRST,
            end_date=HIST_LAST,
        ),
    )


def _sec_root() -> HttpResponse:
    columns = dict(
        accessionNumber=[ACCESSION, "0001652044-26-999998"],
        form=["10-K", "10-Q"],
        filingDate=[HIST_FIRST.isoformat(), HIST_LAST.isoformat()],
        reportDate=["2025-09-30", "2026-09-30"],
        acceptanceDateTime=["2025-12-01T12:00:00Z", "2026-11-30T12:00:00Z"],
        primaryDocument=["fixture-10k.htm", "fixture-10q.htm"],
    )
    return json_response(dict(cik=CIK, filings=dict(recent=columns, files=[])))


def _sec_facts() -> HttpResponse:
    row = dict(
        val=100,
        end="2025-09-30",
        filed=HIST_FIRST.isoformat(),
        accn=ACCESSION,
        form="10-K",
    )
    return json_response(
        dict(cik=CIK, facts={"us-gaap": {"Assets": {"units": {"USD": [row]}}}})
    )


def test_explicit_cik_sec_acquisition_and_canonical_proof(
    tmp_path: Path,
) -> None:
    db = tmp_path / "central.sqlite"
    store = SqliteCanonicalStore(db)
    root, _ = _acquire(db, _sec_request(Scope.FILINGS, "root"), _sec_root())
    facts, _ = _acquire(
        db, _sec_request(Scope.FINANCIAL_FACTS, "facts"), _sec_facts()
    )
    filing = SecAdmissionSelection(
        CIK, HIST_FIRST, HIST_LAST, root, root, ACCESSION, 0
    )
    observation = replace(
        filing,
        source_payload_id=facts,
        fact_branch=("us-gaap", "Assets", "USD"),
    )
    _assert_sec_admission(store, db, "googl-filing", filing)
    _assert_sec_admission(store, db, "googl-fact", observation)
    with sqlite3.connect(db) as conn:
        assert conn.execute("pragma integrity_check").fetchall() == [("ok",)]
        assert conn.execute("pragma foreign_key_check").fetchall() == []


def _assert_sec_admission(
    store: SqliteCanonicalStore,
    db: Path,
    identifier: str,
    selection: SecAdmissionSelection,
) -> None:
    row = normalize_archived_sec_row(selection, (db,))
    receipt = store.commit_archived_sec(identifier, row.proof)
    assert receipt == store.commit_archived_sec(identifier, row.proof)
    (key,) = receipt.assessment_ids
    saved = store.read_assessment(key)
    assert saved.candidate == row.record and saved.sec_admission == row.proof
    assert saved.disposition.available_at is None
    assert saved.disposition.classification.value == "pit_unknown"


@pytest.fixture
def fixture_commit_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    class CommitClock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return CLOCK

    monkeypatch.setattr(
        "stock_radar.ingestion.raw_capture.sqlite_store.datetime", CommitClock
    )


def test_sec_primary_documents_are_discovered_and_reused(
    tmp_path: Path,
    fixture_commit_clock: None,
) -> None:
    from datetime import timedelta

    db = tmp_path / "sources.sqlite"
    _acquire(db, _sec_request(Scope.FILINGS, "root"), _sec_root())
    policy = SecEvidencePolicy(
        HIST_FIRST, HIST_LAST, CLOCK, timedelta(days=1), timedelta(days=30)
    )
    pending = plan_sec_issuer_evidence(CIK, policy, (db,))
    assert len(pending.missing_documents) == 2
    for doc in pending.missing_documents:
        _capture_document(
            db,
            SecPrimaryDocument(doc.cik, doc.accession, doc.primary_document),
        )
    settled = plan_sec_issuer_evidence(CIK, policy, (db,))
    assert (
        not settled.missing_documents and len(settled.captured_documents) == 2
    )


def _capture_document(path: Path, doc: SecPrimaryDocument) -> None:
    seed = _sec_request(Scope.FILINGS, doc.accession)
    request = replace(
        seed.request, scope=Scope.PRIMARY_FILING_DOCUMENT, primary_document=doc
    )
    original = HttpResponse(
        200,
        (("content-type", "text/html"),),
        b"<!doctype html><p>GOOGL fixture</p>",
    )
    _, transport = _acquire(path, replace(seed, request=request), original)
    assert transport.requests[0].page.url.endswith("/" + doc.primary_document)
