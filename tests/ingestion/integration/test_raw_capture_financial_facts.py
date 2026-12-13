"""Verify SEC normalization respects the actual Component 3 handoff."""

from contextlib import closing
from pathlib import Path
import sqlite3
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
from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.contracts.raw_capture import (
    CommittedRawBatch,
    RawBatchUnavailableError,
    RawIntegrityError,
)
from stock_radar.ingestion.normalization.sec.financial_facts import (
    normalize_sec_financial_facts,
)
from stock_radar.ingestion.raw_capture.sqlite_store import SqliteRawStore
from stock_radar.ingestion.raw_capture.workflow import capture_raw


def test_actual_sec_capture_remains_unverified_after_reopen(
    tmp_path: Path,
) -> None:
    path = tmp_path / "raw.sqlite"
    fact = {"end": "2025-09-30", "val": 42, "accn": "0000320193-25-000001"}
    facts = {"us-gaap": {"Assets": {"units": {"USD": [fact]}}}}
    response = json_response({"cik": 320193, "facts": facts})
    acquirer = Acquirer(ScriptedTransport([response]), clock=FakeClock())
    request = validated_request(Provider.SEC_EDGAR, Scope.FINANCIAL_FACTS)
    result = acquirer.acquire(request)
    receipt = capture_raw(result, SqliteRawStore(path))
    assert receipt.traversal_complete and not receipt.requested_window_verified
    assert receipt.error_code == "window_unverified"
    assert len(receipt.raw_payload_ids) == 1
    store = SqliteRawStore(path)
    with pytest.raises(RawBatchUnavailableError):
        normalize_sec_financial_facts(
            store, receipt.run_id, receipt.request_id
        )


def test_production_rejects_missing_capture(tmp_path: Path) -> None:
    store = SqliteRawStore(tmp_path / "raw.sqlite")
    with pytest.raises(RawBatchUnavailableError):
        normalize_sec_financial_facts(store, "absent-run", "absent-request")


def test_corrupt_complete_capture_fails_at_store_admission(
    tmp_path: Path,
) -> None:
    """Use a complete Massive run to test the same loader without faking SEC coverage."""
    path = tmp_path / "raw.sqlite"
    store = SqliteRawStore(path)
    transport = ScriptedTransport([json_response(bars_payload())])
    acquirer = Acquirer(transport, clock=FakeClock())
    receipt = capture_raw(acquirer.acquire(validated_request()), store)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DROP TRIGGER raw_payloads_no_update")
        conn.execute("UPDATE raw_payloads SET body = zeroblob(byte_count)")
    with pytest.raises(RawIntegrityError, match="payload integrity"):
        normalize_sec_financial_facts(
            store, receipt.run_id, receipt.request_id
        )


def test_production_rejects_direct_batch_arguments(tmp_path: Path) -> None:
    store = SqliteRawStore(tmp_path / "raw.sqlite")
    transport = ScriptedTransport([json_response(bars_payload())])
    acquirer = Acquirer(transport, clock=FakeClock())
    receipt = capture_raw(acquirer.acquire(validated_request()), store)
    batch: CommittedRawBatch = store.load_complete_batch(
        receipt.run_id, receipt.request_id
    )
    with pytest.raises(TypeError, match="requires a SqliteRawStore"):
        normalize_sec_financial_facts(
            cast(SqliteRawStore, batch), receipt.run_id, receipt.request_id
        )
