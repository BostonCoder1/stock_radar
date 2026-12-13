"""Exercise SEC mapping on explicit fixture batches only."""

from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal, localcontext
from hashlib import sha256
import json

import pytest
from acquisition_helpers import validated_request

from stock_radar.ingestion.contracts.financial_fact import FactPeriodKind
from stock_radar.ingestion.contracts.financial_fact_results import (
    FinancialFactIssueCode,
)
from stock_radar.ingestion.contracts.http_requests import PageRequest
from stock_radar.ingestion.contracts.http_responses import HttpResponse
from stock_radar.ingestion.contracts.normalization_results import (
    InvalidNormalizationBatchError,
)
from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.contracts.raw_capture import (
    CommittedRawBatch,
    CommittedRawPayload,
    RawPayloadRef,
    RawRunReceipt,
    RawRunStatus,
)
from stock_radar.ingestion.normalization.sec.financial_facts import (
    normalize_sec_financial_facts_fixture,
)

_CIK = "0000320193"
_CAPTURE_TIME = datetime(2026, 1, 5, tzinfo=timezone.utc)
_ROW = b'{"end":"2025-09-30","val":1234567890123456789.1234567890123456789,"accn":"0000320193-25-000001","filed":"2025-11-01","form":"10-K","fy":2025,"fp":"FY","frame":"CY2025Q3I"}'


_REQUEST = validated_request(Provider.SEC_EDGAR, Scope.FINANCIAL_FACTS).request
_PAGE = PageRequest(
    "companyfacts",
    _CIK,
    f"https://data.sec.gov/api/xbrl/companyfacts/CIK{_CIK}.json",
)


def _receipt(payload_id: str) -> RawRunReceipt:
    return RawRunReceipt(
        _REQUEST.run_id,
        _REQUEST.request_id,
        _REQUEST.provider,
        "fixture-request-hash",
        1,
        1,
        RawRunStatus.COMPLETE,
        _CAPTURE_TIME,
        True,
        True,
        None,
        (),
        (payload_id,),
    )


def _batch(
    body: bytes,
    payload_id: str = "fixture-payload",
    retrieved_at: datetime = _CAPTURE_TIME,
) -> CommittedRawBatch:
    ref = RawPayloadRef(
        payload_id,
        sha256(body).hexdigest(),
        len(body),
        _REQUEST.provider,
        _REQUEST.run_id,
        _REQUEST.request_id,
        1,
        _PAGE,
        retrieved_at,
    )
    payload = CommittedRawPayload(ref, HttpResponse(200, (), body))
    return CommittedRawBatch(_REQUEST, _receipt(payload_id), (payload,))


def _page(*rows: bytes, cik: bytes = b"320193") -> bytes:
    return (
        b'{"cik":'
        + cik
        + b',"facts":{"us-gaap":{"Assets":{"units":{"USD":['
        + b",".join(rows)
        + b"]}}}}}"
    )


def test_preserves_exact_values_both_period_kinds_units_and_labels() -> None:
    duration = _ROW.replace(b'{"end"', b'{"start":"2025-01-01","end"')
    page = _page(_ROW).replace(b"]}}}}}", b'],"EUR":[' + duration + b"]}}}}}")
    result = normalize_sec_financial_facts_fixture(_batch(page))
    assert result.issues == ()
    instant, timed = result.facts
    assert instant.value == Decimal("1234567890123456789.1234567890123456789")
    assert (
        instant.period_kind is FactPeriodKind.INSTANT
        and instant.period_start is None
    )
    assert (
        timed.period_kind is FactPeriodKind.DURATION
        and timed.period_start == date(2025, 1, 1)
    )
    assert (instant.original_unit, timed.original_unit) == ("USD", "EUR")
    assert (
        instant.fiscal_year,
        instant.fiscal_period,
        instant.source_frame,
    ) == (2025, "FY", "CY2025Q3I")


def test_keeps_amended_accessions_repeats_and_conflicting_revisions() -> None:
    amendment = _ROW.replace(b"000001", b"000002").replace(b"10-K", b"10-K/A")
    changed = _ROW.replace(b"1234567890123456789.1234567890123456789", b"42")
    result = normalize_sec_financial_facts_fixture(
        _batch(_page(_ROW, _ROW, changed, amendment))
    )
    first, duplicate, revised, amended = result.facts
    assert result.issues == ()
    key = first.source_record_key
    fingerprint = first.source_revision_fingerprint
    assert key == duplicate.source_record_key == revised.source_record_key
    assert fingerprint == duplicate.source_revision_fingerprint
    assert fingerprint != revised.source_revision_fingerprint
    assert amended.source_record_key != key
    assert amended.form_type == "10-K/A"
    assert [fact.lineage.record_index for fact in result.facts] == [0, 1, 2, 3]


@pytest.mark.parametrize(
    "invalid",
    [
        b"NaN",
        b"Infinity",
        b"1e99999999999999999999",
        b'"42"',
        b"true",
        b"null",
    ],
)
def test_invalid_numeric_observation_keeps_neighboring_facts(
    invalid: bytes,
) -> None:
    malformed = _ROW.replace(
        b"1234567890123456789.1234567890123456789", invalid
    )
    batch = _batch(_page(_ROW, malformed, _ROW))
    result = normalize_sec_financial_facts_fixture(batch)
    assert [fact.lineage.record_index for fact in result.facts] == [0, 2]
    (issue,) = result.issues
    assert issue.code is FinancialFactIssueCode.INVALID_NUMERIC_VALUE
    assert (issue.branch_indexes, issue.record_index, issue.field_name) == (
        (0, 0, 0),
        1,
        "val",
    )
    assert (
        issue.reference.raw_payload_id
        == batch.payloads[0].reference.raw_payload_id
    )


@pytest.mark.parametrize(
    ("removed", "replacement", "code", "field"),
    [
        (
            b'"end":"2025-09-30"',
            b'"end":"2025-02-30"',
            FinancialFactIssueCode.INVALID_PERIOD,
            "end",
        ),
        (
            b'"end":"2025-09-30"',
            b'"start":"2026-01-01","end":"2025-09-30"',
            FinancialFactIssueCode.INVALID_PERIOD,
            "start",
        ),
        (
            b'"form":"10-K"',
            b'"form":123',
            FinancialFactIssueCode.INVALID_FILING_EVIDENCE,
            "form",
        ),
        (
            b'"filed":"2025-11-01"',
            b'"filed":"20251101"',
            FinancialFactIssueCode.INVALID_FILING_EVIDENCE,
            "filed",
        ),
        (
            b'"accn":"0000320193-25-000001"',
            b'"accn":"bad"',
            FinancialFactIssueCode.INVALID_FILING_EVIDENCE,
            "accn",
        ),
        (
            b'"fy":2025',
            b'"fy":0',
            FinancialFactIssueCode.INVALID_FISCAL_LABEL,
            "fy",
        ),
        (
            b'"fp":"FY"',
            b'"fp":"?"',
            FinancialFactIssueCode.INVALID_FISCAL_LABEL,
            "fp",
        ),
        (
            b'"frame":"CY2025Q3I"',
            b'"frame":false',
            FinancialFactIssueCode.INVALID_FISCAL_LABEL,
            "frame",
        ),
        (
            b'"val":1234567890123456789.1234567890123456789,',
            b"",
            FinancialFactIssueCode.INVALID_NUMERIC_VALUE,
            "val",
        ),
    ],
)
def test_reports_malformed_fact_fields(
    removed: bytes,
    replacement: bytes,
    code: FinancialFactIssueCode,
    field: str,
) -> None:
    result = normalize_sec_financial_facts_fixture(
        _batch(_page(_ROW.replace(removed, replacement), _ROW))
    )
    assert len(result.facts) == 1
    (issue,) = result.issues
    assert (issue.code, issue.record_index, issue.field_name) == (
        code,
        0,
        field,
    )


@pytest.mark.parametrize(
    "cik", [b"3", b"true", b"0", b"320193.0", b'"0000320194"']
)
def test_rejects_cik_mismatch_and_invalid_cik(cik: bytes) -> None:
    result = normalize_sec_financial_facts_fixture(
        _batch(_page(_ROW, cik=cik))
    )
    assert not result.facts
    (issue,) = result.issues
    assert issue.code is FinancialFactIssueCode.ISSUER_CIK_MISMATCH
    assert issue.record_index is None


def test_stable_fingerprint_across_equivalent_numeric_spellings_and_locations() -> (
    None
):
    row = b"{" + b",".join(reversed(_ROW[1:-1].split(b","))) + b"}"
    equivalent = row.replace(
        b"1234567890123456789.1234567890123456789",
        b"1234567890123456789.12345678901234567890",
    )
    (original,) = normalize_sec_financial_facts_fixture(
        _batch(_page(_ROW))
    ).facts
    page = _page(_ROW, equivalent, cik=b'"0000320193"')
    captured = _batch(page, "another-capture", _CAPTURE_TIME.replace(day=6))
    with localcontext() as context:
        context.prec = 3
        changed = normalize_sec_financial_facts_fixture(captured).facts[1]
    assert changed.source_record_key == original.source_record_key
    assert (
        changed.source_revision_fingerprint
        == original.source_revision_fingerprint
    )
    assert changed.lineage != original.lineage


def test_preserves_lineage_without_inventing_optional_fields() -> None:
    record = _ROW.split(b',"fy"')[0] + b"}"
    batch = _batch(_page(record))
    (fact,) = normalize_sec_financial_facts_fixture(batch).facts
    assert fact.issuer_cik == _CIK and fact.available_at is None
    assert fact.security_id is fact.canonical_metric is None
    assert fact.fiscal_year is fact.fiscal_period is fact.source_frame is None
    ref = batch.payloads[0].reference
    assert fact.lineage.ingested_at == ref.retrieved_at
    assert (
        fact.lineage.provider,
        fact.lineage.run_id,
        fact.lineage.request_id,
    ) == (ref.source, ref.run_id, ref.request_id)
    assert (
        fact.lineage.taxonomy,
        fact.lineage.concept,
        fact.lineage.original_unit,
    ) == ("us-gaap", "Assets", "USD")


def test_malformed_nested_branches_report_locations_without_echoing_text() -> (
    None
):
    body = _page(_ROW).replace(
        b'"us-gaap":{', b'"sensitive-fixture":null,"us-gaap":{'
    )
    body = body.replace(b'"USD":[', b'"bad unit fixture":null,"USD":[')
    result = normalize_sec_financial_facts_fixture(_batch(body))
    assert len(result.facts) == 1
    assert [issue.code for issue in result.issues] == [
        FinancialFactIssueCode.MALFORMED_BRANCH,
        FinancialFactIssueCode.UNSUPPORTED_UNIT,
    ]
    assert [issue.branch_indexes for issue in result.issues] == [
        (0,),
        (1, 0, 0),
    ]
    assert "sensitive-fixture" not in repr(result.issues)
    assert "bad unit fixture" not in repr(result.issues)


def test_missing_accession_preserves_neighboring_facts() -> None:
    missing = _ROW.replace(b'"accn":"0000320193-25-000001",', b"")
    batch = _batch(_page(_ROW, missing, _ROW))
    result = normalize_sec_financial_facts_fixture(batch)
    ref = batch.payloads[0].reference
    assert [fact.lineage.record_index for fact in result.facts] == [0, 2]
    assert all(
        fact.lineage.raw_payload_id == ref.raw_payload_id
        for fact in result.facts
    )
    (issue,) = result.issues
    assert issue.code is FinancialFactIssueCode.INVALID_FILING_EVIDENCE
    assert (issue.branch_indexes, issue.record_index) == ((0, 0, 0), 1)
    assert issue.field_name == "accn"
    assert issue.reference == ref


def test_missing_units_preserves_neighboring_concepts() -> None:
    body = _page(_ROW).replace(b'"Assets":', b'"Liabilities":{},"Assets":')
    batch = _batch(body)
    result = normalize_sec_financial_facts_fixture(batch)
    (fact,) = result.facts
    assert (fact.lineage.taxonomy, fact.lineage.concept) == (
        "us-gaap",
        "Assets",
    )
    assert fact.lineage.record_index == 0
    (issue,) = result.issues
    assert issue.code is FinancialFactIssueCode.MALFORMED_BRANCH
    assert (issue.branch_indexes, issue.record_index) == ((0, 0), None)
    assert issue.field_name == "units"
    assert issue.reference == batch.payloads[0].reference


def test_non_array_unit_preserves_neighboring_unit_branches() -> None:
    body = _page(_ROW).replace(b'"USD":[', b'"EUR":{},"USD":[')
    batch = _batch(body)
    result = normalize_sec_financial_facts_fixture(batch)
    (fact,) = result.facts
    assert (fact.original_unit, fact.lineage.record_index) == ("USD", 0)
    (issue,) = result.issues
    assert issue.code is FinancialFactIssueCode.MALFORMED_BRANCH
    assert (issue.branch_indexes, issue.record_index) == ((0, 0, 0), None)
    assert issue.field_name == "observations"
    assert issue.reference == batch.payloads[0].reference


def test_duplicate_json_key_rejects_payload_instead_of_using_last_value() -> (
    None
):
    body = _page(_ROW).replace(b'"facts":', b'"facts":{},"facts":')
    batch = _batch(body)
    result = normalize_sec_financial_facts_fixture(batch)
    assert result.facts == ()
    (issue,) = result.issues
    assert issue.code is FinancialFactIssueCode.MALFORMED_PAYLOAD
    assert (issue.branch_indexes, issue.record_index) == ((), None)
    assert issue.field_name == "facts"
    assert issue.reference == batch.payloads[0].reference


def test_fixture_rejects_incomplete_wrong_scope_and_bad_checksum() -> None:
    batch = _batch(_page(_ROW))
    unverified = replace(
        batch, receipt=replace(batch.receipt, requested_window_verified=False)
    )
    wrong_scope = replace(
        batch, request=replace(batch.request, scope=Scope.FILINGS)
    )
    (payload,) = batch.payloads
    damaged = replace(payload, response=replace(payload.response, body=b"{}"))
    for rejected in (
        unverified,
        wrong_scope,
        replace(batch, payloads=(damaged,)),
    ):
        with pytest.raises(InvalidNormalizationBatchError):
            normalize_sec_financial_facts_fixture(rejected)
