"""Derive relational issuer identities from verified existing evidence."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
import json
from pathlib import Path
import sqlite3

from stock_radar.ingestion.contracts.security_master import (
    IdentityStatus,
    SecurityMaster,
)
from stock_radar.ingestion.normalization.security_master import (
    lookup_issuer_securities,
)
from stock_radar.ingestion.persistence.readback import (
    _ASSESSMENTS,
    decode_assessment_row,
)
from stock_radar.ingestion.sec_issuer_resolution import (
    SecMappingArchive,
    _mapping_rows,
    _normalize_name,
    _verify_archive,
    approved_sec_mapping,
)

_EVIDENCE = Path(__file__).resolve().parents[4] / ".validation-evidence"
IDENTITY_FIELDS = (
    "ticker",
    "identity_status",
    "company_name",
    "company_name_reference_date",
    "reference_ticker",
    "reference_ticker_date",
    "reference_ticker_candidates",
)
_IDENTITY_DATES = {
    "financial_facts": "period_end",
    "sec_filings": "filing_date",
}


@dataclass(frozen=True)
class _Reference:
    name: str | None
    observed: date
    symbols: tuple[str, ...]
    conflicting: bool


def _approved_references(
    archives: tuple[SecMappingArchive, ...],
    as_of: datetime | None,
) -> dict[str, _Reference]:
    try:
        verified = [_verify_archive(archive) for archive in archives]
        eligible = [
            (body, p.retrieved_at)
            for body, p in verified
            if as_of is None or p.retrieved_at <= as_of
        ]
        if not eligible:
            return {}
        latest = max(observed for _, observed in eligible)
        bodies = {body for body, observed in eligible if observed == latest}
        return (
            _issuer_references(bodies.pop(), latest.date())
            if len(bodies) == 1
            else {}
        )
    except (OSError, ValueError, TypeError, OverflowError):
        return {}


def _issuer_references(body: bytes, observed: date) -> dict[str, _Reference]:
    names: dict[str, set[str]] = defaultdict(set)
    securities: dict[str, set[str]] = defaultdict(set)
    issuers: dict[str, set[str]] = defaultdict(set)
    for ticker, issuer in _mapping_rows(body):
        names[issuer.cik].add(issuer.name)
        securities[issuer.cik].add(ticker)
        issuers[ticker].add(issuer.cik)
    return {
        cik: _Reference(
            _unique_name(labels),
            observed,
            tuple(sorted(securities[cik])),
            any(len(issuers[ticker]) > 1 for ticker in securities[cik]),
        )
        for cik, labels in names.items()
    }


def _unique_name(names: set[str]) -> str | None:
    return (
        min(names)
        if len({_normalize_name(name) for name in names}) == 1
        else None
    )


def _stored_assertions(
    connection: sqlite3.Connection,
) -> tuple[SecurityMaster, ...]:
    previous = connection.row_factory
    connection.row_factory = sqlite3.Row
    try:
        query = _ASSESSMENTS + " WHERE r.record_type = 'security_master'"
        assignments = (
            decode_assessment_row(row).candidate
            for row in connection.execute(query)
        )
        return tuple(
            item for item in assignments if isinstance(item, SecurityMaster)
        )
    finally:
        connection.row_factory = previous


def _ticker(
    records: tuple[SecurityMaster, ...],
    cik: str,
    day: date,
    reference: _Reference | None,
) -> tuple[str | None, str]:
    ticker, status = _historical_ticker(records, cik, day)
    if reference is None or status == "conflicting_issuer_security_evidence":
        return ticker, status
    if reference.conflicting:
        return None, "conflicting_issuer_security_evidence"
    if len(reference.symbols) > 1:
        return None, "multiple_candidate_securities"
    if status == "no_verified_mapping":
        return None, "historical_effective_interval_unknown"
    return ticker, status


def _historical_ticker(
    records: tuple[SecurityMaster, ...],
    cik: str,
    day: date,
) -> tuple[str | None, str]:
    resolved = lookup_issuer_securities(records, cik, day)
    if resolved.status in (
        IdentityStatus.CONFLICTING_EVIDENCE,
        IdentityStatus.INVALID_IDENTITY_EVIDENCE,
    ):
        return None, "conflicting_issuer_security_evidence"
    if len(resolved.security_ids) > 1:
        return None, "multiple_candidate_securities"
    if resolved.status is IdentityStatus.RESOLVED:
        symbols = _historical_symbols(records, cik, day)
        if len(symbols) == 1:
            return next(iter(symbols)), "historical_verified"
        if symbols:
            return None, "multiple_candidate_securities"
    if any(item.issuer_cik == cik for item in records):
        return None, "historical_effective_interval_unknown"
    return None, "no_verified_mapping"


def _historical_symbols(
    records: tuple[SecurityMaster, ...], cik: str, day: date
) -> set[str]:
    return {
        item.source_symbol
        for item in records
        if item.issuer_cik == cik
        and item.effective_from is not None
        and item.effective_from <= day
        and (item.effective_to is None or day <= item.effective_to)
    }


def _reference_fields(reference: _Reference | None) -> tuple[str | None, ...]:
    if reference is None:
        return None, None, None, None, "[]"
    symbols = () if reference.conflicting else reference.symbols
    ticker = symbols[0] if len(symbols) == 1 else None
    observed = reference.observed.isoformat()
    return (
        reference.name,
        observed if reference.name else None,
        ticker,
        observed if symbols else None,
        json.dumps(symbols),
    )


def refresh_sec_identities(
    connection: sqlite3.Connection,
    *,
    issuer: str | None = None,
    archives: tuple[SecMappingArchive, ...] | None = None,
) -> None:
    """Refresh only derived identity fields within the caller transaction."""
    if not connection.in_transaction:
        raise sqlite3.IntegrityError(
            "identity refresh requires an active transaction"
        )
    if not connection.execute(
        "SELECT 1 FROM financial_facts UNION ALL SELECT 1 FROM sec_filings LIMIT 1"
    ).fetchone():
        return
    approved = (
        (approved_sec_mapping(_EVIDENCE),) if archives is None else archives
    )
    references = _approved_references(approved, None)
    assignments = _stored_assertions(connection)
    for table in _IDENTITY_DATES:
        _refresh_table(connection, table, issuer, references, assignments)


def _refresh_table(
    connection: sqlite3.Connection,
    table: str,
    issuer: str | None,
    references: dict[str, _Reference],
    assignments: tuple[SecurityMaster, ...],
) -> None:
    date_column = _IDENTITY_DATES[table]
    query = f"SELECT DISTINCT issuer_cik, {date_column} FROM {table}"
    dates = (
        connection.execute(query)
        if issuer is None
        else connection.execute(query + " WHERE issuer_cik = ?", (issuer,))
    )
    for cik, day in dates.fetchall():
        reference = references.get(cik)
        ticker, status = _ticker(
            assignments, cik, date.fromisoformat(day), reference
        )
        values = (ticker, status, *_reference_fields(reference))
        _update_identity(connection, table, date_column, (cik, day), values)


def _update_identity(
    connection: sqlite3.Connection,
    table: str,
    date_column: str,
    key: tuple[str, str],
    values: tuple[str | None, ...],
) -> None:
    columns = ", ".join(IDENTITY_FIELDS)
    placeholders = ", ".join("?" for _ in values)
    connection.execute(
        f"UPDATE {table} SET ({columns}) = ({placeholders}) "
        f"WHERE issuer_cik = ? AND {date_column} = ? "
        f"AND ({columns}) IS NOT ({placeholders})",
        (*values, *key, *values),
    )
