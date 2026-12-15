"""Physical daily prices, including identity-unresolved raw observations."""

from decimal import Decimal
from hashlib import sha256
import json
import sqlite3
from typing import cast
from datetime import date

from stock_radar.ingestion.contracts.price_bar import (
    PriceBar,
    utc_trading_date,
)
from stock_radar.ingestion.contracts.ingestion_requests import IngestionRequest
from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.contracts.raw_capture import (
    CommittedRawBatch,
    CommittedRawPayload,
)
from stock_radar.ingestion.contracts.security_master import SecurityMaster
from stock_radar.ingestion.normalization.security_master import (
    project_security_binding,
)
from stock_radar.ingestion.persistence.decoding import StoredAssessment
from stock_radar.ingestion.persistence.financial_identity import (
    _stored_assertions,
)
from stock_radar.ingestion.persistence.readback import (
    _ASSESSMENTS,
    decode_assessment_row,
    validate_audit,
)
from stock_radar.ingestion.normalization.massive_price_bars import (
    _check_profile_fields,
    _number,
    _read_records,
    _revision_fingerprint,
    _timestamp,
)
from stock_radar.ingestion.raw_capture.sqlite_store import (
    ArchivedRawRun,
    _read_archive_runs,
)

_CREATE = """
CREATE TABLE stock_prices (
    storage_id TEXT PRIMARY KEY NOT NULL,
    observation_id TEXT UNIQUE REFERENCES canonical_observations,
    revision_id TEXT REFERENCES canonical_revisions,
    raw_payload_id TEXT NOT NULL REFERENCES raw_payloads,
    security_id TEXT,
    ticker TEXT NOT NULL,
    exchange_mic TEXT,
    identity_status TEXT NOT NULL CHECK (identity_status IN ('binding_verified', 'binding_recorded', 'unresolved')),
    currency TEXT,
    session_date TEXT NOT NULL CHECK (date(session_date, '+0 days') IS session_date),
    open TEXT NOT NULL,
    high TEXT NOT NULL,
    low TEXT NOT NULL,
    close TEXT NOT NULL,
    volume BLOB NOT NULL CHECK (typeof(volume) IN ('integer', 'text')),
    vwap TEXT,
    transaction_count INTEGER CHECK (transaction_count IS NULL OR transaction_count >= 0),
    adjustment_status TEXT NOT NULL CHECK (adjustment_status = 'unadjusted'),
    provider TEXT NOT NULL,
    source_timestamp_ms INTEGER NOT NULL CHECK (typeof(source_timestamp_ms) = 'integer'),
    source_record_key TEXT NOT NULL,
    source_revision_fingerprint TEXT NOT NULL,
    binding_evidence_reference TEXT,
    record_index INTEGER NOT NULL,
    retrieved_at TEXT NOT NULL,
    pit_status TEXT NOT NULL CHECK (pit_status = 'pit_unknown'),
    available_at TEXT CHECK (available_at IS NULL),
    CHECK ((identity_status = 'unresolved' AND security_id IS NULL
            AND currency IS NULL AND binding_evidence_reference IS NULL
            AND observation_id IS NULL AND revision_id IS NULL)
        OR (identity_status <> 'unresolved' AND security_id IS NOT NULL
            AND currency IS NOT NULL AND binding_evidence_reference IS NOT NULL
            AND observation_id IS NOT NULL AND revision_id IS NOT NULL))
)
"""
_INDEXES = {
    "ticker_session": "ticker, session_date, source_revision_fingerprint",
    "security_session": "security_id, session_date",
    "session": "session_date",
    "revision": "revision_id",
}
_PICK = """
 WHERE r.record_type = 'price_bar'
 AND a.assessment_id = (
     SELECT min(other.assessment_id) FROM canonical_assessments other
     WHERE other.observation_id = o.observation_id
 )
"""


def initialize_stock_prices(connection: sqlite3.Connection) -> None:
    if not _table_exists(connection, "stock_prices"):
        connection.execute(_CREATE)
    else:
        _upgrade_stock_prices(connection)
    recover_raw_prices(connection)
    backfill_stock_prices(connection)
    for name, columns in _INDEXES.items():
        connection.execute(
            f"CREATE INDEX stock_prices_{name} ON stock_prices ({columns})"
        )
    connection.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS stock_prices_raw_revision "
        "ON stock_prices(ticker, session_date, source_revision_fingerprint) "
        "WHERE observation_id IS NULL"
    )


def backfill_stock_prices(connection: sqlite3.Connection) -> None:
    """Idempotently validate and project the already admitted observations."""
    synchronize_stock_prices(connection)
    expected = connection.execute(
        "SELECT count(*) FROM canonical_observations "
        "JOIN canonical_revisions USING (revision_id) WHERE record_type = 'price_bar'"
    ).fetchone()[0]
    actual = connection.execute(
        "SELECT count(*) FROM stock_prices WHERE observation_id IS NOT NULL"
    ).fetchone()[0]
    if expected != actual:
        raise sqlite3.IntegrityError("stock price projection count differs")


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
        is not None
    )


def _upgrade_stock_prices(connection: sqlite3.Connection) -> None:
    columns = {
        row[1] for row in connection.execute("PRAGMA table_info(stock_prices)")
    }
    if "storage_id" in columns:
        return
    connection.execute("ALTER TABLE stock_prices RENAME TO stock_prices_v3")
    connection.execute(_CREATE)
    _copy_v3_prices(connection)
    connection.execute("DROP TABLE stock_prices_v3")


def _copy_v3_prices(connection: sqlite3.Connection) -> None:
    columns = (
        "observation_id, revision_id, raw_payload_id, security_id, ticker, "
    )
    columns += "exchange_mic, identity_status, currency, session_date, open, high, low, "
    columns += (
        "close, volume, adjustment_status, provider, source_timestamp_ms, "
    )
    columns += "source_record_key, source_revision_fingerprint, binding_evidence_reference, "
    columns += "record_index, pit_status, available_at"
    for row in connection.execute(f"SELECT {columns} FROM stock_prices_v3"):
        values = list(row)
        retrieved_at = _retrieval_time(connection, values[2], values[21])
        stock_values = _v3_values(values, retrieved_at)
        connection.execute(_INSERT, stock_values)


def _v3_values(row: list[object], retrieved_at: str) -> tuple[object, ...]:
    storage_id = "canonical:" + str(row[0])
    return (
        storage_id,
        *row[:14],
        None,
        None,
        *row[14:21],
        retrieved_at,
        *row[21:],
    )


def _retrieval_time(
    connection: sqlite3.Connection, payload_id: object, fallback: object
) -> str:
    row = connection.execute(
        "SELECT a.retrieved_at FROM raw_payloads p JOIN raw_attempts a "
        "USING(run_id, request_id, ordinal) WHERE p.raw_payload_id=?",
        (payload_id,),
    ).fetchone()
    return str(row[0] if row else fallback or "")


def recover_raw_prices(connection: sqlite3.Connection) -> int:
    """Persist validated captured bars without inventing missing identity."""
    rows = _raw_price_rows(connection)
    return sum(_insert_unresolved(connection, row) for row in rows)


def recover_raw_batch(
    connection: sqlite3.Connection, batch: CommittedRawBatch
) -> int:
    if (
        batch.request.provider is not Provider.MASSIVE
        or batch.request.scope is not Scope.MARKET_PRICES
    ):
        raise ValueError("a committed Massive daily-price batch is required")
    rows: dict[tuple[str, str, str], tuple[object, ...]] = {}
    for payload in batch.payloads:
        for key, row in _payload_price_rows(batch.request, payload).items():
            current = rows.get(key)
            if current is None or _raw_rank(row) < _raw_rank(current):
                rows[key] = row
    return sum(_insert_unresolved(connection, row) for row in rows.values())


def _raw_price_rows(
    connection: sqlite3.Connection,
) -> tuple[tuple[object, ...], ...]:
    rows: dict[tuple[str, str, str], tuple[object, ...]] = {}
    for run in _read_archive_runs(connection):
        if not _is_price_run(run) or run.batch is None:
            continue
        for payload in run.batch.payloads:
            for key, row in _payload_price_rows(run.request, payload).items():
                current = rows.get(key)
                if current is None or _raw_rank(row) < _raw_rank(current):
                    rows[key] = row
    return tuple(rows[key] for key in sorted(rows))


def _is_price_run(run: ArchivedRawRun) -> bool:
    return (
        run.batch is not None
        and run.request.provider is Provider.MASSIVE
        and run.request.scope is Scope.MARKET_PRICES
    )


def _payload_price_rows(
    request: IngestionRequest, payload: CommittedRawPayload
) -> dict[tuple[str, str, str], tuple[object, ...]]:
    ticker = payload.reference.page.identifier
    result = {}
    for index, record in enumerate(
        _read_records(payload.response.body, ticker)
    ):
        result.update(
            _mapped_raw_record(request, payload, ticker, index, record)
        )
    return result


def _mapped_raw_record(
    request: IngestionRequest,
    payload: CommittedRawPayload,
    ticker: str,
    index: int,
    record: object,
) -> dict[tuple[str, str, str], tuple[object, ...]]:
    if not isinstance(record, dict):
        raise sqlite3.IntegrityError("captured price record is malformed")
    timestamp, day, values = _validated_raw_values(request, ticker, record)
    fingerprint = _revision_fingerprint(timestamp, values)
    key = (ticker, day.isoformat(), fingerprint)
    row = _unresolved_storage_row(
        payload,
        ticker,
        index,
        day.isoformat(),
        timestamp,
        values,
        record,
        fingerprint,
    )
    return {key: (_storage_id(*key), *row)}


def _validated_raw_values(
    request: IngestionRequest, ticker: str, record: dict[str, object]
) -> tuple[int, date, tuple[Decimal, ...]]:
    _check_profile_fields(record, ticker)
    timestamp = _timestamp(record.get("t"))
    day = utc_trading_date(timestamp)
    if not request.start_date <= day <= request.end_date:
        raise sqlite3.IntegrityError(
            "captured price is outside its request window"
        )
    values = tuple(
        _number(record.get(key), key) for key in ("o", "h", "l", "c", "v")
    )
    _validate_ohlcv(values)
    return timestamp, day, values


def _unresolved_storage_row(
    payload: CommittedRawPayload,
    ticker: str,
    index: int,
    day: str,
    timestamp: int,
    values: tuple[Decimal, ...],
    record: dict[str, object],
    fingerprint: str,
) -> tuple[object, ...]:
    raw_key = _raw_record_key(ticker, day)
    vwap = _optional_decimal(record.get("vw"), "vw")
    count = _optional_count(record.get("n"))
    ref = payload.reference
    identity = (
        None,
        None,
        ref.raw_payload_id,
        None,
        ticker,
        None,
        "unresolved",
        None,
    )
    prices = (day, *map(str, values[:4]), _volume(values[4]), vwap, count)
    source = (
        "unadjusted",
        "massive",
        timestamp,
        raw_key,
        fingerprint,
        None,
        index,
        ref.retrieved_at.isoformat(),
    )
    return (*identity, *prices, *source, "pit_unknown", None)


def _validate_ohlcv(values: tuple[Decimal, ...]) -> None:
    open_price, high, low, close, volume = values
    if min(open_price, high, low, close) <= 0 or volume < 0:
        raise sqlite3.IntegrityError("captured price has invalid OHLCV values")
    if low > min(open_price, close) or high < max(open_price, close):
        raise sqlite3.IntegrityError("captured price range is inconsistent")


def _optional_decimal(value: object, field: str) -> str | None:
    return str(_number(value, field)) if value is not None else None


def _optional_count(value: object) -> int | None:
    if value is None:
        return None
    count = _number(value, "n")
    if count < 0 or count != count.to_integral_value():
        raise sqlite3.IntegrityError("invalid transaction count")
    return int(count)


def _storage_id(ticker: str, session: str, fingerprint: str) -> str:
    identity = json.dumps(
        (ticker, session, fingerprint), separators=(",", ":")
    )
    return "raw:" + sha256(identity.encode()).hexdigest()


def _raw_rank(row: tuple[object, ...]) -> tuple[str, str, int]:
    return str(row[24]), str(row[3]), int(str(row[23]))


def _raw_record_key(ticker: str, session: str) -> str:
    identity = json.dumps(
        ("massive/raw-daily/unadjusted/v1", ticker, session),
        separators=(",", ":"),
    )
    return "raw-v1:" + sha256(identity.encode()).hexdigest()


_INSERT = (
    "INSERT INTO stock_prices VALUES ("
    + ",".join("?" for _ in range(27))
    + ")"
)


def _insert_unresolved(
    connection: sqlite3.Connection, row: tuple[object, ...]
) -> bool:
    exists = connection.execute(
        "SELECT storage_id, observation_id, vwap, transaction_count "
        "FROM stock_prices WHERE ticker=? AND session_date=? "
        "AND source_revision_fingerprint=?",
        (row[5], row[9], row[21]),
    ).fetchone()
    if exists is None:
        connection.execute(_INSERT, row)
        return True
    elif exists[1] is not None:
        connection.execute(
            "UPDATE stock_prices SET vwap=COALESCE(vwap,?), "
            "transaction_count=COALESCE(transaction_count,?) WHERE storage_id=?",
            (row[15], row[16], exists[0]),
        )
    return False


def synchronize_stock_prices(
    connection: sqlite3.Connection,
    write_id: str | None = None,
) -> None:
    if not connection.in_transaction:
        raise sqlite3.IntegrityError(
            "stock price projection requires a transaction"
        )
    prior_factory = connection.row_factory
    connection.row_factory = sqlite3.Row
    try:
        rows = _price_assessments(connection, write_id)
        if rows:
            _sync_prices(connection, rows)
    except (ValueError, TypeError, KeyError, IndexError) as error:
        raise sqlite3.IntegrityError(
            "invalid canonical price assessment"
        ) from error
    finally:
        connection.row_factory = prior_factory


def _price_assessments(
    connection: sqlite3.Connection,
    write_id: str | None,
) -> list[sqlite3.Row]:
    if write_id is None:
        return connection.execute(_ASSESSMENTS + _PICK).fetchall()
    return connection.execute(
        _ASSESSMENTS
        + _PICK
        + " AND EXISTS (SELECT 1 FROM canonical_assessments added"
        " WHERE added.observation_id = o.observation_id AND added.first_write_id = ?)",
        (write_id,),
    ).fetchall()


def _sync_prices(
    connection: sqlite3.Connection, rows: list[sqlite3.Row]
) -> None:
    assertions = _stored_assertions(connection)
    for write_id in {row["first_write_id"] for row in rows}:
        validate_audit(connection, write_id)
    for row in rows:
        stored = decode_assessment_row(row)
        existing = connection.execute(
            "SELECT * FROM stock_prices WHERE observation_id = ?",
            (stored.observation_id,),
        ).fetchone()
        if existing is None:
            values = price_values(stored, _exchange(stored, assertions))
            existing = _matching_unresolved(connection, values)
            if existing is None:
                connection.execute(_INSERT, values)
            else:
                _promote_unresolved(connection, existing[0], values)
        elif not _matches_price(existing, stored, assertions):
            raise sqlite3.IntegrityError(
                "stock price projection conflicts with canonical data"
            )


def _matching_unresolved(
    connection: sqlite3.Connection, values: tuple[object, ...]
) -> sqlite3.Row | None:
    connection.row_factory = sqlite3.Row
    return cast(
        sqlite3.Row | None,
        connection.execute(
            "SELECT storage_id FROM stock_prices WHERE observation_id IS NULL "
            "AND ticker=? AND session_date=? AND source_revision_fingerprint=?",
            (values[5], values[9], values[21]),
        ).fetchone(),
    )


def _promote_unresolved(
    connection: sqlite3.Connection, storage_id: str, values: tuple[object, ...]
) -> None:
    names = tuple(
        row[1] for row in connection.execute("PRAGMA table_info(stock_prices)")
    )
    keep = {"vwap", "transaction_count"}
    indexes = tuple(
        i for i, name in enumerate(names) if i and name not in keep
    )
    updates = ", ".join(f"{names[i]}=?" for i in indexes)
    connection.execute(
        f"UPDATE stock_prices SET {updates} WHERE storage_id=?",
        (*(values[i] for i in indexes), storage_id),
    )


def _matches_price(
    existing: sqlite3.Row,
    stored: StoredAssessment,
    assertions: tuple[SecurityMaster, ...],
) -> bool:
    values = price_values(stored, _exchange(stored, assertions))
    return bool(
        existing["revision_id"] == values[2]
        and existing["raw_payload_id"] == values[3]
        and existing["source_revision_fingerprint"] == values[21]
        and existing["identity_status"] == values[7]
        and existing["pit_status"] == values[25]
        and existing["available_at"] == values[26]
    )


def _exchange(
    stored: StoredAssessment, assertions: tuple[SecurityMaster, ...]
) -> str | None:
    bar = stored.candidate
    if not isinstance(bar, PriceBar):
        raise ValueError("canonical price expected")
    binding = project_security_binding(
        assertions, bar.source_symbol, bar.trading_date
    ).binding
    if binding is None or (
        binding.security_id,
        binding.currency,
        binding.evidence_reference,
    ) != (
        bar.security_id,
        bar.currency,
        bar.lineage.binding_evidence_reference,
    ):
        return None
    return binding.exchange


def price_values(
    stored: StoredAssessment, exchange: str | None
) -> tuple[object, ...]:
    bar = stored.candidate
    if not isinstance(bar, PriceBar):
        raise ValueError("canonical price expected")
    lineage = bar.lineage
    return (
        "canonical:" + stored.observation_id,
        stored.observation_id,
        stored.revision_id,
        lineage.raw_payload_id,
        bar.security_id,
        bar.source_symbol,
        exchange,
        "binding_verified" if exchange else "binding_recorded",
        bar.currency,
        bar.trading_date.isoformat(),
        *_ohlcv_and_source(bar),
        None,
        None,
        "unadjusted",
        lineage.provider.value,
        bar.source_timestamp_ms,
        bar.source_record_key,
        bar.source_revision_fingerprint,
        lineage.binding_evidence_reference,
        lineage.record_index,
        lineage.ingested_at.isoformat(),
        stored.disposition.classification.value,
        stored.disposition.available_at,
    )


def _ohlcv_and_source(bar: PriceBar) -> tuple[object, ...]:
    return (
        *map(str, (bar.open, bar.high, bar.low, bar.close)),
        _volume(bar.volume),
    )


def _volume(value: Decimal) -> int | str:
    if 0 <= value <= 2**63 - 1 and value == value.to_integral_value():
        return int(value)
    return str(value)
