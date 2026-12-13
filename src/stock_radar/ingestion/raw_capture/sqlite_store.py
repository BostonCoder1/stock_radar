"""Persist raw evidence and verify it before exposing a complete batch."""

from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import sqlite3

from stock_radar.ingestion.contracts.http_responses import HttpResponse
from stock_radar.ingestion.contracts.ingestion_requests import IngestionRequest
from stock_radar.ingestion.contracts.filing_record import (
    PRIMARY_FILING_DOCUMENT,
)
from stock_radar.ingestion.contracts.http_requests import PageRequest
from stock_radar.ingestion.contracts.provider_types import Provider
from stock_radar.ingestion.contracts.raw_capture import (
    CommittedRawBatch,
    CommittedRawPayload,
    InvalidCaptureError,
    RawBatchUnavailableError,
    RawIntegrityError,
    RawPayloadRef,
    RawRunReceipt,
    RawRunStatus,
    RawStorageError,
    ReplayConflictError,
)
from stock_radar.ingestion.raw_capture.metadata import (
    safe_page,
    safe_response_headers,
)
from stock_radar.ingestion.raw_capture.continuations import (
    verify_stored_continuations,
)
from stock_radar.ingestion.raw_capture.records import (
    AttemptRow,
    PayloadRow,
    RunRow,
    decode_page,
    decode_request,
    payload_id,
    request_digest,
)

LOGGER = logging.getLogger(__name__)
SCHEMA = Path(__file__).with_name("schema.sql")


class SqliteRawStore:
    """Use a dedicated connection per operation against a durable file."""

    def __init__(self, database_path: Path) -> None:
        self._database_path = database_path.absolute()
        try:
            _create_private_file(self._database_path)
            with closing(self._connect()) as connection, connection:
                connection.executescript(SCHEMA.read_text(encoding="utf-8"))
                _require_raw_capture_schema(connection)
        except (OSError, sqlite3.Error):
            LOGGER.error("raw_storage_initialization_failed")
            raise RawStorageError(
                "raw storage initialization failed"
            ) from None

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._database_path, isolation_level=None)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA recursive_triggers = ON")
            connection.execute("PRAGMA synchronous = FULL")
        except sqlite3.Error:
            connection.close()
            raise
        return connection

    @contextmanager
    def _transaction(
        self,
        identity: tuple[str, str],
        *,
        write: bool = False,
    ) -> Iterator[sqlite3.Connection]:
        try:
            with closing(self._connect()) as connection, connection:
                connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield connection
        except sqlite3.Error:
            LOGGER.error(
                "raw_storage_operation_failed",
                extra={"run_id": identity[0], "request_id": identity[1]},
            )
            raise RawStorageError("raw storage operation failed") from None

    def commit_capture(
        self,
        run: RunRow,
        attempts: tuple[AttemptRow, ...],
        payloads: tuple[PayloadRow, ...],
    ) -> RawRunReceipt:
        """Store the evidence in one transaction or return an exact replay."""
        identity = (run.run_id, run.request_id)
        with self._transaction(identity, write=True) as connection:
            existing = _read_run(connection, identity)
            if existing is None:
                committed_at = datetime.now(timezone.utc).isoformat()
                _insert_capture(
                    connection, run, attempts, payloads, committed_at
                )
            else:
                stored_run, committed_at = existing
                if (stored_run, *_read_rows(connection, identity)) != (
                    run,
                    attempts,
                    payloads,
                ):
                    raise ReplayConflictError("raw run evidence differs")
            receipt = _make_receipt(run, committed_at, payloads)
        return receipt

    def import_verified_run(
        self, archive: Path, run_id: str, request_id: str
    ) -> RawRunReceipt:
        """Import an immutable archived run under its original capture identity."""
        identity = (run_id, request_id)
        run, committed_at, attempts, payloads = _read_import_run(
            archive, identity
        )
        with self._transaction(identity, write=True) as connection:
            stored = _read_run(connection, identity)
            if stored is None:
                _insert_capture(
                    connection, run, attempts, payloads, committed_at
                )
            elif stored != (run, committed_at) or _read_rows(
                connection, identity
            ) != (
                attempts,
                payloads,
            ):
                raise ReplayConflictError(
                    "archived raw run identity conflicts"
                )
        return _make_receipt(run, committed_at, payloads)

    def load_complete_batch(
        self,
        run_id: str,
        request_id: str,
    ) -> CommittedRawBatch:
        """Read a consistent snapshot and verify all response bytes."""
        identity = (run_id, request_id)
        try:
            with self._transaction(identity) as connection:
                return _load_verified_batch(connection, identity)
        except RawIntegrityError:
            LOGGER.error(
                "raw_integrity_failure",
                extra={"run_id": run_id, "request_id": request_id},
            )
            raise


@dataclass(frozen=True)
class ArchivedRawRun:
    """Verified ledger evidence, with a batch only for a complete capture."""

    request: IngestionRequest
    receipt: RawRunReceipt
    batch: CommittedRawBatch | None


def read_raw_archive(database_path: Path) -> tuple[ArchivedRawRun, ...]:
    """Read a settled archive without creating files or initializing schema."""
    with _archive_connection(database_path) as connection:
        return _read_archive_runs(connection)


@dataclass(frozen=True)
class SecInventoryRun:
    """Inspected SEC pages for inventory only, including incomplete runs."""

    run: ArchivedRawRun
    inspected_pages: tuple[CommittedRawPayload, ...]


def read_sec_inventory_archive(
    database_path: Path,
) -> tuple[SecInventoryRun, ...]:
    """Verify immutable SEC evidence without granting complete-batch admission."""
    with _archive_connection(database_path) as connection:
        return tuple(
            _sec_inventory_run(connection, run)
            for run in _read_archive_runs(connection)
            if run.request.provider is Provider.SEC_EDGAR
        )


def _sec_inventory_run(
    connection: sqlite3.Connection, run: ArchivedRawRun
) -> SecInventoryRun:
    if run.batch is not None:
        return SecInventoryRun(run, run.batch.payloads)
    attempts, payloads = _read_rows(
        connection, (run.receipt.run_id, run.receipt.request_id)
    )
    indexed = _verified_payloads(attempts, payloads)
    pages = []
    for attempt in attempts:
        if attempt.inspection_json is None:
            continue
        payload = _inspected_payload(indexed, attempt)
        pages.append(_make_payload(run.receipt, attempt, payload))
    return SecInventoryRun(run, tuple(pages))


def _inspected_payload(
    indexed: dict[int, PayloadRow], attempt: AttemptRow
) -> PayloadRow:
    payload = indexed.get(attempt.ordinal)
    if (
        payload is None
        or not payload.body_complete
        or not 200 <= payload.http_status < 300
    ):
        raise RawIntegrityError("inspected SEC page has no complete response")
    return payload


@contextmanager
def _archive_connection(database_path: Path) -> Iterator[sqlite3.Connection]:
    archive = database_path.resolve()
    if not archive.is_file() or any(
        archive.with_name(archive.name + suffix).exists()
        for suffix in ("-wal", "-shm", "-journal")
    ):
        raise RawStorageError("raw archive is missing or has SQLite sidecars")
    try:
        with closing(_open_archive(archive)) as connection:
            yield connection
    except (sqlite3.Error, OSError):
        raise RawStorageError("raw archive could not be read") from None
    except (InvalidCaptureError, KeyError, TypeError, ValueError):
        raise RawIntegrityError("invalid stored raw metadata") from None


def _open_archive(archive: Path) -> sqlite3.Connection:
    return sqlite3.connect(archive.as_uri() + "?mode=ro&immutable=1", uri=True)


def _read_archive_runs(
    connection: sqlite3.Connection,
) -> tuple[ArchivedRawRun, ...]:
    _verify_archive_database(connection)
    return tuple(
        _read_archive_run(connection, RunRow(*row[:-1]), row[-1])
        for row in connection.execute(
            "SELECT * FROM raw_ingestion_runs ORDER BY run_id, request_id"
        )
    )


def _verify_archive_database(connection: sqlite3.Connection) -> None:
    _require_raw_capture_schema(connection)
    if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise RawIntegrityError("raw archive SQLite integrity check failed")
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise RawIntegrityError("raw archive foreign key check failed")


def _read_archive_run(
    connection: sqlite3.Connection, run: RunRow, committed_at: str
) -> ArchivedRawRun:
    attempts, payloads = _read_rows(connection, (run.run_id, run.request_id))
    return _verified_archive_run(run, committed_at, attempts, payloads)


def _read_import_run(
    archive: Path, identity: tuple[str, str]
) -> tuple[RunRow, str, tuple[AttemptRow, ...], tuple[PayloadRow, ...]]:
    with _archive_connection(archive) as connection:
        _verify_archive_database(connection)
        found = _read_run(connection, identity)
        if found is None:
            raise RawBatchUnavailableError("archived raw run is unavailable")
        run, committed_at = found
        attempts, payloads = _read_rows(connection, identity)
        _verified_archive_run(run, committed_at, attempts, payloads)
        return run, committed_at, attempts, payloads


def _verified_archive_run(
    run: RunRow,
    committed_at: str,
    attempts: tuple[AttemptRow, ...],
    payloads: tuple[PayloadRow, ...],
) -> ArchivedRawRun:
    request = decode_request(run.request_json)
    if (request.run_id, request.request_id, request.provider.value) != (
        run.run_id,
        run.request_id,
        run.source,
    ):
        raise RawIntegrityError("raw request identity differs from its ledger")
    _check_archive_attempts(run, attempts)
    if run.status == RawRunStatus.COMPLETE:
        batch = _verified_batch(run, committed_at, attempts, payloads)
        return ArchivedRawRun(request, batch.receipt, batch)
    _verified_payloads(attempts, payloads)
    receipt = _make_receipt(run, committed_at, payloads)
    _verify_reference_attempts(request, attempts, receipt)
    return ArchivedRawRun(request, receipt, None)


def _check_archive_attempts(
    run: RunRow, attempts: tuple[AttemptRow, ...]
) -> None:
    if request_digest(run.request_json) != run.request_hash:
        raise RawIntegrityError("raw request hash mismatch")
    ordinals = tuple(attempt.ordinal for attempt in attempts)
    if ordinals != tuple(range(1, run.attempt_count + 1)):
        raise RawIntegrityError("raw attempt sequence mismatch")
    if (
        sum(attempt.inspection_json is not None for attempt in attempts)
        != run.page_count
    ):
        raise RawIntegrityError("raw validated page count mismatch")


def _create_private_file(database_path: Path) -> None:
    try:
        descriptor = os.open(
            database_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600
        )
    except FileExistsError:
        return
    os.close(descriptor)


def _require_raw_capture_schema(connection: sqlite3.Connection) -> None:
    table = connection.execute(
        "SELECT wr FROM pragma_table_list('raw_payloads')"
        " WHERE schema = 'main' AND type = 'table'"
    ).fetchone()
    if table != (1,):
        raise RawStorageError(
            "raw_payloads requires migration to WITHOUT ROWID"
        )
    response_column = connection.execute(
        "SELECT 1 FROM pragma_table_info('raw_attempts')"
        " WHERE name = 'response_received' AND type = 'INTEGER'"
        ' AND "notnull" = 1'
    ).fetchone()
    if response_column is None:
        raise RawStorageError(
            "raw_attempts requires response-presence migration"
        )


def _read_run(
    connection: sqlite3.Connection,
    identity: tuple[str, str],
) -> tuple[RunRow, str] | None:
    row = connection.execute(
        "SELECT * FROM raw_ingestion_runs WHERE run_id = ? AND request_id = ?",
        identity,
    ).fetchone()
    return None if row is None else (RunRow(*row[:-1]), row[-1])


def _read_rows(
    connection: sqlite3.Connection,
    identity: tuple[str, str],
) -> tuple[tuple[AttemptRow, ...], tuple[PayloadRow, ...]]:
    attempts = connection.execute(
        "SELECT * FROM raw_attempts WHERE run_id = ? AND request_id = ?"
        " ORDER BY ordinal",
        identity,
    )
    payloads = connection.execute(
        "SELECT * FROM raw_payloads WHERE run_id = ? AND request_id = ?"
        " ORDER BY ordinal",
        identity,
    )
    return (
        tuple(AttemptRow(*row) for row in attempts),
        tuple(PayloadRow(*row) for row in payloads),
    )


def _insert_capture(
    connection: sqlite3.Connection,
    run: RunRow,
    attempts: tuple[AttemptRow, ...],
    payloads: tuple[PayloadRow, ...],
    committed_at: str,
) -> None:
    connection.executemany(
        "INSERT INTO raw_attempts VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        attempts,
    )
    connection.executemany(
        "INSERT INTO raw_payloads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        payloads,
    )
    connection.execute(
        "INSERT INTO raw_ingestion_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (*run, committed_at),
    )


def _make_receipt(
    run: RunRow,
    committed_at: str,
    payloads: tuple[PayloadRow, ...],
) -> RawRunReceipt:
    return RawRunReceipt(
        run.run_id,
        run.request_id,
        Provider(run.source),
        run.request_hash,
        run.attempt_count,
        run.page_count,
        RawRunStatus(run.status),
        datetime.fromisoformat(committed_at),
        bool(run.traversal_complete),
        bool(run.window_verified),
        run.error_code,
        tuple(
            safe_page(decode_page(page))
            for page in json.loads(run.pending_json)
        ),
        tuple(payload.raw_payload_id for payload in payloads),
    )


def _load_verified_batch(
    connection: sqlite3.Connection,
    identity: tuple[str, str],
) -> CommittedRawBatch:
    existing = _read_run(connection, identity)
    if existing is None or existing[0].status != RawRunStatus.COMPLETE:
        raise RawBatchUnavailableError("complete raw run is unavailable")
    run, committed_at = existing
    try:
        attempts, payloads = _read_rows(connection, identity)
        return _verified_batch(run, committed_at, attempts, payloads)
    except (InvalidCaptureError, KeyError, TypeError, ValueError):
        raise RawIntegrityError("invalid stored raw metadata") from None


def _verified_batch(
    run: RunRow,
    committed_at: str,
    attempts: tuple[AttemptRow, ...],
    payloads: tuple[PayloadRow, ...],
) -> CommittedRawBatch:
    if request_digest(run.request_json) != run.request_hash:
        raise RawIntegrityError("raw request hash mismatch")
    if len(attempts) != run.attempt_count:
        raise RawIntegrityError("raw attempt count mismatch")
    receipt = _make_receipt(run, committed_at, payloads)
    if receipt.pending:
        raise RawIntegrityError("complete raw run has pending pages")
    indexed = _verified_payloads(attempts, payloads)
    validated = _validated_payloads(run, attempts, indexed)
    request = decode_request(run.request_json)
    _verify_document_pages(request, validated)
    _verify_reference_attempts(request, attempts, receipt)
    return CommittedRawBatch(
        request,
        receipt,
        tuple(
            _make_payload(receipt, attempt, payload)
            for attempt, payload in validated
        ),
    )


def _verify_reference_attempts(
    request: IngestionRequest,
    attempts: tuple[AttemptRow, ...],
    receipt: RawRunReceipt,
) -> None:
    target = request.ticker_reference
    if target is None:
        return
    routes = tuple(
        decode_page(json.loads(attempt.page_json)) for attempt in attempts
    )
    if (
        len(attempts) > 1
        or receipt.page_count > 1
        or any(attempt.attempt_number != 1 for attempt in attempts)
        or any(page != target.page for page in (*routes, *receipt.pending))
    ):
        raise RawIntegrityError("stored dated reference lineage differs")


def _verify_document_pages(
    request: IngestionRequest, pages: tuple[tuple[AttemptRow, PayloadRow], ...]
) -> None:
    document = request.primary_document
    if document is None:
        return
    expected = PageRequest(PRIMARY_FILING_DOCUMENT, document.cik, document.url)
    routes = tuple(
        decode_page(json.loads(attempt.page_json)) for attempt, _ in pages
    )
    if routes != (expected,):
        raise RawIntegrityError("SEC primary document lineage differs")


def _verified_payloads(
    attempts: tuple[AttemptRow, ...],
    payloads: tuple[PayloadRow, ...],
) -> dict[int, PayloadRow]:
    if any(attempt.response_received not in (0, 1) for attempt in attempts):
        raise RawIntegrityError("invalid stored attempt response presence")
    expected = {
        (attempt.run_id, attempt.request_id, attempt.ordinal)
        for attempt in attempts
        if attempt.response_received
    }
    present = {(row.run_id, row.request_id, row.ordinal) for row in payloads}
    if expected - present:
        raise RawIntegrityError("raw response payload is missing")
    if present != expected or len(present) != len(payloads):
        raise RawIntegrityError("raw response payload linkage differs")
    for payload in payloads:
        _verify_payload(payload)
    return {payload.ordinal: payload for payload in payloads}


def _validated_payloads(
    run: RunRow,
    attempts: tuple[AttemptRow, ...],
    indexed: dict[int, PayloadRow],
) -> tuple[tuple[AttemptRow, PayloadRow], ...]:
    validated = []
    for attempt in attempts:
        if attempt.inspection_json is None:
            continue
        payload = indexed.get(attempt.ordinal)
        if payload is None:
            raise RawIntegrityError("validated response evidence is missing")
        if not payload.body_complete or not 200 <= payload.http_status < 300:
            raise RawIntegrityError(
                "validated response evidence is incomplete"
            )
        validated.append((attempt, payload))
    if not validated or len(validated) != run.page_count:
        raise RawIntegrityError("raw validated page count mismatch")
    if validated[-1][0].ordinal != run.attempt_count:
        raise RawIntegrityError("complete raw run has unvalidated attempts")
    verify_stored_continuations(tuple(attempt for attempt, _ in validated))
    return tuple(validated)


def _verify_payload(payload: PayloadRow) -> None:
    if (
        len(payload.body) != payload.byte_count
        or sha256(payload.body).hexdigest() != payload.sha256
        or payload.raw_payload_id
        != payload_id(payload.run_id, payload.request_id, payload.ordinal)
    ):
        raise RawIntegrityError("raw payload integrity check failed")


def _make_payload(
    receipt: RawRunReceipt,
    attempt: AttemptRow,
    payload: PayloadRow,
) -> CommittedRawPayload:
    reference = RawPayloadRef(
        payload.raw_payload_id,
        payload.sha256,
        payload.byte_count,
        receipt.source,
        receipt.run_id,
        receipt.request_id,
        attempt.ordinal,
        safe_page(decode_page(json.loads(attempt.page_json))),
        datetime.fromisoformat(attempt.retrieved_at),
    )
    response = HttpResponse(
        payload.http_status,
        safe_response_headers(
            tuple(tuple(pair) for pair in json.loads(payload.headers_json))
        ),
        payload.body,
        bool(payload.body_complete),
    )
    return CommittedRawPayload(reference, response)
