"""Exercise the FilingRecord production gate without faking SEC coverage."""

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import cast

import pytest
from acquisition_helpers import (
    FakeClock,
    ScriptedTransport,
    bars_payload,
    json_response,
    validated_request,
)

from stock_radar.ingestion.acquisition.workflow import Acquirer
from stock_radar.ingestion.contracts.http_responses import HttpResponse
from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.contracts.raw_capture import (
    RawBatchUnavailableError,
    RawIntegrityError,
    RawRunReceipt,
)
from stock_radar.ingestion.normalization.sec.filing_records import (
    normalize_sec_filing_records,
)
from stock_radar.ingestion.raw_capture.sqlite_store import SqliteRawStore
from stock_radar.ingestion.raw_capture.workflow import capture_raw


def _capture_sec(path: Path, historical: HttpResponse) -> RawRunReceipt:
    columns = {
        "accessionNumber": ["0000123456-26-000001"],
        "filingDate": ["2026-01-02"],
        "form": ["10-K"],
    }
    files = [
        {
            "name": "CIK0000320193-submissions-001.json",
            "filingCount": 1,
            "filingFrom": "2026-01-01",
            "filingTo": "2026-01-31",
        }
    ]
    root = {"cik": 320193, "filings": {"recent": columns, "files": files}}
    transport = ScriptedTransport([json_response(root), historical])
    request = validated_request(Provider.SEC_EDGAR, Scope.FILINGS)
    result = Acquirer(transport, clock=FakeClock()).acquire(request)
    return capture_raw(result, SqliteRawStore(path))


def _capture_massive(store: SqliteRawStore) -> RawRunReceipt:
    transport = ScriptedTransport([json_response(bars_payload())])
    acquirer = Acquirer(transport, clock=FakeClock())
    return capture_raw(acquirer.acquire(validated_request()), store)


def test_traversed_sec_capture_is_window_unverified_after_reopen(
    tmp_path: Path,
) -> None:
    path = tmp_path / "raw.sqlite"
    history = {
        "accessionNumber": ["0000123456-26-000002"],
        "filingDate": ["2026-01-03"],
        "form": ["10-K/A"],
    }
    receipt = _capture_sec(path, json_response(history))
    assert receipt.traversal_complete and not receipt.requested_window_verified
    assert receipt.error_code == "window_unverified"
    assert len(receipt.raw_payload_ids) == 2
    with pytest.raises(RawBatchUnavailableError):
        normalize_sec_filing_records(
            SqliteRawStore(path), receipt.run_id, receipt.request_id
        )


def test_incomplete_sec_acquisition_cannot_enter_normalization(
    tmp_path: Path,
) -> None:
    path = tmp_path / "raw.sqlite"
    receipt = _capture_sec(path, json_response({"error": "absent"}, 404))
    assert (
        not receipt.traversal_complete
        and not receipt.requested_window_verified
    )
    assert len(receipt.raw_payload_ids) == 2
    with pytest.raises(RawBatchUnavailableError):
        normalize_sec_filing_records(
            SqliteRawStore(path), receipt.run_id, receipt.request_id
        )


def test_missing_run_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(RawBatchUnavailableError):
        normalize_sec_filing_records(
            SqliteRawStore(tmp_path / "raw.sqlite"), "missing", "missing"
        )


def test_corrupt_capture_is_rejected_by_shared_sqlite_gate(
    tmp_path: Path,
) -> None:
    path = tmp_path / "raw.sqlite"
    store = SqliteRawStore(path)
    receipt = _capture_massive(store)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DROP TRIGGER raw_payloads_no_update")
        connection.execute(
            "UPDATE raw_payloads SET body = zeroblob(byte_count)"
        )
    with pytest.raises(RawIntegrityError, match="payload integrity"):
        normalize_sec_filing_records(store, receipt.run_id, receipt.request_id)


def test_production_rejects_direct_batch(tmp_path: Path) -> None:
    store = SqliteRawStore(tmp_path / "raw.sqlite")
    receipt = _capture_massive(store)
    batch = store.load_complete_batch(receipt.run_id, receipt.request_id)
    with pytest.raises(TypeError, match="requires a SqliteRawStore"):
        normalize_sec_filing_records(
            cast(SqliteRawStore, batch), receipt.run_id, receipt.request_id
        )
