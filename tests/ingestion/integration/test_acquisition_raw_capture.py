"""Connect the real acquisition workflow to raw capture using synthetic HTTP."""

from contextlib import closing
from pathlib import Path
import sqlite3

import pytest
from acquisition_helpers import (
    FakeClock,
    ScriptedTransport,
    bars_payload,
    json_response,
    submissions_payload,
    validated_request,
)

from stock_radar.ingestion.acquisition.workflow import Acquirer
from stock_radar.ingestion.contracts.errors import FailureCode
from stock_radar.ingestion.contracts.http_responses import HttpResponse
from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.contracts.raw_capture import (
    RawBatchUnavailableError,
    RawRunReceipt,
    RawRunStatus,
)
from stock_radar.ingestion.raw_capture.sqlite_store import SqliteRawStore
from stock_radar.ingestion.raw_capture.workflow import capture_raw
from stock_radar.ingestion.transport.http_transport import TransportError

CONTINUATION_URL = (
    "https://api.massive.com/v2/aggs/ticker/AAPL/range/1/day/"
    "2026-01-01/2026-01-05?cursor=next"
)


def _stored_responses(path: Path) -> list[tuple[int, bool, bytes]]:
    with closing(sqlite3.connect(path)) as connection:
        return [
            (status, bool(body_complete), body)
            for status, body_complete, body in connection.execute(
                "SELECT http_status, body_complete, body FROM raw_payloads"
                " ORDER BY ordinal"
            )
        ]


def _assert_quarantined(store: SqliteRawStore, receipt: RawRunReceipt) -> None:
    with pytest.raises(RawBatchUnavailableError):
        store.load_complete_batch(receipt.run_id, receipt.request_id)


def _stored_response_links(path: Path) -> list[tuple[int, int]]:
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute(
            "SELECT response_received, raw_payload_id IS NOT NULL"
            " FROM raw_attempts LEFT JOIN raw_payloads USING (run_id, request_id, ordinal)"
            " ORDER BY ordinal"
        ).fetchall()


def test_retry_evidence_is_durable_and_only_validated_page_is_handed_off(
    tmp_path: Path,
) -> None:
    path = tmp_path / "raw.sqlite"
    retry = HttpResponse(503, (), b"partial\x00", body_complete=False)
    success = json_response(bars_payload())
    transport = ScriptedTransport([TransportError("offline"), retry, success])
    result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request()
    )
    receipt = capture_raw(result, SqliteRawStore(path))
    assert receipt.status is RawRunStatus.COMPLETE
    assert receipt.attempt_count == 3 and receipt.page_count == 1
    assert _stored_response_links(path) == [(0, 0), (1, 1), (1, 1)]
    assert _stored_responses(path) == [
        (503, False, retry.body),
        (200, True, success.body),
    ]
    store = SqliteRawStore(path)
    batch = store.load_complete_batch(receipt.run_id, receipt.request_id)
    (payload,) = batch.payloads
    assert payload.reference.attempt_ordinal == 3
    assert payload.response == success


def test_failed_later_page_preserves_validated_and_malformed_bytes(
    tmp_path: Path,
) -> None:
    path = tmp_path / "raw.sqlite"
    store = SqliteRawStore(path)
    initial = json_response(bars_payload(CONTINUATION_URL))
    malformed = HttpResponse(
        200, (("Content-Type", "application/json"),), b"{\xff"
    )
    acquirer = Acquirer(
        ScriptedTransport([initial, malformed]), clock=FakeClock()
    )
    receipt = capture_raw(acquirer.acquire(validated_request()), store)
    assert receipt.status is RawRunStatus.FAILED
    assert receipt.error_code == FailureCode.MALFORMED_RESPONSE.value
    assert receipt.attempt_count == 2 and receipt.page_count == 1
    assert len(receipt.pending) == 1
    assert _stored_responses(path) == [
        (200, True, initial.body),
        (200, True, malformed.body),
    ]
    _assert_quarantined(store, receipt)


def test_sec_unverified_window_is_committed_but_quarantined(
    tmp_path: Path,
) -> None:
    path = tmp_path / "raw.sqlite"
    store = SqliteRawStore(path)
    response = json_response(submissions_payload())
    acquirer = Acquirer(ScriptedTransport([response]), clock=FakeClock())
    request = validated_request(Provider.SEC_EDGAR, Scope.FILINGS)
    result = acquirer.acquire(request)
    assert result.error is None
    receipt = capture_raw(result, store)
    assert receipt.status is RawRunStatus.INCOMPLETE
    assert receipt.traversal_complete and not receipt.requested_window_verified
    assert receipt.error_code == "window_unverified"
    assert _stored_responses(path) == [(200, True, response.body)]
    _assert_quarantined(store, receipt)


def test_identical_empty_http_bodies_get_distinct_payload_ids(
    tmp_path: Path,
) -> None:
    path = tmp_path / "raw.sqlite"
    store = SqliteRawStore(path)
    response = HttpResponse(503, (), b"")
    transport = ScriptedTransport([response, response])
    acquirer = Acquirer(transport, clock=FakeClock())
    receipt = capture_raw(
        acquirer.acquire(validated_request(attempts=2)), store
    )
    assert receipt.error_code == FailureCode.RETRIES_EXHAUSTED.value
    assert len(set(receipt.raw_payload_ids)) == 2
    assert _stored_response_links(path) == [(1, 1), (1, 1)]
    assert _stored_responses(path) == [(503, True, b""), (503, True, b"")]
    _assert_quarantined(store, receipt)
