"""Version and synchronize the assessed SEC relational projections."""

from collections.abc import Iterator
from pathlib import Path
import sqlite3

from stock_radar.ingestion.persistence.financial_identity import (
    refresh_sec_identities,
)
from stock_radar.ingestion.persistence.price_relational import (
    initialize_stock_prices,
)
from stock_radar.ingestion.persistence.readback import (
    _ASSESSMENTS,
    decode_assessment_row,
)

_SCHEMA_VERSION = 4
_FISCAL_SQL = Path(__file__).with_name("fiscal_projection.sql")
_IDENTITY_COLUMNS = (
    "ticker TEXT",
    "identity_status TEXT NOT NULL DEFAULT 'no_verified_mapping' "
    "CHECK (identity_status IN ('no_verified_mapping', 'historical_verified', "
    "'multiple_candidate_securities', 'historical_effective_interval_unknown', "
    "'conflicting_issuer_security_evidence'))",
    "company_name TEXT",
    "company_name_reference_date TEXT",
    "reference_ticker TEXT",
    "reference_ticker_date TEXT",
    "reference_ticker_candidates TEXT NOT NULL DEFAULT '[]' "
    "CHECK (json_valid(reference_ticker_candidates) "
    "AND json_type(reference_ticker_candidates) = 'array')",
)
_FISCAL_COLUMNS = (
    "observation_fy INTEGER",
    "observation_fp TEXT",
    "fiscal_status TEXT NOT NULL DEFAULT 'unresolved' "
    "CHECK (fiscal_status IN ('verified', 'unresolved'))",
    "period_type TEXT NOT NULL DEFAULT 'unresolved' "
    "CHECK (period_type IN ('unresolved', 'instant', 'quarter', 'annual', 'ytd'))",
    "filing_relation TEXT NOT NULL DEFAULT 'unresolved' "
    "CHECK (filing_relation IN ('unresolved', 'current', 'comparative'))",
    "source_report_date TEXT",
)
_EXTENSION_SQL = (
    "CREATE INDEX financial_facts_issuer_period_end "
    "ON financial_facts(issuer_cik, period_end)",
    "CREATE INDEX financial_facts_revision ON financial_facts(revision_id)",
    "CREATE INDEX sec_filings_revision ON sec_filings(revision_id)",
)
_TABLES = {"sec_filings": "filing_record", "financial_facts": "financial_fact"}
_KEYS = {
    "observation_id": "o.observation_id",
    "revision_id": "o.revision_id",
    "raw_payload_id": "o.raw_payload_id",
    "source_record_key": "r.source_record_key",
    "source_revision_fingerprint": "r.source_revision_fingerprint",
    "pit_status": "a.pit_classification",
    "available_at": "a.available_at",
}
_COMMON_FIELDS = "issuer_cik accession_number form_type filing_date"
_FIELDS = {
    "sec_filings": "report_date primary_document document_url",
    "financial_facts": (
        "security_id taxonomy concept value fiscal_year fiscal_period "
        "period_kind period_start period_end source_frame"
    ),
}
_METRIC = """
CASE WHEN json_extract(o.observation_json, '$.candidate.taxonomy') = 'us-gaap'
    THEN CASE json_extract(o.observation_json, '$.candidate.concept')
        WHEN 'Revenues' THEN 'reported_revenues'
        WHEN 'RevenueFromContractWithCustomerExcludingAssessedTax' THEN 'customer_contract_revenue_excluding_assessed_tax'
        WHEN 'NetIncomeLoss' THEN 'net_income_loss'
        WHEN 'GrossProfit' THEN 'gross_profit'
        WHEN 'OperatingIncomeLoss' THEN 'operating_income_loss'
        WHEN 'EarningsPerShareBasic' THEN 'earnings_per_share_basic'
        WHEN 'EarningsPerShareDiluted' THEN 'earnings_per_share_diluted'
        WHEN 'NetCashProvidedByUsedInOperatingActivities' THEN 'operating_cash_flow'
        WHEN 'PaymentsToAcquirePropertyPlantAndEquipment' THEN 'payments_to_acquire_ppe'
        WHEN 'Assets' THEN 'assets'
        WHEN 'Liabilities' THEN 'liabilities'
        WHEN 'StockholdersEquity' THEN 'stockholders_equity'
        WHEN 'AssetsCurrent' THEN 'current_assets'
        WHEN 'LiabilitiesCurrent' THEN 'current_liabilities'
        WHEN 'CashAndCashEquivalentsAtCarryingValue' THEN 'cash_and_cash_equivalents'
        WHEN 'LongTermDebt' THEN 'long_term_debt'
    END
END
"""
_ORIGIN = """
FROM canonical_observations o
JOIN canonical_revisions r USING (revision_id)
JOIN canonical_assessments a USING (observation_id)
WHERE r.record_type = ? AND r.schema_version = 1
"""
_LINK = """
(SELECT min(s.observation_id) FROM sec_filings s
 WHERE s.issuer_cik = f.issuer_cik AND s.accession_number = f.accession_number
 AND s.form_type = f.form_type AND s.filing_date = f.filing_date
 HAVING count(*) = 1)
"""


def initialize_canonical_schema(
    connection: sqlite3.Connection, schema: str
) -> None:
    """Replace legacy views and populate projections in the caller transaction."""
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    kinds = _object_kinds(connection)
    if version == _SCHEMA_VERSION and kinds == {"table": 2}:
        stock = connection.execute(
            "SELECT type FROM sqlite_master WHERE name = 'stock_prices'"
        ).fetchone()
        if stock != ("table",):
            raise sqlite3.IntegrityError("stock_prices table missing")
        return
    if version == 3 and kinds == {"table": 2}:
        _check_integrity(connection)
        initialize_stock_prices(connection)
        _check_integrity(connection)
        connection.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
        return
    if version in (0, 1):
        _migrate_sec_schema(connection, schema, version, kinds)
    elif version != 2 or kinds != {"table": 2}:
        raise sqlite3.IntegrityError("unsupported canonical SQLite schema")
    _check_integrity(connection)
    initialize_stock_prices(connection)
    _check_integrity(connection)
    connection.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")


def _migrate_sec_schema(
    connection: sqlite3.Connection,
    schema: str,
    version: int,
    kinds: dict[str, int],
) -> None:
    if version == 0 and kinds in ({}, {"view": 2}):
        _initialize_base(connection, schema, bool(kinds))
    elif version != 1 or kinds != {"table": 2}:
        raise sqlite3.IntegrityError("unsupported SEC relational schema")
    _check_integrity(connection)
    _verify_canonical_rows(connection)
    _extend_projections(connection)
    backfill_sec_projections(connection)


def _initialize_base(
    connection: sqlite3.Connection,
    schema: str,
    has_views: bool,
) -> None:
    legacy = {}
    if has_views:
        _check_integrity(connection)
        legacy = {table: _legacy_rows(connection, table) for table in _TABLES}
        for table in _TABLES:
            connection.execute(f"DROP VIEW {table}")
    for statement in _statements(schema):
        connection.execute(statement)
    _backfill_base(connection)
    _verify_legacy_parity(connection, legacy)


def _extend_projections(connection: sqlite3.Connection) -> None:
    for table in _TABLES:
        for definition in _IDENTITY_COLUMNS:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")
    for definition in _FISCAL_COLUMNS:
        connection.execute(
            f"ALTER TABLE financial_facts ADD COLUMN {definition}"
        )
    for statement in _EXTENSION_SQL:
        connection.execute(statement)


def _refresh_fiscal(
    connection: sqlite3.Connection, issuer: str | None
) -> None:
    connection.execute(
        _FISCAL_SQL.read_text(encoding="utf-8"), {"issuer": issuer}
    )


def synchronize_sec_derivations(
    connection: sqlite3.Connection, write_id: str
) -> None:
    query = """
        SELECT DISTINCT r.record_type, coalesce(f.issuer_cik, s.issuer_cik)
        FROM canonical_assessments a JOIN canonical_observations o USING (observation_id)
        JOIN canonical_revisions r USING (revision_id)
        LEFT JOIN financial_facts f USING (observation_id)
        LEFT JOIN sec_filings s USING (observation_id)
        WHERE a.first_write_id = ?
    """
    changed = connection.execute(query, (write_id,)).fetchall()
    identity_changed = any(kind == "security_master" for kind, _ in changed)
    for issuer in sorted(
        {issuer for _, issuer in changed if issuer is not None}
    ):
        _refresh_fiscal(connection, issuer)
        if not identity_changed:
            refresh_sec_identities(connection, issuer=issuer)
    if identity_changed:
        refresh_sec_identities(connection)


def _object_kinds(connection: sqlite3.Connection) -> dict[str, int]:
    return dict(
        connection.execute(
            "SELECT type, count(*) FROM sqlite_master "
            "WHERE name IN ('sec_filings', 'financial_facts') GROUP BY type"
        )
    )


def _statements(schema: str) -> Iterator[str]:
    pending = ""
    for line in schema.splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            yield pending
            pending = ""
    if pending.strip():
        raise sqlite3.IntegrityError("unterminated canonical schema statement")


def _check_integrity(connection: sqlite3.Connection) -> None:
    if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise sqlite3.IntegrityError("canonical SQLite integrity check failed")
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise sqlite3.IntegrityError("canonical foreign key check failed")


def _verify_canonical_rows(connection: sqlite3.Connection) -> None:
    previous_factory = connection.row_factory
    connection.row_factory = sqlite3.Row
    query = (
        _ASSESSMENTS
        + " WHERE r.record_type IN ('filing_record', 'financial_fact')"
    )
    try:
        for row in connection.execute(query):
            decode_assessment_row(row)
    except (TypeError, ValueError, KeyError, IndexError) as error:
        raise sqlite3.IntegrityError(
            "invalid canonical SEC assessment"
        ) from error
    finally:
        connection.row_factory = previous_factory


def _columns(table: str) -> dict[str, str]:
    fields = f"{_COMMON_FIELDS} {_FIELDS[table]}".split()
    columns = {**_KEYS, **{name: _candidate(name) for name in fields}}
    if table == "financial_facts":
        columns.update(
            unit=_candidate("original_unit"), canonical_metric=_METRIC
        )
    return columns


def _candidate(field: str) -> str:
    return f"json_extract(o.observation_json, '$.candidate.{field}')"


def _legacy_rows(
    connection: sqlite3.Connection, table: str
) -> tuple[tuple[object, ...], ...]:
    names = ", ".join(
        name for name in _columns(table) if name != "source_frame"
    )
    return tuple(
        connection.execute(
            f"SELECT {names} FROM {table} ORDER BY observation_id"
        )
    )


def _verify_legacy_parity(
    connection: sqlite3.Connection,
    legacy: dict[str, tuple[tuple[object, ...], ...]],
) -> None:
    if any(
        _legacy_rows(connection, table) != rows
        for table, rows in legacy.items()
    ):
        raise sqlite3.IntegrityError("legacy SEC projection values differ")


def backfill_sec_projections(connection: sqlite3.Connection) -> None:
    """Add missing rows and reject conflicting projections in one transaction."""
    if not connection.in_transaction:
        raise sqlite3.IntegrityError(
            "SEC backfill requires an active transaction"
        )
    _backfill_base(connection)
    _refresh_fiscal(connection, None)
    refresh_sec_identities(connection)


def _backfill_base(connection: sqlite3.Connection) -> None:
    for table in _TABLES:
        _project(connection, table)
        _verify_count(connection, table)
    _update_filing_links(connection)


def synchronize_sec_observation(
    connection: sqlite3.Connection,
    observation_id: str,
) -> None:
    (record_type,) = connection.execute(
        "SELECT record_type FROM canonical_observations "
        "JOIN canonical_revisions USING (revision_id) WHERE observation_id = ?",
        (observation_id,),
    ).fetchone()
    for table, kind in _TABLES.items():
        if kind == record_type:
            _project(connection, table, observation_id)
            issuer, accession = connection.execute(
                f"SELECT issuer_cik, accession_number FROM {table} WHERE observation_id = ?",
                (observation_id,),
            ).fetchone()
            _update_filing_links(connection, issuer, accession)
            return


def _project(
    connection: sqlite3.Connection,
    table: str,
    observation_id: str | None = None,
) -> None:
    columns = _columns(table)
    where = " AND o.observation_id = ?" if observation_id is not None else ""
    params = (_TABLES[table], observation_id) if where else (_TABLES[table],)
    expected = (
        "SELECT DISTINCT " + ", ".join(columns.values()) + _ORIGIN + where
    )
    names = ", ".join(columns)
    connection.execute(
        f"INSERT INTO {table} ({names}) {expected} ON CONFLICT(observation_id) DO NOTHING",
        params,
    )
    if connection.execute(
        f"{expected} EXCEPT SELECT {names} FROM {table}", params
    ).fetchone():
        raise sqlite3.IntegrityError(
            "stored SEC projection differs from canonical observation"
        )


def _verify_count(connection: sqlite3.Connection, table: str) -> None:
    actual = connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    expected = connection.execute(
        "SELECT count(*) FROM canonical_observations JOIN canonical_revisions "
        "USING (revision_id) WHERE record_type = ?",
        (_TABLES[table],),
    ).fetchone()[0]
    if actual != expected:
        raise sqlite3.IntegrityError(
            "SEC projection count differs from canonical observations"
        )


def _update_filing_links(
    connection: sqlite3.Connection,
    issuer: str | None = None,
    accession: str | None = None,
) -> None:
    selection = (
        " AND f.issuer_cik = ? AND f.accession_number = ?"
        if issuer is not None
        else ""
    )
    params = (issuer, accession) if selection else ()
    connection.execute(
        f"UPDATE financial_facts AS f SET filing_observation_id = {_LINK}"
        f" WHERE f.filing_observation_id IS NOT {_LINK}" + selection,
        params,
    )
