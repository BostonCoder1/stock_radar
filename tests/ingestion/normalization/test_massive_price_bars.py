"""Map deterministic committed evidence without provider calls."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal, localcontext
from hashlib import sha256
from pathlib import Path

import pytest
from acquisition_helpers import FakeClock, ScriptedTransport, validated_request

from stock_radar.ingestion.acquisition.workflow import Acquirer
from stock_radar.ingestion.contracts.http_responses import HttpResponse
from stock_radar.ingestion.contracts.normalization_results import (
    InvalidNormalizationBatchError,
    PriceBarIssueCode,
)
from stock_radar.ingestion.contracts.price_bar import SecurityBinding
from stock_radar.ingestion.contracts.provider_types import Scope
from stock_radar.ingestion.contracts.raw_capture import (
    CommittedRawBatch,
    RawRunStatus,
)
from stock_radar.ingestion.normalization.massive_price_bars import (
    normalize_massive_price_bars_fixture,
)
from stock_radar.ingestion.raw_capture.sqlite_store import SqliteRawStore
from stock_radar.ingestion.raw_capture.workflow import capture_raw

_RECORD = b'{"t":1767312000000,"o":1.2500,"h":2,"l":1,"c":1.234567890123456789123456789123456789,"v":0.1250}'


@pytest.fixture
def binding() -> SecurityBinding:
    return SecurityBinding(
        "AAPL",
        "security-17",
        "XNAS",
        "CAD",
        date(2026, 1, 1),
        None,
        "fixture-evidence",
    )


@pytest.fixture
def batch(tmp_path: Path) -> CommittedRawBatch:
    body = (
        b'{"status":"OK","ticker":"AAPL","adjusted":false,"results":['
        + _RECORD
        + b"]}"
    )
    response = HttpResponse(200, (("Content-Type", "application/json"),), body)
    acquirer = Acquirer(ScriptedTransport([response]), clock=FakeClock())
    store = SqliteRawStore(tmp_path / "capture.sqlite")
    receipt = capture_raw(acquirer.acquire(validated_request()), store)
    return store.load_complete_batch(receipt.run_id, receipt.request_id)


def _with_body(batch: CommittedRawBatch, body: bytes) -> CommittedRawBatch:
    """Exercise mapper failures using checksummed synthetic evidence."""
    (payload,) = batch.payloads
    reference = replace(
        payload.reference,
        sha256=sha256(body).hexdigest(),
        byte_count=len(body),
    )
    response = replace(payload.response, body=body)
    return replace(
        batch,
        payloads=(replace(payload, reference=reference, response=response),),
    )


def _with_records(
    batch: CommittedRawBatch, *records: bytes
) -> CommittedRawBatch:
    return _with_body(
        batch, b'{"status":"OK","results":[' + b",".join(records) + b"]}"
    )


def test_maps_exact_prices_fractional_volume_and_binding(
    batch: CommittedRawBatch,
    binding: SecurityBinding,
) -> None:
    result = normalize_massive_price_bars_fixture(batch, (binding,))
    (bar,) = result.bars
    assert result.issues == ()
    assert (bar.security_id, bar.source_symbol, bar.currency) == (
        "security-17",
        "AAPL",
        "CAD",
    )
    assert bar.close == Decimal("1.234567890123456789123456789123456789")
    assert bar.volume == Decimal("0.125")
    assert bar.source_timestamp_ms == 1767312000000
    assert bar.trading_date == date(2026, 1, 2)
    assert bar.available_at is None


@pytest.mark.parametrize(
    "replacement",
    [
        b"true",
        b"null",
        b'"1"',
        b"NaN",
        b"Infinity",
        b"-Infinity",
        b"1e9999999999999999999",
        b"1e-9999999999999999999",
    ],
)
def test_invalid_numeric_fields_become_issues(
    batch: CommittedRawBatch,
    binding: SecurityBinding,
    replacement: bytes,
) -> None:
    invalid = _RECORD.replace(b"1.2500", replacement)
    result = normalize_massive_price_bars_fixture(
        _with_records(batch, invalid, _RECORD), (binding,)
    )
    assert len(result.bars) == 1 and result.bars[0].lineage.record_index == 1
    (issue,) = result.issues
    assert (
        issue.reference.raw_payload_id
        == batch.payloads[0].reference.raw_payload_id
    )
    assert (issue.code, issue.record_index, issue.field_name) == (
        PriceBarIssueCode.INVALID_NUMERIC_FIELD,
        0,
        "o",
    )


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (b"{", PriceBarIssueCode.MALFORMED_PAGE),
        (b'{"results":[],"results":[]}', PriceBarIssueCode.MALFORMED_PAGE),
        (b'{"status":"OK"}', PriceBarIssueCode.MALFORMED_PAGE),
        (b'{"resultsCount":1,"results":[]}', PriceBarIssueCode.MALFORMED_PAGE),
        (b'{"results":[null]}', PriceBarIssueCode.MALFORMED_RECORD),
        (
            b'{"ticker":"MSFT","results":[]}',
            PriceBarIssueCode.SOURCE_SYMBOL_MISMATCH,
        ),
        (
            b'{"adjusted":true,"results":[]}',
            PriceBarIssueCode.ADJUSTMENT_MISMATCH,
        ),
        (
            b'{"results":[{"t":1767312000000}]}',
            PriceBarIssueCode.INVALID_NUMERIC_FIELD,
        ),
    ],
)
def test_malformed_or_conflicting_evidence_is_reported(
    batch: CommittedRawBatch,
    binding: SecurityBinding,
    body: bytes,
    code: PriceBarIssueCode,
) -> None:
    altered = _with_body(batch, body)
    result = normalize_massive_price_bars_fixture(altered, (binding,))
    assert not result.bars
    (issue,) = result.issues
    assert issue.code is code
    assert issue.reference == altered.payloads[0].reference


@pytest.mark.parametrize(
    "timestamp",
    [b"1767312000000.5", b"true", b"253402300800000", b'"1767312000000"'],
)
def test_rejects_invalid_timestamp(
    batch: CommittedRawBatch,
    binding: SecurityBinding,
    timestamp: bytes,
) -> None:
    record = _RECORD.replace(b"1767312000000", timestamp)
    issues = normalize_massive_price_bars_fixture(
        _with_records(batch, record), (binding,)
    ).issues
    assert (
        len(issues) == 1
        and issues[0].code is PriceBarIssueCode.INVALID_TIMESTAMP
    )


@pytest.mark.parametrize(
    ("timestamp", "expected"),
    [
        (b"1767225599999", None),
        (b"1767225600000", date(2026, 1, 1)),
        (b"1767657599999", date(2026, 1, 5)),
        (b"1767657600000", None),
    ],
)
def test_utc_window_boundaries(
    batch: CommittedRawBatch,
    binding: SecurityBinding,
    timestamp: bytes,
    expected: date | None,
) -> None:
    record = _RECORD.replace(b"1767312000000", timestamp)
    result = normalize_massive_price_bars_fixture(
        _with_records(batch, record), (binding,)
    )
    if expected is None:
        assert not result.bars
        assert (
            result.issues[0].code is PriceBarIssueCode.OUTSIDE_REQUEST_WINDOW
        )
    else:
        (bar,) = result.bars
        assert result.issues == ()
        assert bar.trading_date == expected
        assert bar.source_timestamp_ms == int(timestamp)


@pytest.mark.parametrize(
    "body", [b'{"status":"OK","resultsCount":0}', b'{"results":[]}']
)
def test_preserves_explicitly_empty_pages(
    batch: CommittedRawBatch, body: bytes
) -> None:
    result = normalize_massive_price_bars_fixture(_with_body(batch, body), ())
    assert result.bars == result.issues == ()


def test_missing_expired_and_ambiguous_bindings_are_reported(
    batch: CommittedRawBatch,
    binding: SecurityBinding,
) -> None:
    expired = replace(binding, effective_to=date(2026, 1, 1))
    for candidates in ((), (expired,)):
        result = normalize_massive_price_bars_fixture(batch, candidates)
        assert not result.bars
        assert (
            result.issues[0].code is PriceBarIssueCode.MISSING_SECURITY_BINDING
        )
    ambiguous = (binding, replace(binding, security_id="other-security"))
    result = normalize_massive_price_bars_fixture(batch, ambiguous)
    assert not result.bars
    assert (
        result.issues[0].code is PriceBarIssueCode.AMBIGUOUS_SECURITY_BINDING
    )


def test_preserves_duplicates_and_conflicting_revisions(
    batch: CommittedRawBatch,
    binding: SecurityBinding,
) -> None:
    revision = _RECORD.replace(b'"h":2', b'"h":3')
    result = normalize_massive_price_bars_fixture(
        _with_records(batch, _RECORD, _RECORD, revision), (binding,)
    )
    assert result.issues == ()
    first, duplicate, changed = result.bars
    assert (
        first.source_record_key
        == duplicate.source_record_key
        == changed.source_record_key
    )
    assert (
        first.source_revision_fingerprint
        == duplicate.source_revision_fingerprint
    )
    assert (
        first.source_revision_fingerprint
        != changed.source_revision_fingerprint
    )
    assert [bar.lineage.record_index for bar in result.bars] == [0, 1, 2]


def test_binding_evidence_is_distinct_from_provider_revision(
    batch: CommittedRawBatch,
    binding: SecurityBinding,
) -> None:
    other = replace(binding, evidence_reference="other-fixture-evidence")
    (first,) = normalize_massive_price_bars_fixture(batch, (binding,)).bars
    (second,) = normalize_massive_price_bars_fixture(batch, (other,)).bars
    assert (
        first.lineage.binding_evidence_reference == binding.evidence_reference
    )
    assert (
        second.lineage.binding_evidence_reference == other.evidence_reference
    )
    assert first.lineage != second.lineage
    assert first.source_record_key == second.source_record_key
    assert (
        first.source_revision_fingerprint == second.source_revision_fingerprint
    )
    assert first.available_at is second.available_at is None


def _equivalent_capture(batch: CommittedRawBatch) -> CommittedRawBatch:
    record = b"{" + b",".join(reversed(_RECORD[1:-1].split(b","))) + b"}"
    equivalent = _with_records(batch, record.replace(b"1.2500", b"125e-2"))
    (payload,) = equivalent.payloads
    ref = replace(
        payload.reference,
        raw_payload_id="other-payload",
        retrieved_at=payload.reference.retrieved_at + timedelta(days=1),
    )
    receipt = replace(
        equivalent.receipt, raw_payload_ids=(ref.raw_payload_id,)
    )
    return replace(
        equivalent,
        receipt=receipt,
        payloads=(replace(payload, reference=ref),),
    )


def test_revision_is_independent_of_capture_and_decimal_context(
    batch: CommittedRawBatch,
    binding: SecurityBinding,
) -> None:
    (original,) = normalize_massive_price_bars_fixture(batch, (binding,)).bars
    equivalent = _equivalent_capture(batch)
    with localcontext() as context:
        context.prec = 3
        (remapped,) = normalize_massive_price_bars_fixture(
            equivalent, (binding,)
        ).bars
    assert remapped.source_record_key == original.source_record_key
    assert (
        remapped.source_revision_fingerprint
        == original.source_revision_fingerprint
    )
    assert remapped.lineage != original.lineage


def test_mapper_rejects_incomplete_wrong_scope_and_unverified_bytes(
    batch: CommittedRawBatch,
    binding: SecurityBinding,
) -> None:
    incomplete = replace(
        batch, receipt=replace(batch.receipt, status=RawRunStatus.INCOMPLETE)
    )
    wrong_scope = replace(
        batch, request=replace(batch.request, scope=Scope.CORPORATE_ACTIONS)
    )
    (payload,) = batch.payloads
    corrupt = replace(payload, response=replace(payload.response, body=b"!"))
    for candidate in (
        incomplete,
        wrong_scope,
        replace(batch, payloads=(corrupt,)),
    ):
        with pytest.raises(InvalidNormalizationBatchError):
            normalize_massive_price_bars_fixture(candidate, (binding,))
