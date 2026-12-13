"""Exercise SEC evidence planning through scripted acquisition and raw capture."""

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone, tzinfo
from hashlib import sha256
from pathlib import Path

import pytest
from acquisition_helpers import (
    FakeClock,
    ScriptedTransport,
    json_response,
    validated_request,
)

from stock_radar.ingestion.acquisition.workflow import Acquirer
from stock_radar.ingestion.contracts.acquisition_policy import (
    AcquisitionPolicy,
)
from stock_radar.ingestion.contracts.http_responses import HttpResponse
from stock_radar.ingestion.contracts.errors import (
    AcquisitionError,
    FailureCode,
    PolicyError,
)
from stock_radar.ingestion.adapters.sec_edgar_adapter import SecEdgarAdapter
from stock_radar.ingestion.contracts.filing_record import SecPrimaryDocument
from stock_radar.ingestion.contracts.ingestion_requests import ValidatedInput
from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.contracts.raw_capture import (
    RawBatchUnavailableError,
)
from stock_radar.ingestion.contracts.security_master import (
    IdentityEvidence,
    SecurityMaster,
)
from stock_radar.ingestion.normalization.sec.filing_records import (
    normalize_sec_filing_records,
)
from stock_radar.ingestion.raw_capture.sqlite_store import (
    SqliteRawStore,
    read_sec_inventory_archive,
)
from stock_radar.ingestion.raw_capture.workflow import capture_raw
from stock_radar.ingestion.sec_evidence_plan import (
    FilingDocument,
    FilingRegime,
    LocalDocumentEvidence,
    SecEvidencePolicy,
    SecHistoryAuthorization,
    SecTarget,
    plan_sec_evidence,
    plan_sec_issuer_evidence,
)

CIK = "0000320193"
FIRST = date(2025, 10, 1)
LAST = date(2026, 1, 8)
CLOCK = datetime(2026, 1, 8, tzinfo=timezone.utc)
POLICY = SecEvidencePolicy(
    FIRST, LAST, CLOCK, timedelta(days=7), timedelta(days=7)
)
SYNTHETIC_EVIDENCE = IdentityEvidence(
    "fixture", "listing", "v1", "fixture-v1", FIRST, LAST
)
AAPL = SecTarget(
    "AAPL",
    FilingRegime.CORPORATE_PERIODIC,
    (
        SecurityMaster(
            "fixture-aapl",
            Provider.MASSIVE,
            "AAPL",
            "fixture-listing",
            SYNTHETIC_EVIDENCE,
            "XNAS",
            "USD",
            FIRST,
            LAST,
            CIK,
            replace(SYNTHETIC_EVIDENCE, assertion_id="issuer"),
        ),
    ),
)


@pytest.fixture(autouse=True)
def fixed_commit_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    class CommitClock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return CLOCK

    monkeypatch.setattr(
        "stock_radar.ingestion.raw_capture.sqlite_store.datetime", CommitClock
    )


def _submissions(
    forms: tuple[str, ...] = ("10-K",),
    history: tuple[dict[str, str | int], ...] = (),
) -> HttpResponse:
    count = len(forms)
    columns = {
        "form": forms,
        "accessionNumber": tuple(
            f"0000320193-25-{index:06}" for index in range(count)
        ),
        "filingDate": ("2025-12-31",) * count,
        "reportDate": ("2025-09-30", "2025-12-15", "2025-12-15")[:count],
        "primaryDocument": tuple(
            f"filing-{index}.htm" for index in range(count)
        ),
        "acceptanceDateTime": ("2025-12-31T12:00:00Z",) * count,
    }
    return json_response(
        {"cik": CIK, "filings": {"recent": columns, "files": history}}
    )


def _facts(value: int = 100, name: str = "Fixture Issuer") -> HttpResponse:
    row = {"end": "2025-09-30", "val": value, "accn": "0000320193-25-000000"}
    facts = {"us-gaap": {"Assets": {"units": {"USD": [row]}}}}
    return json_response({"cik": CIK, "entityName": name, "facts": facts})


def _capture(
    path: Path,
    name: str,
    scope: Scope,
    response: HttpResponse,
    offset: int = 0,
) -> None:
    validated = validated_request(Provider.SEC_EDGAR, scope, attempts=1)
    request = replace(
        validated.request, run_id=name, start_date=FIRST, end_date=LAST
    )
    transport = ScriptedTransport([response])
    acquirer = Acquirer(
        transport, AcquisitionPolicy(max_pages=1), FakeClock(float(offset))
    )
    result = acquirer.acquire(replace(validated, request=request))
    receipt = capture_raw(result, SqliteRawStore(path))
    assert receipt.attempt_count == 1 and len(transport.requests) == 1


def test_initial_plan_proposes_discovery_without_inventing_filings() -> None:
    plan = plan_sec_evidence(AAPL, POLICY, ())
    assert plan.status == "PLAN_ONLY" and plan.cik == CIK
    assert not (plan.filings or plan.missing_documents)
    assert [request.scope for request in plan.discovery] == [
        Scope.FILINGS,
        Scope.FINANCIAL_FACTS,
    ]


def test_existing_document_and_quarter_reused_on_repeated_days(
    tmp_path: Path,
) -> None:
    path = tmp_path / "raw.sqlite"
    _capture(path, "filings", Scope.FILINGS, _submissions(("10-Q",)))
    _capture(path, "facts", Scope.FINANCIAL_FACTS, _facts(), offset=60)
    initial = plan_sec_evidence(AAPL, POLICY, (path,))
    (document,) = initial.missing_documents
    evidence = _local_document(tmp_path, document)
    first = plan_sec_evidence(AAPL, POLICY, (path,), (evidence, evidence))
    next_day = replace(POLICY, as_of=CLOCK + timedelta(days=1))
    assert first == plan_sec_evidence(AAPL, next_day, (path,), (evidence,))
    assert first.reuse_documents == (evidence,)
    assert not (first.discovery or first.missing_documents)
    assert len(first.filings) == 1


def test_new_accession_and_amendment_detected_by_discovery(
    tmp_path: Path,
) -> None:
    path = tmp_path / "raw.sqlite"
    _capture(path, "first", Scope.FILINGS, _submissions())
    _capture(path, "facts", Scope.FINANCIAL_FACTS, _facts(), offset=60)
    response = _submissions(("10-K", "10-Q", "10-Q/A"))
    _capture(path, "later", Scope.FILINGS, response, offset=120)
    plan = plan_sec_evidence(AAPL, POLICY, (path,))
    assert len(plan.filings) == 4 and len(plan.missing_documents) == 3
    assert {row.form for row in plan.filings} == {"10-K", "10-Q", "10-Q/A"}
    assert {row.reported for row in plan.filings} == {
        date(2025, 9, 30),
        date(2025, 12, 15),
    }
    assert plan.filings[-1].accepted_at == datetime(
        2025, 12, 31, 12, tzinfo=timezone.utc
    )
    assert not hasattr(plan.filings[-1], "available_at")
    assert [work.reason for work in plan.discovery] == [
        "NEW_ACCESSION_OBSERVED"
    ]


def test_company_facts_preserves_observations_and_detects_changes(
    tmp_path: Path,
) -> None:
    path = tmp_path / "raw.sqlite"
    responses = (_facts(), _facts(), _facts(name="Envelope only"), _facts(101))
    for index, response in enumerate(responses):
        _capture(
            path,
            f"snapshot-{index}",
            Scope.FINANCIAL_FACTS,
            response,
            offset=index,
        )
    plan = plan_sec_evidence(AAPL, POLICY, (path, path))
    changes = tuple(snapshot.change for snapshot in plan.facts)
    assert changes == (
        "INITIAL",
        "UNCHANGED_BYTES",
        "UNCHANGED_FACTS",
        "CHANGED_FACTS",
    )
    assert len({snapshot.facts_digest for snapshot in plan.facts}) == 2
    assert plan == plan_sec_evidence(AAPL, POLICY, (path,))


def test_interrupted_history_remains_open_and_canonical_handoff_stays_blocked(
    tmp_path: Path,
) -> None:
    path = tmp_path / "raw.sqlite"
    descriptor = {
        "name": f"CIK{CIK}-submissions-001.json",
        "filingFrom": "2025-10-01",
        "filingTo": "2025-11-01",
        "filingCount": 8,
    }
    _capture(
        path, "interrupted", Scope.FILINGS, _submissions(history=(descriptor,))
    )
    plan = plan_sec_evidence(AAPL, POLICY, (path,))
    assert len(plan.filings) == len(plan.pending_history) == 1
    assert plan.discovery[0].reason == "HISTORY_PENDING"
    assert plan.audit_runs[0].error_code == "page_limit"
    store = SqliteRawStore(path)
    with pytest.raises(RawBatchUnavailableError):
        normalize_sec_filing_records(store, "interrupted", "request-2")


def test_company_facts_remains_incomplete_for_canonical_handoff(
    tmp_path: Path,
) -> None:
    path = tmp_path / "raw.sqlite"
    _capture(path, "facts", Scope.FINANCIAL_FACTS, _facts())
    plan = plan_sec_evidence(AAPL, POLICY, (path,))
    assert len(plan.facts) == 1
    with pytest.raises(RawBatchUnavailableError):
        SqliteRawStore(path).load_complete_batch("facts", "request-2")


@pytest.mark.parametrize(
    "target, expected",
    [
        (
            SecTarget("AMZN", FilingRegime.CORPORATE_PERIODIC),
            "CIK_IDENTITY_BLOCKED",
        ),
        (SecTarget("SPY"), "FILING_REGIME_BLOCKED"),
        (
            SecTarget("SPY", FilingRegime.FUND_TRUST),
            "FUND_PERIODIC_FORMS_OUT_OF_SCOPE",
        ),
        (
            SecTarget("SPY", FilingRegime.CORPORATE_PERIODIC),
            "FILING_REGIME_BLOCKED",
        ),
    ],
)
def test_unknown_cik_and_spy_do_not_trigger_corporate_discovery(
    target: SecTarget,
    expected: str,
) -> None:
    plan = plan_sec_evidence(target, POLICY, ())
    assert plan.status == expected
    assert not (plan.discovery or plan.missing_documents)


def test_partial_issuer_identity_interval_blocks(tmp_path: Path) -> None:
    record = replace(
        AAPL.verified_assertions[0], effective_from=date(2025, 12, 1)
    )
    target = replace(AAPL, verified_assertions=(record,))
    result = plan_sec_evidence(target, POLICY, (tmp_path / "missing.sqlite",))
    assert result.status == "CIK_IDENTITY_BLOCKED"
    assert not result.discovery


def test_unverified_local_document_does_not_suppress_a_gap(
    tmp_path: Path,
) -> None:
    raw = tmp_path / "raw.sqlite"
    _capture(raw, "filing", Scope.FILINGS, _submissions())
    (key,) = plan_sec_evidence(AAPL, POLICY, (raw,)).missing_documents
    artifact = tmp_path / "local.htm"
    artifact.write_bytes(b"unexpected")
    unchecked = LocalDocumentEvidence(key, key.url, artifact, "0" * 64)
    plan = plan_sec_evidence(AAPL, POLICY, (raw,), (unchecked,))
    assert plan.status == "EVIDENCE_BLOCKED"
    assert not plan.reuse_documents


def test_repeated_copy_does_not_duplicate_inventory(tmp_path: Path) -> None:
    path = tmp_path / "raw.sqlite"
    copy = tmp_path / "copy.sqlite"
    _capture(path, "filing", Scope.FILINGS, _submissions())
    copy.write_bytes(path.read_bytes())
    one = plan_sec_evidence(AAPL, POLICY, (path,))
    both = plan_sec_evidence(AAPL, POLICY, (copy, path))
    assert both == one
    assert len(both.filings) == len(both.missing_documents) == 1


def test_stale_discovery_does_not_duplicate_existing_document_work(
    tmp_path: Path,
) -> None:
    path = tmp_path / "raw.sqlite"
    _capture(path, "filing", Scope.FILINGS, _submissions())
    _capture(path, "facts", Scope.FINANCIAL_FACTS, _facts())
    plan = plan_sec_evidence(AAPL, POLICY, (path,))
    (document,) = plan.missing_documents
    known = _local_document(tmp_path, document)
    stale = plan_sec_evidence(
        AAPL,
        replace(POLICY, as_of=CLOCK + timedelta(days=8)),
        (path,),
        (known,),
    )
    assert stale.reuse_documents == (known,) and not stale.missing_documents
    assert {work.scope for work in stale.discovery} == {
        Scope.FILINGS,
        Scope.FINANCIAL_FACTS,
    }


def _local_document(path: Path, key: FilingDocument) -> LocalDocumentEvidence:
    data = b"<html>approved local document fixture</html>"
    artifact = path / "document.htm"
    artifact.write_bytes(data)
    return LocalDocumentEvidence(
        key, key.url, artifact, sha256(data).hexdigest()
    )


def test_bad_database_cannot_trigger_refresh(tmp_path: Path) -> None:
    archive = tmp_path / "corrupt.sqlite"
    archive.write_bytes(b"not sqlite")
    result = plan_sec_evidence(AAPL, POLICY, (archive,))
    assert result.status == "EVIDENCE_BLOCKED"
    assert not result.discovery
    assert archive.read_bytes() == b"not sqlite"


def test_explicit_cik_reuses_raw_inventory_without_security_attribution(
    tmp_path: Path,
) -> None:
    raw = tmp_path / "raw.sqlite"
    _capture(
        raw, "filing", Scope.FILINGS, _submissions(("10-K", "10-Q", "10-Q/A"))
    )
    _capture(raw, "facts", Scope.FINANCIAL_FACTS, _facts(), offset=60)
    before = sha256(raw.read_bytes()).hexdigest()
    issuer = plan_sec_issuer_evidence(CIK, POLICY, (raw, raw))
    bound = plan_sec_evidence(AAPL, POLICY, (raw,))
    assert issuer == bound and issuer.status == "PLAN_ONLY"
    assert len(issuer.missing_documents) == 3 and len(issuer.facts) == 1
    assert not issuer.discovery
    assert all(
        row.cik == CIK and not hasattr(row, "security_id")
        for row in issuer.filings
    )
    blocked = plan_sec_evidence(
        replace(AAPL, verified_assertions=()), POLICY, (raw,)
    )
    assert blocked.status == "CIK_IDENTITY_BLOCKED"
    assert sha256(raw.read_bytes()).hexdigest() == before


def test_explicit_cik_isolation_and_fail_closed(tmp_path: Path) -> None:
    raw = tmp_path / "raw.sqlite"
    _capture(raw, "filing", Scope.FILINGS, _submissions())
    unrelated = plan_sec_issuer_evidence("0000000042", POLICY, (raw,))
    assert not unrelated.filings and not unrelated.audit_runs
    assert all(work.cik == "0000000042" for work in unrelated.discovery)
    for invalid in ("AAPL", "320193", "0000000000"):
        blocked = plan_sec_issuer_evidence(invalid, POLICY, (raw,))
        assert (
            blocked.status == "CIK_IDENTITY_BLOCKED" and not blocked.discovery
        )


AAPL_DOCUMENTS = (
    ("0000320193-25-000079", "aapl-20250927.htm"),
    ("0000320193-26-000006", "aapl-20251227.htm"),
    ("0000320193-26-000013", "aapl-20260328.htm"),
    ("0000320193-26-000020", "aapl-20260627.htm"),
    ("0000320193-26-000026", "aapl-20260926.htm"),
)
HTML = HttpResponse(
    200, (("content-type", "text/html"),), b"<!DOCTYPE html><p>raw\r\n"
)


def _document_request(
    target: SecPrimaryDocument, run: str = "filing-html"
) -> ValidatedInput:
    original = validated_request(Provider.SEC_EDGAR, Scope.FILINGS, attempts=1)
    request = replace(
        original.request,
        scope=Scope.PRIMARY_FILING_DOCUMENT,
        primary_document=target,
        run_id=run,
    )
    return replace(original, request=request)


@pytest.mark.parametrize("accession, filename", AAPL_DOCUMENTS)
def test_aapl_html_capture_round_trip(
    tmp_path: Path, accession: str, filename: str
) -> None:
    target = SecPrimaryDocument(CIK, accession, filename)
    validated = _document_request(target)
    transport = ScriptedTransport([HTML])
    result = Acquirer(
        transport, AcquisitionPolicy(max_pages=1), FakeClock()
    ).acquire(validated)
    store = SqliteRawStore(tmp_path / "raw.sqlite")
    receipt = capture_raw(result, store)
    assert capture_raw(result, store) == receipt
    batch = store.load_complete_batch(receipt.run_id, receipt.request_id)
    assert batch.request == validated.request
    (payload,) = batch.payloads
    assert payload.response.body == HTML.body
    assert payload.reference.sha256 == sha256(HTML.body).hexdigest()
    assert payload.reference.page.url == target.url
    assert len(transport.requests) == receipt.attempt_count == 1
    assert not receipt.pending


@pytest.mark.parametrize(
    "cik, accession, filename",
    [
        ("320193", "0000320193-26-000026", "aapl.htm"),
        (CIK, "000032019326000026", "aapl.htm"),
        (CIK, "0000320193-26-000026", "../aapl.htm"),
        (CIK, "0000320193-26-000026", "aapl.htm?x=1"),
    ],
)
def test_invalid_document_targets(
    cik: str, accession: str, filename: str
) -> None:
    with pytest.raises(ValueError):
        SecPrimaryDocument(cik, accession, filename)


@pytest.mark.parametrize(
    "old, new",
    [
        ("www.sec.gov", "data.sec.gov"),
        ("https:", "http:"),
        ("/320193/", "/42/"),
        ("32019326000026", "32019326000027"),
        ("aapl-20260926.htm", "wrong.htm"),
        (".htm", ".htm?next=x"),
    ],
)
def test_document_adapter_checks_exact_route(old: str, new: str) -> None:
    target = SecPrimaryDocument(CIK, *AAPL_DOCUMENTS[-1])
    validated = _document_request(target)
    adapter = SecEdgarAdapter()
    (page,) = adapter.plan(validated)
    wrong = replace(page, url=page.url.replace(old, new))
    with pytest.raises(AcquisitionError):
        adapter.inspect(wrong, HTML, validated)


def test_document_requires_exact_cik_and_one_attempt() -> None:
    request = _document_request(SecPrimaryDocument(CIK, *AAPL_DOCUMENTS[-1]))
    with pytest.raises(PolicyError):
        replace(request.request, ciks=("0000000001",))
    with pytest.raises(PolicyError):
        SecEdgarAdapter().plan(
            replace(request, config=replace(request.config, max_attempts=2))
        )


def _capture_document(
    path: Path, target: SecPrimaryDocument, response: HttpResponse, run: str
) -> None:
    transport = ScriptedTransport([response])
    acquirer = Acquirer(transport, AcquisitionPolicy(max_pages=1), FakeClock())
    result = acquirer.acquire(_document_request(target, run))
    receipt = capture_raw(result, SqliteRawStore(path))
    assert receipt.attempt_count == len(transport.requests) == 1


@pytest.mark.parametrize(
    "failure",
    [
        HttpResponse(
            302, (("location", "https://www.sec.gov/other"),), b"redirect"
        ),
        replace(HTML, body_complete=False),
    ],
)
def test_failed_document_remains_planned_until_verified_capture(
    tmp_path: Path, failure: HttpResponse
) -> None:
    raw = tmp_path / "raw.sqlite"
    _capture(raw, "metadata", Scope.FILINGS, _submissions())
    before = plan_sec_issuer_evidence(CIK, POLICY, (raw,))
    (key,) = before.missing_documents
    target = SecPrimaryDocument(key.cik, key.accession, key.primary_document)
    _capture_document(raw, target, failure, "failed-document")
    assert plan_sec_issuer_evidence(CIK, POLICY, (raw,)).missing_documents == (
        key,
    )
    _capture_document(raw, target, HTML, "verified-document")
    after = plan_sec_issuer_evidence(CIK, POLICY, (raw,))
    assert after == plan_sec_issuer_evidence(CIK, POLICY, (raw, raw))
    assert not after.missing_documents and len(after.captured_documents) == 1
    with pytest.raises(ValueError):
        normalize_sec_filing_records(
            SqliteRawStore(raw), "verified-document", "request-2"
        )


@pytest.fixture
def history_parent(tmp_path: Path) -> tuple[Path, SecHistoryAuthorization]:
    path = tmp_path / "history.sqlite"
    descriptor = {
        "name": f"CIK{CIK}-submissions-001.json",
        "filingFrom": "2025-10-01",
        "filingTo": "2025-11-01",
        "filingCount": 1,
    }
    _capture(
        path, "parent", Scope.FILINGS, _submissions(history=(descriptor,))
    )
    (run,) = read_sec_inventory_archive(path)
    (parent,) = run.inspected_pages
    (page,) = run.run.receipt.pending
    assert run.run.receipt.error_code == "page_limit"
    return path, SecHistoryAuthorization(parent.reference, page, page.url)


def _history_input(run: str = "history", attempts: int = 1) -> ValidatedInput:
    validated = validated_request(
        Provider.SEC_EDGAR, Scope.FILINGS, attempts=attempts
    )
    request = replace(
        validated.request, run_id=run, start_date=FIRST, end_date=LAST
    )
    return replace(validated, request=request)


def _history_response() -> HttpResponse:
    return json_response(
        {
            "form": ["10-Q/A"],
            "accessionNumber": ["0000320193-25-000001"],
            "filingDate": ["2025-10-15"],
            "reportDate": ["2025-09-30"],
            "primaryDocument": ["history.htm"],
            "acceptanceDateTime": ["2025-10-15T12:00:00Z"],
        }
    )


def test_direct_history_uses_only_verified_url(
    history_parent: tuple[Path, SecHistoryAuthorization],
) -> None:
    path, approval = history_parent
    transport = ScriptedTransport([_history_response()])
    acquirer = Acquirer(transport, AcquisitionPolicy(max_pages=1), FakeClock())
    result = acquirer.acquire_sec_history(_history_input(), approval, (path,))
    assert [req.page for req in transport.requests] == [approval.page]
    assert result.attempt_count == result.page_count == 1
    assert result.traversal_complete and not result.requested_window_verified
    receipt = capture_raw(result, SqliteRawStore(path))
    assert receipt.error_code == "window_unverified"
    plan = plan_sec_issuer_evidence(CIK, POLICY, (path,))
    assert not plan.pending_history
    assert {row.form for row in plan.filings} == {"10-K", "10-Q/A"}
    assert {item.error_code for item in plan.audit_runs} == {
        "page_limit",
        "window_unverified",
    }
    with pytest.raises(PolicyError, match="already has stored evidence"):
        acquirer.acquire_sec_history(
            _history_input("second"), approval, (path,)
        )


@pytest.mark.parametrize(
    "change",
    [
        {"url": "https://example.com/CIK0000320193-submissions-001.json"},
        {
            "url": "https://data.sec.gov/other/CIK0000320193-submissions-001.json"
        },
        {
            "url": "https://data.sec.gov/submissions/CIK0000320193-submissions-002.json"
        },
        {
            "url": "https://data.sec.gov/submissions/CIK0000320193-submissions-001.json?x=1"
        },
        {"identifier": "0000789019"},
        {"filing_from": date(2025, 10, 2)},
        {"expected_count": 2},
    ],
)
def test_unadvertised_or_mismatched_history_fails_before_http(
    history_parent: tuple[Path, SecHistoryAuthorization],
    change: dict[str, object],
) -> None:
    path, approval = history_parent
    page = replace(approval.page, **change)
    changed = replace(approval, page=page, approved_url=page.url)
    transport = ScriptedTransport([])
    with pytest.raises(PolicyError):
        Acquirer(transport).acquire_sec_history(
            _history_input(), changed, (path,)
        )
    assert not transport.requests


def test_unapproved_url_or_retry_budget_is_rejected(
    history_parent: tuple[Path, SecHistoryAuthorization],
) -> None:
    path, approval = history_parent
    transport = ScriptedTransport([])
    acquirer = Acquirer(transport)
    with pytest.raises(PolicyError, match="approved scope"):
        acquirer.acquire_sec_history(
            _history_input(), replace(approval, approved_url=""), (path,)
        )
    with pytest.raises(PolicyError, match="approved scope"):
        acquirer.acquire_sec_history(
            _history_input(attempts=2), approval, (path,)
        )
    assert not transport.requests


def test_missing_or_corrupt_root_blocks_before_http(
    history_parent: tuple[Path, SecHistoryAuthorization],
) -> None:
    path, approval = history_parent
    transport = ScriptedTransport([])
    acquirer = Acquirer(transport)
    with pytest.raises(PolicyError, match="parent is unavailable"):
        acquirer.acquire_sec_history(_history_input(), approval, ())
    original = path.read_bytes()
    assert b"filings" in original and b"filingCount" in original
    path.write_bytes(original.replace(b"filingCount", b"filingXount", 1))
    with pytest.raises(PolicyError, match="could not be verified"):
        acquirer.acquire_sec_history(_history_input(), approval, (path,))
    assert not transport.requests


@pytest.fixture
def failed_history_parent(
    history_parent: tuple[Path, SecHistoryAuthorization],
) -> tuple[Path, SecHistoryAuthorization]:
    path, approval = history_parent
    transport = ScriptedTransport([json_response({}, 429)])
    acquirer = Acquirer(transport, AcquisitionPolicy(max_pages=1), FakeClock())
    initial = acquirer.acquire_sec_history(_history_input(), approval, (path,))
    receipt = capture_raw(initial, SqliteRawStore(path))
    assert receipt.status.value == "failed" and receipt.attempt_count == 1
    assert plan_sec_issuer_evidence(CIK, POLICY, (path,)).pending_history == (
        approval.page,
    )
    return path, approval


def test_failed_history_preserved_and_missing_page_can_resume(
    failed_history_parent: tuple[Path, SecHistoryAuthorization],
) -> None:
    path, approval = failed_history_parent
    transport = ScriptedTransport([_history_response()])
    acquirer = Acquirer(transport, AcquisitionPolicy(max_pages=1), FakeClock())
    with pytest.raises(PolicyError, match="identity is already stored"):
        acquirer.acquire_sec_history(_history_input(), approval, (path,))
    resumed = acquirer.acquire_sec_history(
        _history_input("resume"), approval, (path,)
    )
    capture_raw(resumed, SqliteRawStore(path))
    assert [request.page for request in transport.requests] == [approval.page]
    assert [
        run.run.receipt.status.value
        for run in read_sec_inventory_archive(path)
    ].count("failed") == 2


def test_history_response_still_requires_declared_filing_count(
    history_parent: tuple[Path, SecHistoryAuthorization],
) -> None:
    path, approval = history_parent
    transport = ScriptedTransport(
        [json_response({"accessionNumber": [], "filingDate": []})]
    )
    result = Acquirer(transport).acquire_sec_history(
        _history_input(), approval, (path,)
    )
    assert result.error is FailureCode.INCOMPLETE and result.page_count == 0
    assert len(transport.requests) == 1


def test_late_filing_discovery_reuses_facts_snapshot(tmp_path: Path) -> None:
    path = tmp_path / "raw.sqlite"
    _capture(path, "facts", Scope.FINANCIAL_FACTS, _facts(), offset=60)
    _capture(path, "later", Scope.FILINGS, _submissions(), offset=120)
    plan = plan_sec_evidence(AAPL, POLICY, (path,))
    assert not plan.discovery
    assert len(plan.missing_documents) == 1
    assert plan.facts[0].reported_accessions == frozenset(
        {"0000320193-25-000000"}
    )
