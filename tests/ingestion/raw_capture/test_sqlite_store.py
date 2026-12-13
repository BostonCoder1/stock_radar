"""Exercise persistence and recovery through a real temporary SQLite file."""

from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import sqlite3

import pytest
from acquisition_helpers import (
    FakeClock,
    ScriptedTransport,
    bars_payload,
    json_response,
    validated_request,
)

from stock_radar.ingestion.acquisition.workflow import Acquirer
from stock_radar.ingestion.contracts.acquisition_results import (
    AcquisitionResult,
)
from stock_radar.ingestion.contracts.errors import FailureCode
from stock_radar.ingestion.contracts.http_responses import HttpResponse
from stock_radar.ingestion.contracts.raw_capture import (
    RawBatchUnavailableError,
    RawIntegrityError,
    RawRunStatus,
    RawStorageError,
    ReplayConflictError,
)
from stock_radar.ingestion.raw_capture.sqlite_store import (
    SCHEMA,
    SqliteRawStore,
    read_raw_archive,
)
from stock_radar.ingestion.raw_capture.workflow import capture_raw
from stock_radar.ingestion.raw_capture.records import (
    encode_attempt,
    encode_run,
)
from stock_radar.ingestion.transport.http_transport import TransportError


@pytest.fixture
def complete_result() -> AcquisitionResult:
    response = json_response(bars_payload())
    response = replace(response, body=b"\n  " + response.body + b"  \n")
    acquirer = Acquirer(ScriptedTransport([response]), clock=FakeClock())
    return acquirer.acquire(validated_request())


def test_persists_exact_bytes_and_provenance_after_reopening(
    tmp_path: Path,
    complete_result: AcquisitionResult,
) -> None:
    path = tmp_path / "raw.sqlite"
    receipt = capture_raw(complete_result, SqliteRawStore(path))
    batch = SqliteRawStore(path).load_complete_batch(
        receipt.run_id, receipt.request_id
    )
    attempt = complete_result.attempts[0]
    assert attempt.response is not None
    (payload,) = batch.payloads
    assert payload.response == attempt.response
    digest = sha256(attempt.response.body).hexdigest()
    assert payload.reference.sha256 == digest
    assert payload.reference.byte_count == len(attempt.response.body)
    assert payload.reference.retrieved_at == attempt.retrieved_at
    assert payload.reference.page.url == attempt.page.url.split("?")[0]
    assert payload.reference.source == complete_result.request.provider
    assert payload.reference.attempt_ordinal == 1
    assert batch.receipt == receipt
    assert batch.request == complete_result.request
    assert receipt.raw_payload_ids == (payload.reference.raw_payload_id,)
    assert path.stat().st_mode & 0o077 == 0


def test_exact_replay_preserves_receipt_and_conflicting_replay_is_rejected(
    tmp_path: Path,
    complete_result: AcquisitionResult,
) -> None:
    store = SqliteRawStore(tmp_path / "raw.sqlite")
    receipt = capture_raw(complete_result, store)
    assert capture_raw(complete_result, store) == receipt
    attempt = complete_result.attempts[0]
    assert attempt.response is not None
    changed_response = replace(
        attempt.response, body=attempt.response.body + b" "
    )
    changed_result = replace(
        complete_result,
        attempts=(replace(attempt, response=changed_response),),
    )
    with pytest.raises(ReplayConflictError):
        capture_raw(changed_result, store)
    assert (
        store.load_complete_batch(receipt.run_id, receipt.request_id).receipt
        == receipt
    )


@pytest.mark.parametrize(
    "table", ["raw_ingestion_runs", "raw_attempts", "raw_payloads"]
)
def test_sqlite_rejects_update_and_delete(
    table: str,
    tmp_path: Path,
    complete_result: AcquisitionResult,
) -> None:
    path = tmp_path / "raw.sqlite"
    capture_raw(complete_result, SqliteRawStore(path))
    with closing(sqlite3.connect(path)) as connection:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            connection.execute(f"DELETE FROM {table}")
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            connection.execute(f"UPDATE {table} SET run_id = 'other'")


def test_failed_ledger_insert_rolls_back_evidence_and_allows_retry(
    tmp_path: Path,
    complete_result: AcquisitionResult,
    caplog: pytest.LogCaptureFixture,
) -> None:
    path = tmp_path / "raw.sqlite"
    store = SqliteRawStore(path)
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(
            "CREATE TRIGGER fail_ledger BEFORE INSERT ON raw_ingestion_runs"
            " BEGIN SELECT RAISE(ABORT, 'private diagnostic'); END"
        )
        with pytest.raises(RawStorageError) as failure:
            capture_raw(complete_result, store)
        assert "private diagnostic" not in str(failure.value)
        assert "private diagnostic" not in caplog.text
        for table in ("raw_ingestion_runs", "raw_attempts", "raw_payloads"):
            assert connection.execute(
                f"SELECT count(*) FROM {table}"
            ).fetchone() == (0,)
        connection.execute("DROP TRIGGER fail_ledger")
    request = complete_result.request
    with pytest.raises(RawBatchUnavailableError):
        store.load_complete_batch(request.run_id, request.request_id)
    assert capture_raw(complete_result, store).status is RawRunStatus.COMPLETE


def test_checksum_mismatch_blocks_handoff(
    tmp_path: Path,
    complete_result: AcquisitionResult,
) -> None:
    path = tmp_path / "raw.sqlite"
    store = SqliteRawStore(path)
    receipt = capture_raw(complete_result, store)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DROP TRIGGER raw_payloads_no_update")
        connection.execute(
            "UPDATE raw_payloads SET body = zeroblob(byte_count)"
        )
    with pytest.raises(RawIntegrityError, match="payload integrity"):
        store.load_complete_batch(receipt.run_id, receipt.request_id)


def test_incremental_blob_write_is_blocked_after_database_reopen(
    tmp_path: Path,
    complete_result: AcquisitionResult,
) -> None:
    path = tmp_path / "raw.sqlite"
    receipt = capture_raw(complete_result, SqliteRawStore(path))
    with closing(sqlite3.connect(path)) as connection:
        with pytest.raises(sqlite3.OperationalError, match="without rowid"):
            with connection.blobopen(
                "raw_payloads", "body", 1, readonly=False
            ) as payload:
                payload.write(b"!")
    store = SqliteRawStore(path)
    assert capture_raw(complete_result, store) == receipt
    batch = store.load_complete_batch(receipt.run_id, receipt.request_id)
    assert batch.payloads[0].response == complete_result.attempts[0].response
    assert (
        batch.payloads[0].reference.raw_payload_id
        == receipt.raw_payload_ids[0]
    )


def test_rowidless_payload_preserves_foreign_key_to_attempt(
    tmp_path: Path,
    complete_result: AcquisitionResult,
) -> None:
    path = tmp_path / "raw.sqlite"
    capture_raw(complete_result, SqliteRawStore(path))
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        assert connection.execute("PRAGMA integrity_check").fetchall() == [
            ("ok",)
        ]
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            connection.execute(
                "INSERT INTO raw_payloads SELECT 'orphan', 'missing_run',"
                " request_id, ordinal, http_status, headers_json,"
                " body_complete, sha256, byte_count, body FROM raw_payloads"
            )


def test_legacy_payload_table_requires_migration_without_modifying_evidence(
    tmp_path: Path,
    complete_result: AcquisitionResult,
) -> None:
    source = tmp_path / "current.sqlite"
    capture_raw(complete_result, SqliteRawStore(source))
    legacy = tmp_path / "legacy.sqlite"
    schema = SCHEMA.read_text(encoding="utf-8").replace(
        ") WITHOUT ROWID;", ");"
    )
    with closing(sqlite3.connect(legacy)) as connection, connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("ATTACH DATABASE ? AS captured", (str(source),))
        connection.executescript(schema)
        for table in ("raw_attempts", "raw_payloads", "raw_ingestion_runs"):
            connection.execute(
                f"INSERT INTO {table} SELECT * FROM captured.{table}"
            )
    original_file = legacy.read_bytes()
    with pytest.raises(RawStorageError, match="requires migration"):
        SqliteRawStore(legacy)
    assert legacy.read_bytes() == original_file


@pytest.fixture
def retry_result() -> AcquisitionResult:
    responses = [
        TransportError("offline"),
        HttpResponse(
            503, (), b"synthetic-restricted-retry", body_complete=False
        ),
        json_response(bars_payload()),
    ]
    acquirer = Acquirer(ScriptedTransport(responses), clock=FakeClock())
    return acquirer.acquire(validated_request())


@pytest.mark.parametrize(
    ("operation", "ordinal", "message"),
    [
        ("DELETE", 2, "payload is missing"),
        ("DELETE", 3, "payload is missing"),
        ("UPDATE", 2, "payload integrity"),
        ("UPDATE", 3, "payload integrity"),
    ],
)
def test_incomplete_or_corrupted_response_evidence_blocks_handoff(
    tmp_path: Path,
    retry_result: AcquisitionResult,
    caplog: pytest.LogCaptureFixture,
    operation: str,
    ordinal: int,
    message: str,
) -> None:
    path = tmp_path / "raw.sqlite"
    receipt = capture_raw(retry_result, SqliteRawStore(path))
    _damage_payload(path, operation, ordinal)
    store = SqliteRawStore(path)
    before_read = path.read_bytes()
    with pytest.raises(RawIntegrityError, match=message) as failure:
        store.load_complete_batch(receipt.run_id, receipt.request_id)
    (event,) = caplog.records
    assert event.message == "raw_integrity_failure"
    assert (event.run_id, event.request_id) == (
        receipt.run_id,
        receipt.request_id,
    )
    assert "synthetic-restricted-retry" not in caplog.text + str(failure.value)
    assert path.read_bytes() == before_read


def _damage_payload(path: Path, operation: str, ordinal: int) -> None:
    statements = {
        "DELETE": "DELETE FROM raw_payloads WHERE ordinal = ?",
        "UPDATE": "UPDATE raw_payloads SET body = zeroblob(byte_count) WHERE ordinal = ?",
    }
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(f"DROP TRIGGER raw_payloads_no_{operation.lower()}")
        cursor = connection.execute(statements[operation], (ordinal,))
        assert cursor.rowcount == 1


def test_rejects_payload_linked_to_attempt_without_response(
    tmp_path: Path,
    retry_result: AcquisitionResult,
) -> None:
    path = tmp_path / "raw.sqlite"
    store = SqliteRawStore(path)
    receipt = capture_raw(retry_result, store)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DROP TRIGGER raw_payloads_sealed")
        connection.execute(
            "INSERT INTO raw_payloads SELECT 'unexpected', run_id, request_id,"
            " 1, http_status, headers_json, body_complete, sha256, byte_count,"
            " body FROM raw_payloads WHERE ordinal = 2"
        )
    with pytest.raises(RawIntegrityError, match="payload linkage differs"):
        store.load_complete_batch(receipt.run_id, receipt.request_id)


def test_missing_response_payload_prevents_run_from_committing(
    tmp_path: Path,
    complete_result: AcquisitionResult,
) -> None:
    path = tmp_path / "raw.sqlite"
    store = SqliteRawStore(path)
    run = encode_run(complete_result)
    inspection = complete_result.pages[0].inspection
    attempt = encode_attempt(
        run, 1, complete_result.attempts[0], inspection, ()
    )
    with pytest.raises(RawStorageError):
        store.commit_capture(run, (attempt,), ())
    with closing(sqlite3.connect(path)) as connection:
        assert (
            connection.execute("SELECT * FROM raw_attempts").fetchall() == []
        )
    with pytest.raises(RawBatchUnavailableError):
        store.load_complete_batch(run.run_id, run.request_id)


def test_previous_attempt_schema_is_rejected_without_inference(
    tmp_path: Path,
) -> None:
    path = tmp_path / "raw.sqlite"
    SqliteRawStore(path)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DROP TRIGGER raw_run_response_links")
        connection.execute(
            "ALTER TABLE raw_attempts DROP COLUMN response_received"
        )
    snapshot = path.read_bytes()
    with pytest.raises(RawStorageError, match="response-presence migration"):
        SqliteRawStore(path)
    assert path.read_bytes() == snapshot


def test_import_preserves_exact_archived_receipt_and_bytes(
    tmp_path: Path, complete_result: AcquisitionResult
) -> None:
    archive = tmp_path / "source.sqlite"
    target = tmp_path / "central.sqlite"
    original = capture_raw(complete_result, SqliteRawStore(archive))
    digest = sha256(archive.read_bytes()).hexdigest()
    key = original.run_id, original.request_id
    assert (
        SqliteRawStore(target).import_verified_run(archive, *key) == original
    )
    assert (
        SqliteRawStore(target).import_verified_run(archive, *key) == original
    )
    assert read_raw_archive(target) == read_raw_archive(archive)
    assert len(read_raw_archive(target)) == 1
    assert sha256(archive.read_bytes()).hexdigest() == digest


@pytest.mark.parametrize("error", [None, FailureCode.PAGE_LIMIT])
def test_import_preserves_unavailable_handoff_status(
    tmp_path: Path,
    complete_result: AcquisitionResult,
    error: FailureCode | None,
) -> None:
    archive = tmp_path / "source.sqlite"
    failed = replace(complete_result, pages=(), error=error)
    original = capture_raw(failed, SqliteRawStore(archive))
    store = SqliteRawStore(tmp_path / "central.sqlite")
    key = original.run_id, original.request_id
    assert store.import_verified_run(archive, *key) == original
    assert store.import_verified_run(archive, *key) == original
    assert original.status is not RawRunStatus.COMPLETE
    with pytest.raises(RawBatchUnavailableError):
        store.load_complete_batch(*key)


def test_import_rejects_conflicting_capture_without_overwriting_either_store(
    tmp_path: Path, complete_result: AcquisitionResult
) -> None:
    archive = tmp_path / "source.sqlite"
    target = tmp_path / "central.sqlite"
    capture_raw(complete_result, SqliteRawStore(archive))
    (attempt,) = complete_result.attempts
    assert attempt.response is not None
    response = replace(attempt.response, body=attempt.response.body + b" ")
    changed = replace(
        complete_result, attempts=(replace(attempt, response=response),)
    )
    receipt = capture_raw(changed, SqliteRawStore(target))
    before = archive.read_bytes(), target.read_bytes()
    with pytest.raises(ReplayConflictError, match="identity conflicts"):
        SqliteRawStore(target).import_verified_run(
            archive, receipt.run_id, receipt.request_id
        )
    assert (archive.read_bytes(), target.read_bytes()) == before


def test_import_failure_rolls_back_and_retry_succeeds(
    tmp_path: Path,
    complete_result: AcquisitionResult,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = tmp_path / "source.sqlite"
    target = tmp_path / "central.sqlite"
    original = capture_raw(complete_result, SqliteRawStore(archive))
    key = original.run_id, original.request_id
    store = SqliteRawStore(target)
    with monkeypatch.context() as patch:
        patch.setattr(
            "stock_radar.ingestion.raw_capture.sqlite_store._insert_capture",
            _interrupted_insert,
        )
        with pytest.raises(RuntimeError, match="simulated interruption"):
            store.import_verified_run(archive, *key)
    assert not read_raw_archive(target)
    assert (
        SqliteRawStore(target).import_verified_run(archive, *key) == original
    )


def _interrupted_insert(connection: sqlite3.Connection, *args: object) -> None:
    connection.execute(
        "INSERT INTO raw_attempts VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("interrupted", "request", 1, 1, "{}", "instant", None, 0),
    )
    raise RuntimeError("simulated interruption")


def test_import_rejects_corrupt_source_before_copy(
    tmp_path: Path, complete_result: AcquisitionResult
) -> None:
    archive = tmp_path / "source.sqlite"
    target = tmp_path / "central.sqlite"
    receipt = capture_raw(complete_result, SqliteRawStore(archive))
    with closing(sqlite3.connect(archive)) as connection, connection:
        connection.execute("DROP TRIGGER raw_payloads_no_update")
        connection.execute(
            "UPDATE raw_payloads SET body = zeroblob(byte_count)"
        )
    store = SqliteRawStore(target)
    with pytest.raises(RawIntegrityError, match="payload integrity"):
        store.import_verified_run(archive, receipt.run_id, receipt.request_id)
    assert not read_raw_archive(target)
