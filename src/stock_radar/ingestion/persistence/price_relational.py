"""Physical projection of admitted daily OHLCV observations."""

from decimal import Decimal
import sqlite3

from stock_radar.ingestion.contracts.price_bar import PriceBar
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

_CREATE = """
CREATE TABLE stock_prices (
    observation_id TEXT PRIMARY KEY NOT NULL REFERENCES canonical_observations,
    revision_id TEXT NOT NULL REFERENCES canonical_revisions,
    raw_payload_id TEXT NOT NULL REFERENCES raw_payloads,
    security_id TEXT NOT NULL,
    ticker TEXT NOT NULL,
    exchange_mic TEXT,
    identity_status TEXT NOT NULL CHECK (identity_status IN ('binding_verified', 'binding_recorded')),
    currency TEXT NOT NULL,
    session_date TEXT NOT NULL CHECK (date(session_date, '+0 days') IS session_date),
    open TEXT NOT NULL,
    high TEXT NOT NULL,
    low TEXT NOT NULL,
    close TEXT NOT NULL,
    volume BLOB NOT NULL CHECK (typeof(volume) IN ('integer', 'text')),
    adjustment_status TEXT NOT NULL CHECK (adjustment_status = 'unadjusted'),
    provider TEXT NOT NULL,
    source_timestamp_ms INTEGER NOT NULL CHECK (typeof(source_timestamp_ms) = 'integer'),
    source_record_key TEXT NOT NULL,
    source_revision_fingerprint TEXT NOT NULL,
    binding_evidence_reference TEXT NOT NULL,
    record_index INTEGER NOT NULL,
    pit_status TEXT NOT NULL CHECK (pit_status = 'pit_unknown'),
    available_at TEXT CHECK (available_at IS NULL)
)
"""
_INDEXES = {
    "ticker_session": "ticker, session_date",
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
    connection.execute(_CREATE)
    backfill_stock_prices(connection)
    for name, columns in _INDEXES.items():
        connection.execute(
            f"CREATE INDEX stock_prices_{name} ON stock_prices ({columns})"
        )


def backfill_stock_prices(connection: sqlite3.Connection) -> None:
    """Idempotently validate and project the already admitted observations."""
    synchronize_stock_prices(connection)
    expected = connection.execute(
        "SELECT count(*) FROM canonical_observations "
        "JOIN canonical_revisions USING (revision_id) WHERE record_type = 'price_bar'"
    ).fetchone()[0]
    actual = connection.execute(
        "SELECT count(*) FROM stock_prices"
    ).fetchone()[0]
    if expected != actual:
        raise sqlite3.IntegrityError("stock price projection count differs")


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
            placeholders = ", ".join("?" for _ in values)
            connection.execute(
                f"INSERT INTO stock_prices VALUES ({placeholders})", values
            )
        elif not _matches_price(existing, stored, assertions):
            raise sqlite3.IntegrityError(
                "stock price projection conflicts with canonical data"
            )


def _matches_price(
    existing: sqlite3.Row,
    stored: StoredAssessment,
    assertions: tuple[SecurityMaster, ...],
) -> bool:
    exchange = existing["exchange_mic"]
    if exchange is not None and exchange != _exchange(stored, assertions):
        return False
    return tuple(existing) == price_values(stored, exchange)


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
        stored.disposition.classification.value,
        stored.disposition.available_at,
    )


def _ohlcv_and_source(bar: PriceBar) -> tuple[object, ...]:
    return (
        *map(str, (bar.open, bar.high, bar.low, bar.close)),
        _volume(bar.volume),
        bar.adjustment_policy.value,
        bar.lineage.provider.value,
        bar.source_timestamp_ms,
        bar.source_record_key,
        bar.source_revision_fingerprint,
        bar.lineage.binding_evidence_reference,
        bar.lineage.record_index,
    )


def _volume(value: Decimal) -> int | str:
    if 0 <= value <= 2**63 - 1 and value == value.to_integral_value():
        return int(value)
    return str(value)
