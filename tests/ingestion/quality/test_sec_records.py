"""Synthetic SEC quality checks and production coverage-gate regressions."""

import json
from dataclasses import asdict, replace
from datetime import date, datetime, timezone
from decimal import Decimal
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
from stock_radar.ingestion.contracts.filing_record import FilingRecord
from stock_radar.ingestion.contracts.financial_fact import (
    FactPeriodKind,
    FinancialFact,
)
from stock_radar.ingestion.contracts.http_requests import PageRequest
from stock_radar.ingestion.contracts.http_responses import HttpResponse
from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.contracts.quality_pit import (
    FindingCode,
    QualityPitResult,
    PriceBarProvenance,
    QualityClassification,
    QualityField,
    RecordRevisionRef,
    SourceLineageLocator,
    sec_record_revision,
)
from stock_radar.ingestion.contracts.raw_capture import (
    CommittedRawBatch,
    CommittedRawPayload,
    RawBatchUnavailableError,
    RawPayloadRef,
    RawRunReceipt,
    RawRunStatus,
)
from stock_radar.ingestion.normalization.sec.financial_facts import (
    normalize_sec_financial_facts_fixture,
)
from stock_radar.ingestion.normalization.sec.filing_records import (
    normalize_sec_filing_records_fixture,
)
from stock_radar.ingestion.quality.sec_records import (
    evaluate_financial_fact_quality,
    evaluate_financial_fact_quality_fixture,
    evaluate_filing_record_quality,
    evaluate_filing_record_quality_fixture,
    evaluate_verified_financial_fact_quality,
    evaluate_verified_filing_record_quality,
)
from stock_radar.ingestion.raw_capture.sqlite_store import SqliteRawStore
from stock_radar.ingestion.raw_capture.workflow import capture_raw

_CIK = "0000320193"
_ACCESSION = "0000320193-25-000001"
_SECOND = "0000320193-25-000002"
_SEC = Provider.SEC_EDGAR
_TIME = datetime(2026, 1, 5, tzinfo=timezone.utc)
_BASE = "https://data.sec.gov/submissions/"
_NAME = f"CIK{_CIK}-submissions-001.json"
_RECENT = PageRequest("submissions", _CIK, _BASE + f"CIK{_CIK}.json")
_FACTS = PageRequest(
    "companyfacts",
    _CIK,
    f"https://data.sec.gov/api/xbrl/companyfacts/CIK{_CIK}.json",
)
_FIRST = date(2025, 1, 1)
_LAST = date(2025, 12, 31)
_HISTORY = PageRequest(
    "submissions_history",
    _CIK,
    _BASE + _NAME,
    1,
    filing_from=_FIRST,
    filing_to=_LAST,
)


def _payload(
    request_id: str, run_id: str, page: PageRequest, body: bytes, index: int
) -> CommittedRawPayload:
    raw_id = sha256(f"{run_id}:{request_id}:{index}".encode()).hexdigest()
    ref = RawPayloadRef(
        raw_id,
        sha256(body).hexdigest(),
        len(body),
        _SEC,
        run_id,
        request_id,
        index,
        page,
        _TIME,
    )
    return CommittedRawPayload(ref, HttpResponse(200, (), body))


def _batch(
    scope: Scope,
    *pages: tuple[PageRequest, bytes],
    run_id: str = "sec-fixture",
) -> CommittedRawBatch:
    request = replace(validated_request(_SEC, scope).request, run_id=run_id)
    payloads = tuple(
        _payload(request.request_id, run_id, page, body, index)
        for index, (page, body) in enumerate(pages, 1)
    )
    receipt = _fixture_receipt(run_id, request.request_id, payloads)
    return CommittedRawBatch(request, receipt, payloads)


def _fixture_receipt(
    run_id: str,
    request_id: str,
    payloads: tuple[CommittedRawPayload, ...],
) -> RawRunReceipt:
    return RawRunReceipt(
        run_id,
        request_id,
        _SEC,
        "fixture",
        len(payloads),
        len(payloads),
        RawRunStatus.COMPLETE,
        _TIME,
        True,
        True,
        None,
        (),
        tuple(payload.reference.raw_payload_id for payload in payloads),
    )


def _fact_row(**fields: object) -> dict[str, object]:
    return {
        "end": "2025-09-30",
        "val": "EXACT_NUMBER",
        "accn": _ACCESSION,
        "filed": "2025-11-01",
        "form": "10-K",
        "fy": 2026,
        "fp": "FY",
        "frame": "CY2025Q3I",
        **fields,
    }


def _fact_batch(
    *rows: dict[str, object],
    number: str = "1234567890123456789.1234567890",
    unit: str = "USD",
    run_id: str = "sec-fixture",
) -> CommittedRawBatch:
    facts = {"us-gaap": {"Assets": {"units": {unit: list(rows)}}}}
    body = json.dumps({"cik": 320193, "facts": facts}).encode()
    body = body.replace(b'"EXACT_NUMBER"', number.encode())
    return _batch(Scope.FINANCIAL_FACTS, (_FACTS, body), run_id=run_id)


def _columns(**fields: object) -> dict[str, list[object]]:
    return {
        "accessionNumber": [_ACCESSION],
        "filingDate": ["2025-11-01"],
        "form": ["10-K"],
        "primaryDocument": ["nested/filing.htm"],
        **{name: [value] for name, value in fields.items()},
    }


def _filing_batch(
    columns: dict[str, list[object]], cik: int = 320193
) -> CommittedRawBatch:
    root = {"cik": cik, "filings": {"recent": columns, "files": []}}
    return _batch(Scope.FILINGS, (_RECENT, json.dumps(root).encode()))


def _archive_batch(
    day: date, descriptor_start: date = _FIRST
) -> CommittedRawBatch:
    descriptor = {
        "name": _NAME,
        "filingCount": 1,
        "filingFrom": descriptor_start.isoformat(),
        "filingTo": _LAST.isoformat(),
    }
    recent = {name: [] for name in _columns()}
    root = {
        "cik": 320193,
        "filings": {"recent": recent, "files": [descriptor]},
    }
    return _batch(
        Scope.FILINGS,
        (_RECENT, json.dumps(root).encode()),
        (_HISTORY, json.dumps(_columns(filingDate=day.isoformat())).encode()),
    )


@pytest.fixture
def fact() -> FinancialFact:
    (fact,) = normalize_sec_financial_facts_fixture(
        _fact_batch(_fact_row())
    ).facts
    return fact


@pytest.fixture
def filing() -> FilingRecord:
    (record,) = normalize_sec_filing_records_fixture(
        _filing_batch(_columns())
    ).records
    return record


@pytest.mark.parametrize(
    ("number", "start"),
    [
        ("0", None),
        ("-1.0001", "2025-01-01"),
        ("1234567890123456789.1234567890", None),
    ],
)
def test_fact_validates_exact_values_and_periods(
    number: str, start: str | None
) -> None:
    row = _fact_row(**({"start": start} if start is not None else {}))
    batch = _fact_batch(row, number=number)
    (fact,) = normalize_sec_financial_facts_fixture(batch).facts
    result = evaluate_financial_fact_quality_fixture(fact, batch)
    assert result.candidate is fact and fact.value == Decimal(number)
    assert result.classification is QualityClassification.PIT_UNKNOWN
    assert result.available_at is None and result.is_evaluator_issued
    assert result.provenance is PriceBarProvenance.UNVERIFIED
    assert result.revision.lineage.fact_branch == ("us-gaap", "Assets", "USD")
    assert (
        result.revision.source_revision_fingerprint
        == fact.source_revision_fingerprint
    )
    assert result.revision.lineage.record_index == fact.lineage.record_index
    assert (
        result.findings[0].code is FindingCode.SEC_FILING_CORROBORATION_MISSING
    )


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("value", Decimal("NaN"), FindingCode.INVALID_DECIMAL),
        ("value", Decimal("Infinity"), FindingCode.INVALID_DECIMAL),
        (
            "period_kind",
            FactPeriodKind.DURATION,
            FindingCode.INVALID_SEC_PERIOD,
        ),
        ("period_start", _FIRST, FindingCode.INVALID_SEC_PERIOD),
        ("issuer_cik", "0000000000", FindingCode.INVALID_SEC_IDENTITY),
    ],
)
def test_fact_defensively_checks_canonical_fields(
    fact: FinancialFact,
    field: str,
    value: object,
    code: FindingCode,
) -> None:
    malformed = replace(fact)
    object.__setattr__(malformed, field, value)
    result = evaluate_financial_fact_quality(malformed)
    assert result.classification is QualityClassification.INVALID
    assert result.candidate is malformed
    assert result.findings[0].code is code


def test_reversed_duration_is_invalid() -> None:
    batch = _fact_batch(_fact_row(start="2025-01-01"))
    (fact,) = normalize_sec_financial_facts_fixture(batch).facts
    object.__setattr__(fact, "period_start", _LAST)
    assert (
        evaluate_financial_fact_quality(fact).findings[0].code
        is FindingCode.INVALID_SEC_PERIOD
    )


def _other_capture(
    batch: CommittedRawBatch, field: str, value: str
) -> CommittedRawBatch:
    (payload,) = batch.payloads
    reference = replace(payload.reference, **{field: value})
    request = batch.request
    if field != "raw_payload_id":
        request = replace(request, **{field: value})
    payloads = (replace(payload, reference=reference),)
    receipt = _fixture_receipt(request.run_id, request.request_id, payloads)
    return CommittedRawBatch(request, receipt, payloads)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("run_id", "other-run"),
        ("request_id", "other-request"),
        ("raw_payload_id", "f" * 64),
    ],
)
def test_unrelated_sec_capture_is_unsupported(
    fact: FinancialFact, filing: FilingRecord, field: str, value: str
) -> None:
    facts = _other_capture(_fact_batch(_fact_row()), field, value)
    filings = _other_capture(_filing_batch(_columns()), field, value)
    assert normalize_sec_financial_facts_fixture(facts).facts
    assert normalize_sec_filing_records_fixture(filings).records
    results = (
        evaluate_financial_fact_quality_fixture(fact, facts),
        evaluate_filing_record_quality_fixture(filing, filings),
    )
    for result, candidate in zip(results, (fact, filing), strict=True):
        assert result.candidate is candidate
        assert result.classification is QualityClassification.PIT_UNKNOWN
        assert result.provenance is PriceBarProvenance.UNVERIFIED
        assert result.available_at is None
        codes = {finding.code for finding in result.findings}
        assert FindingCode.RAW_CONTEXT_UNSUPPORTED in codes
        assert FindingCode.SEC_SOURCE_MISMATCH not in codes


def test_fact_locator_cannot_point_to_a_different_row(
    fact: FinancialFact,
) -> None:
    candidate = replace(fact, lineage=replace(fact.lineage, record_index=1))
    batch = _fact_batch(_fact_row(), _fact_row(accn=_SECOND))
    result = evaluate_financial_fact_quality_fixture(candidate, batch)
    assert result.classification is QualityClassification.INVALID
    assert result.provenance is PriceBarProvenance.UNVERIFIED
    assert result.revision.lineage.record_index == 1
    assert result.findings[0].code is FindingCode.SEC_SOURCE_MISMATCH
    assert result.findings[0].field is QualityField.ACCESSION


@pytest.mark.parametrize(
    ("field", "value", "location"),
    [
        ("issuer_cik", "0000001234", QualityField.ISSUER_CIK),
        ("accession_number", _SECOND, QualityField.ACCESSION),
        ("original_unit", "shares", QualityField.UNIT),
        ("taxonomy", "ifrs-full", QualityField.SOURCE_BRANCH),
        ("concept", "Liabilities", QualityField.SOURCE_BRANCH),
        (
            "source_revision_fingerprint",
            "v1:" + "e" * 64,
            QualityField.REVISION,
        ),
    ],
)
def test_fact_source_comparison_detects_conditional_mismatch(
    fact: FinancialFact,
    field: str,
    value: str,
    location: QualityField,
) -> None:
    candidate = replace(fact)
    object.__setattr__(candidate, field, value)
    result = evaluate_financial_fact_quality_fixture(
        candidate, _fact_batch(_fact_row())
    )
    assert result.classification is QualityClassification.INVALID
    assert result.provenance is PriceBarProvenance.UNVERIFIED
    assert any(
        f.code is FindingCode.SEC_SOURCE_MISMATCH and f.field is location
        for f in result.findings
    )


def test_facts_keep_distinct_accessions_amendments_and_revisions() -> None:
    rows = (
        _fact_row(),
        _fact_row(accn=_SECOND, form="10-K/A"),
        _fact_row(val=-42),
    )
    batch = _fact_batch(*rows)
    facts = normalize_sec_financial_facts_fixture(batch).facts
    results = tuple(
        evaluate_financial_fact_quality_fixture(fact, batch) for fact in facts
    )
    assert facts[1].form_type == "10-K/A"
    _assert_revisions_retained(results)


@pytest.mark.parametrize(
    ("columns", "cik"),
    [
        (_columns(form="10-Q"), 320193),
        (_columns(filingDate="2025-11-02"), 320193),
    ],
)
def test_fixture_corroboration_flags_disagreement(
    fact: FinancialFact,
    columns: dict[str, list[object]],
    cik: int,
) -> None:
    filing_batch = _filing_batch(columns, cik)
    result = evaluate_financial_fact_quality_fixture(
        fact,
        _fact_batch(_fact_row()),
        filing_batch=filing_batch,
    )
    assert result.classification is QualityClassification.INVALID
    assert result.provenance is PriceBarProvenance.UNVERIFIED
    assert (
        result.findings[0].code
        is FindingCode.SEC_FILING_CORROBORATION_MISMATCH
    )
    (filing,) = normalize_sec_filing_records_fixture(filing_batch).records
    assert result.corroborating_filing_revisions == (
        sec_record_revision(filing),
    )
    assert result.revision == sec_record_revision(fact)


def test_fixture_corroboration_does_not_choose_latest(
    fact: FinancialFact,
) -> None:
    columns = {name: values * 2 for name, values in _columns().items()}
    columns["filingDate"][1] = "2025-11-02"
    result = evaluate_financial_fact_quality_fixture(
        fact, _fact_batch(_fact_row()), filing_batch=_filing_batch(columns)
    )
    assert result.classification is QualityClassification.PIT_UNKNOWN
    assert (
        result.findings[0].code
        is FindingCode.SEC_FILING_CORROBORATION_UNSUPPORTED
    )
    assert len(result.corroborating_filing_revisions) == 2


@pytest.mark.parametrize("report_date", [None, "2025-09-30"])
def test_corroboration_preserves_capture_and_revision_identity(
    fact: FinancialFact, report_date: str | None
) -> None:
    first = _filing_batch(_columns(filingDate="2025-11-02"))
    second = _filing_batch(
        _columns(filingDate="2025-11-02", reportDate=report_date or "")
    )
    second = _other_capture(second, "request_id", "other-request")
    second = _other_capture(second, "run_id", "other-run")
    second = _other_capture(second, "raw_payload_id", "f" * 64)
    (left,), (right,) = (
        evaluate_financial_fact_quality_fixture(
            fact, _fact_batch(_fact_row()), filing_batch=batch
        ).corroborating_filing_revisions
        for batch in (first, second)
    )
    assert left.source_record_key == right.source_record_key
    assert (
        left.source_revision_fingerprint == right.source_revision_fingerprint
    ) is (report_date is None)
    assert left.lineage != right.lineage
    assert right.lineage.raw_payload_id == "f" * 64


def test_filing_evidence_order_deduplication_and_issuance(
    fact: FinancialFact,
) -> None:
    columns = {name: values * 2 for name, values in _columns().items()}
    columns["filingDate"][1] = "2025-11-02"
    result = evaluate_financial_fact_quality_fixture(
        fact, _fact_batch(_fact_row()), filing_batch=_filing_batch(columns)
    )
    first, second = result.corroborating_filing_revisions
    copy = replace(
        result, corroborating_filing_revisions=(second, first, second)
    )
    assert copy.corroborating_filing_revisions == (first, second)
    assert result.is_evaluator_issued and not copy.is_evaluator_issued
    assert copy.provenance is PriceBarProvenance.UNVERIFIED
    assert copy.available_at is None


@pytest.mark.parametrize("unrelated", [False, True])
def test_no_filing_evidence_without_matching_accession(
    fact: FinancialFact, unrelated: bool
) -> None:
    batch = (
        _filing_batch(_columns(accessionNumber=_SECOND)) if unrelated else None
    )
    result = evaluate_financial_fact_quality_fixture(
        fact, _fact_batch(_fact_row()), filing_batch=batch
    )
    assert result.classification is QualityClassification.PIT_UNKNOWN
    assert result.corroborating_filing_revisions == ()
    assert (
        result.findings[0].code is FindingCode.SEC_FILING_CORROBORATION_MISSING
    )


@pytest.fixture(params=["fact", "filing"])
def sec_revision(
    request: pytest.FixtureRequest, fact: FinancialFact, filing: FilingRecord
) -> RecordRevisionRef:
    return sec_record_revision(fact if request.param == "fact" else filing)


def test_sec_revision_serializes_canonical_namespace(
    sec_revision: RecordRevisionRef,
) -> None:
    namespace = ("sec_edgar",)
    assert sec_revision.source_namespace == namespace
    assert asdict(sec_revision)["source_namespace"] == namespace
    assert "source_namespace=('sec_edgar',)" in repr(sec_revision)


@pytest.mark.parametrize(
    "namespace",
    [
        ("https://example.invalid/?token=synthetic-secret",),
        ("sec_edgar?token=synthetic-secret",),
        ("sec_edgar#fragment",),
        (" sec_edgar",),
        ("sec_edgar\n",),
        ("sec_companyfacts",),
        ("sec_edgar", "submissions"),
        (),
        (42,),
        ["sec_edgar"],
        {"sec_edgar": True},
        "sec_edgar",
    ],
)
def test_sec_revision_constructor_rejects_invalid_namespace(
    sec_revision: RecordRevisionRef, namespace: object
) -> None:
    with pytest.raises(ValueError) as error:
        RecordRevisionRef(
            sec_revision.record_type,
            namespace,
            sec_revision.source_record_key,
            sec_revision.source_revision_fingerprint,
            sec_revision.schema_version,
            sec_revision.lineage,
        )
    assert str(error.value) == "invalid SEC quality source namespace"


def test_sec_revision_replacement_rejects_unsafe_namespace(
    sec_revision: RecordRevisionRef,
) -> None:
    unsafe = "https://example.invalid/?token=synthetic-secret"
    with pytest.raises(ValueError) as error:
        replace(sec_revision, source_namespace=(unsafe,))
    assert str(error.value) == "invalid SEC quality source namespace"


@pytest.mark.parametrize(
    "timestamp",
    [None, "2025-11-01", "2025-11-01T20:00:00", "2025-11-01T20:00:00-04:00"],
)
def test_filing_preserves_acceptance_without_publication(
    timestamp: str | None,
) -> None:
    batch = _filing_batch(
        _columns(acceptanceDateTime=timestamp, reportDate="2025-12-01")
    )
    (record,) = normalize_sec_filing_records_fixture(batch).records
    result = evaluate_filing_record_quality_fixture(record, batch)
    assert result.findings == ()
    assert result.classification is QualityClassification.PIT_UNKNOWN
    assert result.available_at is None and result.candidate is record
    assert result.provenance is PriceBarProvenance.UNVERIFIED
    if timestamp is not None and timestamp.endswith("-04:00"):
        assert record.accepted_at == datetime(2025, 11, 2, tzinfo=timezone.utc)
    else:
        assert record.accepted_at is None


@pytest.mark.parametrize("day", [_FIRST, _LAST])
def test_historical_descriptor_inclusive_and_locator_preserved(
    day: date,
) -> None:
    batch = _archive_batch(day)
    (record,) = normalize_sec_filing_records_fixture(batch).records
    result = evaluate_filing_record_quality_fixture(record, batch)
    assert record.filing_date == day and record.report_date is None
    assert result.findings == () and result.candidate is record
    assert result.revision.lineage.sec_dataset == "submissions_history"
    assert result.revision.lineage.record_index == record.lineage.row_index
    assert (
        result.revision.lineage.raw_payload_id == record.lineage.raw_payload_id
    )


def test_mismatched_archive_descriptor_does_not_corroborate_record() -> None:
    (record,) = normalize_sec_filing_records_fixture(
        _archive_batch(_FIRST)
    ).records
    wrong = _archive_batch(_FIRST, descriptor_start=date(2025, 1, 2))
    result = evaluate_filing_record_quality_fixture(record, wrong)
    assert result.classification is QualityClassification.INVALID
    assert result.findings[0].code is FindingCode.SEC_SOURCE_MISMATCH
    assert result.findings[0].field is QualityField.LINEAGE


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("issuer_cik", "0000000000", FindingCode.INVALID_SEC_IDENTITY),
        ("accession_number", "invalid", FindingCode.INVALID_SEC_IDENTITY),
        (
            "acceptance_evidence",
            "2025-11-01T20:00:00-00:00",
            FindingCode.INVALID_SEC_ACCEPTANCE,
        ),
        (
            "document_url",
            "https://www.sec.gov/Archives/edgar/data/1/other.htm",
            FindingCode.INVALID_SEC_DOCUMENT,
        ),
        (
            "primary_document",
            "../filing.htm",
            FindingCode.INVALID_SEC_DOCUMENT,
        ),
    ],
)
def test_filing_defensively_checks_canonical_source_fields(
    filing: FilingRecord,
    field: str,
    value: str,
    code: FindingCode,
) -> None:
    candidate = replace(filing)
    object.__setattr__(candidate, field, value)
    result = evaluate_filing_record_quality(candidate)
    assert result.classification is QualityClassification.INVALID
    assert result.available_at is None and result.candidate is candidate
    assert code in {finding.code for finding in result.findings}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("issuer_cik", "0000001234"),
        ("accession_number", _SECOND),
        ("source_revision_fingerprint", "v1:" + "e" * 64),
        ("source_record_key", "v1:" + "e" * 64),
    ],
)
def test_filing_source_revision_is_compared_at_exact_locator(
    filing: FilingRecord,
    field: str,
    value: str,
) -> None:
    changes = {field: value}
    if field in {"issuer_cik", "accession_number"}:
        filing = replace(filing, primary_document=None, document_url=None)
    candidate = replace(filing, **changes)
    result = evaluate_filing_record_quality_fixture(
        candidate, _filing_batch(_columns())
    )
    assert result.classification is QualityClassification.INVALID
    assert result.findings[0].code is FindingCode.SEC_SOURCE_MISMATCH
    assert result.provenance is PriceBarProvenance.UNVERIFIED


def test_filing_revisions_and_amendments_are_retained() -> None:
    original = _columns()
    amended = _columns(accessionNumber=_SECOND, form="10-K/A")
    correction = _columns(reportDate="2025-09-30")
    results = tuple(
        _quality_for_columns(row) for row in (original, amended, correction)
    )
    _assert_revisions_retained(results)


def _quality_for_columns(columns: dict[str, list[object]]) -> QualityPitResult:
    batch = _filing_batch(columns)
    (record,) = normalize_sec_filing_records_fixture(batch).records
    return evaluate_filing_record_quality_fixture(record, batch)


def _assert_revisions_retained(results: tuple[QualityPitResult, ...]) -> None:
    first, second, corrected = (result.revision for result in results)
    assert first.source_record_key != second.source_record_key
    assert first.source_record_key == corrected.source_record_key
    assert (
        first.source_revision_fingerprint
        != corrected.source_revision_fingerprint
    )
    assert all(
        result.classification is QualityClassification.PIT_UNKNOWN
        for result in results
    )


def test_repeat_filing_captures_keep_distinct_payload_locators() -> None:
    first = _filing_batch(_columns())
    body = first.payloads[0].response.body
    second = _batch(Scope.FILINGS, (_RECENT, body), run_id="repeated")
    earlier = normalize_sec_filing_records_fixture(first).records[0]
    later = normalize_sec_filing_records_fixture(second).records[0]
    one = evaluate_filing_record_quality_fixture(earlier, first).revision
    two = evaluate_filing_record_quality_fixture(later, second).revision
    assert one.source_record_key == two.source_record_key
    assert one.source_revision_fingerprint == two.source_revision_fingerprint
    assert one.lineage.raw_payload_id != two.lineage.raw_payload_id


def test_sec_result_replacement_preserves_contract_guards(
    fact: FinancialFact,
) -> None:
    result = evaluate_financial_fact_quality(fact)
    copied = replace(result, findings=result.findings[::-1] + result.findings)
    assert (
        copied.findings == result.findings and not copied.is_evaluator_issued
    )
    assert (
        asdict(copied)["revision"]["source_record_key"]
        == fact.source_record_key
    )
    with pytest.raises(ValueError, match="unsupported quality policy version"):
        replace(result, policy_version="unsupported")
    with pytest.raises(ValueError, match="unverified publication"):
        replace(result, classification=QualityClassification.PIT_ELIGIBLE)
    with pytest.raises(ValueError, match="unverified publication"):
        replace(result, available_at=_TIME)


def test_sec_quality_rejects_unsafe_locator_and_bad_schema(
    filing: FilingRecord,
) -> None:
    with pytest.raises(ValueError, match="^invalid SEC quality fact locator$"):
        SourceLineageLocator(fact_branch=["us-gaap", "Assets", "USD"])
    with pytest.raises(
        ValueError, match="^invalid quality raw payload locator$"
    ):
        evaluate_filing_record_quality(
            replace(
                filing,
                lineage=replace(
                    filing.lineage, raw_payload_id="id?token=SYNTHETIC"
                ),
            )
        )
    malformed = replace(filing)
    object.__setattr__(malformed, "schema_version", 2)
    with pytest.raises(
        ValueError, match="unsupported SEC quality candidate schema"
    ):
        evaluate_filing_record_quality(malformed)


@pytest.mark.parametrize("scope", [Scope.FINANCIAL_FACTS, Scope.FILINGS])
def test_production_sec_quality_preserves_window_gate(
    tmp_path: Path, scope: Scope
) -> None:
    batch = (
        _fact_batch(_fact_row())
        if scope is Scope.FINANCIAL_FACTS
        else _filing_batch(_columns())
    )
    payload = json.loads(batch.payloads[0].response.body)
    acquirer = Acquirer(
        ScriptedTransport([json_response(payload)]), clock=FakeClock()
    )
    path = tmp_path / "raw.sqlite"
    receipt = capture_raw(
        acquirer.acquire(validated_request(_SEC, scope)), SqliteRawStore(path)
    )
    assert receipt.traversal_complete and not receipt.requested_window_verified
    with pytest.raises(RawBatchUnavailableError):
        _evaluate_captured_fixture(batch, SqliteRawStore(path), receipt)


def _evaluate_captured_fixture(
    batch: CommittedRawBatch, store: SqliteRawStore, receipt: RawRunReceipt
) -> None:
    locator = {
        "run_id": receipt.run_id,
        "request_id": receipt.request_id,
        "raw_payload_id": receipt.raw_payload_ids[0],
    }
    if batch.request.scope is Scope.FINANCIAL_FACTS:
        (fact,) = normalize_sec_financial_facts_fixture(batch).facts
        evaluate_verified_financial_fact_quality(
            replace(fact, lineage=replace(fact.lineage, **locator)), store
        )
    else:
        (record,) = normalize_sec_filing_records_fixture(batch).records
        evaluate_verified_filing_record_quality(
            replace(record, lineage=replace(record.lineage, **locator)), store
        )


def test_fixture_with_bad_raw_digest_stays_unsupported(
    fact: FinancialFact,
) -> None:
    batch = _fact_batch(_fact_row())
    (payload,) = batch.payloads
    invalid = replace(
        payload, reference=replace(payload.reference, sha256="0" * 64)
    )
    result = evaluate_financial_fact_quality_fixture(
        fact, replace(batch, payloads=(invalid,))
    )
    assert result.classification is QualityClassification.PIT_UNKNOWN
    assert result.provenance is PriceBarProvenance.UNVERIFIED
    assert FindingCode.RAW_CONTEXT_UNSUPPORTED in {
        issue.code for issue in result.findings
    }


@pytest.mark.parametrize("payloads", [None, 42, "invalid", [], {}, object()])
def test_sec_fixture_payload_container_stays_unsupported(
    fact: FinancialFact, filing: FilingRecord, payloads: object
) -> None:
    facts = replace(_fact_batch(_fact_row()), payloads=payloads)
    filings = replace(_filing_batch(_columns()), payloads=payloads)
    results = (
        evaluate_financial_fact_quality_fixture(fact, facts),
        evaluate_filing_record_quality_fixture(filing, filings),
    )
    for result, candidate in zip(results, (fact, filing), strict=True):
        assert result.candidate is candidate
        assert result.is_evaluator_issued
        assert result.classification is QualityClassification.PIT_UNKNOWN
        assert result.provenance is PriceBarProvenance.UNVERIFIED
        assert result.available_at is None
        codes = {finding.code for finding in result.findings}
        assert FindingCode.RAW_CONTEXT_UNSUPPORTED in codes
        assert FindingCode.SEC_SOURCE_MISMATCH not in codes


def test_filing_quality_rejects_credential_shaped_document_locator(
    filing: FilingRecord,
) -> None:
    candidate = replace(filing)
    marker = "https://www.sec.gov/Archives/example?token=SYNTHETIC"
    object.__setattr__(candidate, "document_url", marker)
    with pytest.raises(
        ValueError, match="^invalid SEC quality document locator$"
    ):
        evaluate_filing_record_quality(candidate)
    assert candidate.document_url == marker


def test_public_constructor_cannot_issue_sec_result(
    filing: FilingRecord,
) -> None:
    result = evaluate_filing_record_quality(filing)
    assembled = QualityPitResult(
        filing,
        result.revision,
        result.findings,
        result.classification,
        None,
        result.reasons,
        (),
        result.policy_version,
    )
    assert result.is_evaluator_issued and not assembled.is_evaluator_issued
    assert assembled.provenance is PriceBarProvenance.UNVERIFIED


def test_sec_result_rejects_substituted_revision_reference(
    filing: FilingRecord,
) -> None:
    result = evaluate_filing_record_quality(filing)
    revision = replace(result.revision, source_record_key="v1:" + "e" * 64)
    with pytest.raises(
        ValueError, match="candidate and quality revision differ"
    ):
        replace(result, revision=revision)


def test_fact_preserves_compound_unit_and_consistent_fixture_corroboration() -> (
    None
):
    batch = _fact_batch(_fact_row(), unit="USD/shares")
    (fact,) = normalize_sec_financial_facts_fixture(batch).facts
    result = evaluate_financial_fact_quality_fixture(
        fact, batch, filing_batch=_filing_batch(_columns())
    )
    assert result.findings == ()
    assert result.candidate is fact and fact.original_unit == "USD/shares"
    assert result.revision.lineage.fact_branch == (
        "us-gaap",
        "Assets",
        "USD/shares",
    )
    assert result.provenance is PriceBarProvenance.UNVERIFIED
    assert result.available_at is None
    assert len(result.corroborating_filing_revisions) == 1


def test_unsupported_sec_fixture_cannot_impersonate_sqlite(
    fact: FinancialFact,
) -> None:
    batch = _fact_batch(_fact_row())
    with pytest.raises(TypeError, match="requires a SqliteRawStore"):
        evaluate_verified_financial_fact_quality(fact, batch)
