"""Exercise the production raw-capture handoff with scripted Massive pages."""

from contextlib import closing
from dataclasses import replace
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
import sqlite3
from typing import cast
from unittest.mock import call, patch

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
from stock_radar.ingestion.contracts.acquisition_results import (
    AcquisitionResult,
)
from stock_radar.ingestion.contracts.http_responses import HttpResponse
from stock_radar.ingestion.contracts.normalization_results import (
    PriceBarIssueCode,
    PriceBarNormalizationResult,
)
from stock_radar.ingestion.contracts.price_bar import PriceBar, SecurityBinding
from stock_radar.ingestion.contracts.provider_types import Provider
from stock_radar.ingestion.contracts.raw_capture import (
    CommittedRawBatch,
    RawBatchUnavailableError,
    RawIntegrityError,
    RawRunReceipt,
)
from stock_radar.ingestion.contracts.security_master import (
    IdentityEvidence,
    IdentityStatus,
    SecurityMaster,
)
from stock_radar.ingestion.normalization.security_master import (
    project_security_binding,
    resolve_provider_symbol,
)
from stock_radar.ingestion.normalization.massive_price_bars import (
    normalize_massive_price_bars,
    normalize_massive_price_bars_fixture,
)
from stock_radar.ingestion.raw_capture.sqlite_store import SqliteRawStore
from stock_radar.ingestion.raw_capture.workflow import capture_raw

_NEXT_URL = (
    "https://api.massive.com/v2/aggs/ticker/AAPL/range/1/day/"
    "2026-01-01/2026-01-05?cursor=next"
)


@pytest.fixture
def binding() -> SecurityBinding:
    return SecurityBinding(
        "AAPL", "security-17", "XNAS", "USD", date(2026, 1, 1), None, "fixture"
    )


@pytest.fixture
def responses() -> tuple[HttpResponse, HttpResponse]:
    first = {"o": 100, "h": 105, "l": 99, "c": 103, "v": 0, "t": 1767312000000}
    later = {**first, "c": 104, "v": 20, "t": 1767571200000}
    return (
        json_response(
            {"status": "OK", "results": [first], "next_url": _NEXT_URL}
        ),
        json_response({"status": "OK", "results": [later]}),
    )


def _acquire(
    responses: tuple[HttpResponse, ...],
    max_pages: int = 2,
) -> AcquisitionResult:
    acquirer = Acquirer(
        ScriptedTransport(list(responses)),
        policy=AcquisitionPolicy(max_pages=max_pages),
        clock=FakeClock(),
    )
    return acquirer.acquire(validated_request())


def test_production_isolates_unrepresentable_numeric_field(
    tmp_path: Path,
    binding: SecurityBinding,
) -> None:
    body = (
        b'{"resultsCount":3,"results":['
        b'{"t":1767312000000,"o":1,"h":2,"l":1,"c":1.123456789012345678901,"v":0},'
        b'{"t":1767398400000,"o":1,"h":2,"l":1,"c":1,"v":1e9999999999999999999},'
        b'{"t":1767571200000,"o":1,"h":2,"l":1,"c":1.987654321098765432109,"v":10}]}'
    )
    response = HttpResponse(200, (("Content-Type", "application/json"),), body)
    store = SqliteRawStore(tmp_path / "raw.sqlite")
    receipt = capture_raw(_acquire((response,)), store)
    result = normalize_massive_price_bars(
        store, receipt.run_id, receipt.request_id, (binding,)
    )
    assert [bar.lineage.record_index for bar in result.bars] == [0, 2]
    first, last = result.bars
    assert first.close == Decimal("1.123456789012345678901")
    assert last.close == Decimal("1.987654321098765432109")
    (issue,) = result.issues
    assert (issue.record_index, issue.field_name) == (1, "v")
    assert issue.code is PriceBarIssueCode.INVALID_NUMERIC_FIELD
    assert issue.reference.raw_payload_id == receipt.raw_payload_ids[0]


@pytest.mark.parametrize("reopen", [False, True])
def test_production_maps_verified_paginated_capture(
    tmp_path: Path,
    responses: tuple[HttpResponse, HttpResponse],
    binding: SecurityBinding,
    reopen: bool,
) -> None:
    path = tmp_path / "raw.sqlite"
    acquisition = _acquire(responses)
    store = SqliteRawStore(path)
    receipt = capture_raw(acquisition, store)
    reader = SqliteRawStore(path) if reopen else store
    result = normalize_massive_price_bars(
        reader, receipt.run_id, receipt.request_id, (binding,)
    )
    assert [bar.trading_date.isoformat() for bar in result.bars] == [
        "2026-01-02",
        "2026-01-05",
    ]
    assert [bar.volume for bar in result.bars] == [Decimal(0), Decimal(20)]
    assert (
        tuple(bar.lineage.raw_payload_id for bar in result.bars)
        == receipt.raw_payload_ids
    )
    assert [bar.lineage.ingested_at for bar in result.bars] == [
        attempt.retrieved_at for attempt in acquisition.attempts
    ]


def test_raw_capture_blocks_incomplete_acquisition_before_mapping(
    tmp_path: Path,
    responses: tuple[HttpResponse, HttpResponse],
    binding: SecurityBinding,
) -> None:
    store = SqliteRawStore(tmp_path / "raw.sqlite")
    acquisition = _acquire(responses[:1], max_pages=1)
    receipt = capture_raw(acquisition, store)
    assert receipt.page_count == 1 and not receipt.requested_window_verified
    with pytest.raises(RawBatchUnavailableError):
        normalize_massive_price_bars(
            store, receipt.run_id, receipt.request_id, (binding,)
        )


@pytest.fixture
def dated_bindings(
    binding: SecurityBinding,
) -> tuple[SecurityBinding, SecurityBinding]:
    earlier = replace(binding, effective_to=date(2026, 1, 2))
    later = replace(
        binding,
        effective_from=date(2026, 1, 5),
        currency="CAD",
        evidence_reference="later-fixture-evidence",
    )
    return earlier, later


def test_reopened_capture_uses_the_binding_effective_for_each_bar(
    tmp_path: Path,
    responses: tuple[HttpResponse, HttpResponse],
    dated_bindings: tuple[SecurityBinding, SecurityBinding],
) -> None:
    path = tmp_path / "raw.sqlite"
    receipt = capture_raw(_acquire(responses), SqliteRawStore(path))
    earlier, later = dated_bindings
    store = SqliteRawStore(path)
    result = normalize_massive_price_bars(
        store, receipt.run_id, receipt.request_id, (later, earlier)
    )
    first_bar, second_bar = result.bars
    assert result.issues == ()
    assert (first_bar.currency, second_bar.currency) == ("USD", "CAD")
    assert (
        first_bar.lineage.binding_evidence_reference
        == earlier.evidence_reference
    )
    assert (
        second_bar.lineage.binding_evidence_reference
        == later.evidence_reference
    )


def test_raw_capture_blocks_corrupt_payload_before_mapping(
    tmp_path: Path,
    responses: tuple[HttpResponse, HttpResponse],
    binding: SecurityBinding,
) -> None:
    path = tmp_path / "raw.sqlite"
    store = SqliteRawStore(path)
    receipt = capture_raw(_acquire(responses), store)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DROP TRIGGER raw_payloads_no_update")
        connection.execute(
            "UPDATE raw_payloads SET body = zeroblob(byte_count)"
        )
    with pytest.raises(RawIntegrityError, match="payload integrity"):
        normalize_massive_price_bars(
            store, receipt.run_id, receipt.request_id, (binding,)
        )


def test_production_rejects_missing_run(
    tmp_path: Path, binding: SecurityBinding
) -> None:
    store = SqliteRawStore(tmp_path / "empty.sqlite")
    with pytest.raises(RawBatchUnavailableError):
        normalize_massive_price_bars(
            store, "missing-run", "missing-request", (binding,)
        )


def test_production_rejects_unverified_coverage(
    tmp_path: Path,
    responses: tuple[HttpResponse, HttpResponse],
    binding: SecurityBinding,
) -> None:
    acquisition = _acquire(responses[1:])
    (page,) = acquisition.pages
    inspection = replace(page.inspection, requested_window_verified=False)
    acquisition = replace(
        acquisition, pages=(replace(page, inspection=inspection),)
    )
    store = SqliteRawStore(tmp_path / "raw.sqlite")
    receipt = capture_raw(acquisition, store)
    assert receipt.traversal_complete and not receipt.requested_window_verified
    with pytest.raises(RawBatchUnavailableError):
        normalize_massive_price_bars(
            store, receipt.run_id, receipt.request_id, (binding,)
        )


def _uncommitted_batch(batch: CommittedRawBatch) -> CommittedRawBatch:
    (payload,) = batch.payloads
    ref = replace(
        payload.reference,
        request_id="never-stored",
        sha256=sha256(payload.response.body).hexdigest(),
    )
    return CommittedRawBatch(
        replace(batch.request, request_id=ref.request_id),
        replace(batch.receipt, request_id=ref.request_id),
        (replace(payload, reference=ref),),
    )


def test_production_rejects_caller_supplied_batch_with_self_supplied_digest(
    tmp_path: Path,
    responses: tuple[HttpResponse, HttpResponse],
    binding: SecurityBinding,
) -> None:
    store = SqliteRawStore(tmp_path / "raw.sqlite")
    receipt = capture_raw(_acquire(responses[1:]), store)
    batch = _uncommitted_batch(
        store.load_complete_batch(receipt.run_id, receipt.request_id)
    )
    assert (
        len(normalize_massive_price_bars_fixture(batch, (binding,)).bars) == 1
    )
    run_id, request_id = batch.request.run_id, batch.request.request_id
    with pytest.raises(TypeError, match="requires a SqliteRawStore"):
        normalize_massive_price_bars(
            cast(SqliteRawStore, batch), run_id, request_id, (binding,)
        )
    with pytest.raises(RawBatchUnavailableError):
        normalize_massive_price_bars(store, run_id, request_id, (binding,))


_IDENTITY_DAY = date(2026, 1, 2)
_IDENTITY_EVIDENCE_ID = "evidence-v2.2d41e81f3b142195bdcaef03a346b217d35fcd13e3d4957e2f2dac9f6f4fe78b"


def _identity_assertion() -> SecurityMaster:
    evidence = IdentityEvidence(
        "test-authority",
        "listing:v1",
        "v1",
        "listing:v1",
        _IDENTITY_DAY,
        _IDENTITY_DAY,
    )
    return SecurityMaster(
        "security-17",
        Provider.MASSIVE,
        "AAPL",
        "listing-7",
        evidence,
        "XNAS",
        "USD",
        _IDENTITY_DAY,
        _IDENTITY_DAY,
    )


def _project_identity_binding(identity: SecurityMaster) -> SecurityBinding:
    resolved = resolve_provider_symbol(
        (identity,), Provider.MASSIVE, "AAPL", _IDENTITY_DAY
    )
    assert resolved.status is IdentityStatus.RESOLVED
    assert resolved.assignment == identity
    projected = project_security_binding((identity,), "AAPL", _IDENTITY_DAY)
    assert projected.status is IdentityStatus.RESOLVED
    assert projected.binding is not None
    assert projected.binding.evidence_reference == _IDENTITY_EVIDENCE_ID
    return projected.binding


def _identity_capture(path: Path) -> RawRunReceipt:
    body = (
        b'{"status":"OK","resultsCount":1,"results":[{"t":1767312000000,'
        b'"o":10.123456789012345678901,"h":11.2,"l":10.01,"c":10.2,"v":42.125}]}'
    )
    response = HttpResponse(200, (("Content-Type", "application/json"),), body)
    return capture_raw(_acquire((response,)), SqliteRawStore(path))


def _normalize_reopened_identity(
    path: Path,
    receipt: RawRunReceipt,
    binding: SecurityBinding,
) -> PriceBarNormalizationResult:
    first_store, second_store = SqliteRawStore(path), SqliteRawStore(path)
    ids = (receipt.run_id, receipt.request_id)
    with patch.object(
        SqliteRawStore,
        "load_complete_batch",
        autospec=True,
        side_effect=SqliteRawStore.load_complete_batch,
    ) as loader:
        result = normalize_massive_price_bars(first_store, *ids, (binding,))
        repeated = normalize_massive_price_bars(second_store, *ids, (binding,))
    assert loader.call_args_list == [
        call(first_store, *ids),
        call(second_store, *ids),
    ]
    assert repeated == result
    return result


def _assert_identity_bar(bar: PriceBar, receipt: RawRunReceipt) -> None:
    assert bar.security_id == "security-17"
    assert bar.trading_date == _IDENTITY_DAY
    assert bar.source_timestamp_ms == 1767312000000
    values = (bar.open, bar.high, bar.low, bar.close, bar.volume)
    assert all(type(value) is Decimal for value in values)
    assert values == tuple(
        map(
            Decimal,
            ("10.123456789012345678901", "11.2", "10.01", "10.2", "42.125"),
        )
    )
    assert bar.lineage.raw_payload_id == receipt.raw_payload_ids[0]
    assert bar.lineage.run_id == receipt.run_id
    assert bar.lineage.request_id == receipt.request_id
    assert bar.lineage.binding_evidence_reference == _IDENTITY_EVIDENCE_ID
    assert bar.available_at is None


def test_projected_security_identity_survives_verified_capture_reopen(
    tmp_path: Path,
) -> None:
    path = tmp_path / "identity.sqlite"
    receipt = _identity_capture(path)
    binding = _project_identity_binding(_identity_assertion())
    result = _normalize_reopened_identity(path, receipt, binding)
    assert result.issues == ()
    (bar,) = result.bars
    _assert_identity_bar(bar, receipt)
