"""Idempotent preparation of research metadata in an existing SQLite database."""

from __future__ import annotations
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from typing import Any
from stock_radar.ingestion.policy.research_eligibility import Record
from stock_radar.ingestion.policy.research_timing import (
    EASTERN,
    POLICY,
    next_session,
)
from stock_radar.ingestion.raw_capture.metadata import iter_source_objects

TARGETS = frozenset("AAPL AMZN CAT COST JPM MSFT NEE PG SPY UNH".split())

COLUMNS = (
    "research_security_id",
    "research_ticker",
    "research_issuer_cik",
    "research_exchange_mic",
    "research_identity_status",
    "research_available_at",
    "research_pit_status",
    "research_policy",
    "research_valid_from",
    "research_valid_to",
    "research_accepted_at",
    "research_source_refs",
    "research_session_at",
    "research_company_name",
    "research_instrument_type",
    "research_figi",
    "research_period_type",
)

TABLES = {
    "stock_prices": "storage_id",
    "financial_facts": "observation_id",
    "sec_filings": "observation_id",
}


def _accepted(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        if len(value) == 14 and value.isdigit():
            return (
                datetime.strptime(value, "%Y%m%d%H%M%S")
                .replace(tzinfo=EASTERN)
                .astimezone(timezone.utc)
            )
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return (
            result.astimezone(timezone.utc)
            if result.tzinfo is not None
            else None
        )
    except ValueError:
        return None


def _sources(connection: sqlite3.Connection) -> tuple[Record, Record]:
    references: dict[str, list[Any]] = defaultdict(list)
    acceptances: dict[str, list[Any]] = defaultdict(list)
    for payload, expected, body in connection.execute(
        "SELECT raw_payload_id,sha256,body FROM raw_payloads"
    ):
        if sha256(body).hexdigest() != expected:
            raise ValueError("raw checksum mismatch")
        try:
            document = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            continue
        for node in iter_source_objects(document):
            if node.get("ticker") and node.get("share_class_figi"):
                references[node["ticker"]].append((node, payload))
            accessions, timestamps = node.get("accessionNumber"), node.get(
                "acceptanceDateTime"
            )
            if isinstance(accessions, list) and isinstance(timestamps, list):
                for accession, stamp in zip(accessions, timestamps):
                    accepted = _accepted(stamp)
                    if isinstance(accession, str) and accepted:
                        acceptances[accession.replace("-", "")].append(
                            (accepted, payload)
                        )
    return references, acceptances


def _bindings(connection: sqlite3.Connection, references: Record) -> Record:
    result: Record = {}
    for ticker, first, last in connection.execute(
        "SELECT ticker,min(session_date),max(session_date) FROM stock_prices GROUP BY ticker"
    ):
        if ticker not in TARGETS:
            continue
        candidates = references.get(ticker, [])
        signatures = {
            (
                n["share_class_figi"],
                n.get("cik"),
                n.get("primary_exchange"),
                n.get("type"),
            )
            for n, _ in candidates
        }
        if len(signatures) == 1:
            figi, cik, exchange, kind = signatures.pop()
            security = (
                f"stock-radar-{'etf' if kind=='ETF' else 'equity'}-{figi}"
            )
            result[ticker] = (
                security,
                cik,
                exchange,
                first,
                last,
                sorted({p for _, p in candidates}),
                candidates[-1][0].get("name"),
                kind,
                figi,
            )
        else:
            result[ticker] = (
                None,
                None,
                None,
                first,
                last,
                [],
                None,
                None,
                None,
            )
    return result


def _ensure_columns(connection: sqlite3.Connection) -> None:
    for table in TABLES:
        existing = {
            row[1] for row in connection.execute(f"PRAGMA table_info({table})")
        }
        for name in COLUMNS:
            if name not in existing:
                connection.execute(
                    f"ALTER TABLE {table} ADD COLUMN {name} TEXT"
                )


def _write(
    connection: sqlite3.Connection, table: str, key: str, values: Record
) -> None:
    # Metadata-only conditional writes make repeated recovery a no-op.
    names = tuple(values)
    assignments = ",".join(f"{name}=?" for name in names)
    differences = " OR ".join(f"{name} IS NOT ?" for name in names)
    parameters = tuple(values.values())
    connection.execute(
        f"UPDATE {table} SET {assignments} WHERE {TABLES[table]}=? AND ({differences})",
        (*parameters, key, *parameters),
    )


def reconcile(database: Path) -> Record:
    """Commit recoverable metadata atomically without rewriting source values."""
    if not database.is_file():
        raise FileNotFoundError(
            "Existing research database required; no database is created"
        )
    with sqlite3.connect(database) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN IMMEDIATE")
        references, acceptances = _sources(connection)
        bindings = _bindings(connection, references)
        _ensure_columns(connection)
        start = connection.total_changes
        _prices(connection, bindings)
        _financials(connection, bindings, acceptances)
        if connection.execute("PRAGMA foreign_key_check").fetchall():
            raise ValueError("foreign-key violation")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS research_price_cutoff ON stock_prices(research_ticker,research_available_at)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS research_fact_cutoff ON financial_facts(issuer_cik,research_valid_from,research_valid_to)"
        )
        connection.execute(
            "CREATE VIEW IF NOT EXISTS research_security_master AS SELECT research_ticker ticker, research_security_id security_id, max(research_company_name) company_name, research_issuer_cik issuer_cik, research_exchange_mic exchange_mic, max(research_instrument_type) instrument_type, min(research_valid_from) effective_from, max(research_valid_to) effective_to_exclusive, 'IDENTITY_ASSUMED' identity_status FROM stock_prices WHERE research_policy IS NOT NULL GROUP BY research_ticker,research_security_id,research_issuer_cik,research_exchange_mic"
        )
        changed = connection.total_changes - start
        connection.commit()
    return {"policy": POLICY, "changed_rows": changed}


def _prices(connection: sqlite3.Connection, bindings: Record) -> None:
    for row in connection.execute("SELECT * FROM stock_prices").fetchall():
        if row["ticker"] not in bindings:
            continue
        security, cik, mic, first, last, refs, company, kind, figi = bindings[
            row["ticker"]
        ]
        day = date.fromisoformat(row["session_date"])
        verified = row["identity_status"] == "binding_verified"
        canonical_verified = (
            row["pit_status"] == "pit_eligible"
            and row["available_at"] is not None
        )
        available = (
            row["available_at"]
            if canonical_verified
            else next_session(day).isoformat()
        )
        values = dict(
            research_company_name=company,
            research_instrument_type=kind,
            research_figi=figi,
            research_security_id=security,
            research_ticker=row["ticker"],
            research_issuer_cik=cik,
            research_exchange_mic=mic,
            research_identity_status=(
                "IDENTITY_VERIFIED"
                if verified
                else "IDENTITY_ASSUMED" if security else "IDENTITY_UNKNOWN"
            ),
            research_available_at=available,
            research_pit_status=(
                "PIT_VERIFIED" if canonical_verified else "PIT_ASSUMED"
            ),
            research_policy=POLICY,
            research_valid_from=first,
            research_valid_to=(
                date.fromisoformat(last) + timedelta(days=1)
            ).isoformat(),
            research_source_refs=json.dumps(
                sorted(set(refs + [row["raw_payload_id"]]))
            ),
            research_session_at=datetime.combine(
                day,
                (
                    time(13)
                    if day.isoformat() in ("2025-12-24", "2026-11-27")
                    else time(16)
                ),
                EASTERN,
            )
            .astimezone(timezone.utc)
            .isoformat(),
        )
        _write(connection, "stock_prices", row["storage_id"], values)


def _financials(
    connection: sqlite3.Connection, bindings: Record, acceptances: Record
) -> None:
    issuer_map: dict[str, list[Any]] = defaultdict(list)
    for mapping_ticker, binding in bindings.items():
        if binding[1]:
            issuer_map[binding[1]].append((mapping_ticker, binding))
    partitions: dict[tuple[Any, ...], list[Any]] = defaultdict(list)
    for table in ("sec_filings", "financial_facts"):
        for row in connection.execute(f"SELECT * FROM {table}").fetchall():
            mappings = issuer_map.get(row["issuer_cik"], [])
            ticker, binding = (
                mappings[0]
                if len(mappings) == 1
                else (
                    None,
                    (None, None, None, None, None, [], None, None, None),
                )
            )
            matches = acceptances.get(
                row["accession_number"].replace("-", ""), []
            )
            accepted = max((stamp for stamp, _ in matches), default=None)
            filing = date.fromisoformat(row["filing_date"])
            known_day = (
                max(filing, accepted.astimezone(EASTERN).date())
                if accepted
                else filing
            )
            verified = (
                row["pit_status"] == "pit_eligible"
                and row["available_at"] is not None
            )
            available = (
                row["available_at"]
                if verified
                else next_session(known_day).isoformat()
            )
            values = dict(
                research_company_name=binding[6],
                research_instrument_type=binding[7],
                research_figi=binding[8],
                research_security_id=binding[0],
                research_ticker=ticker,
                research_issuer_cik=row["issuer_cik"],
                research_exchange_mic=binding[2],
                research_identity_status=(
                    "IDENTITY_ASSUMED" if ticker else "IDENTITY_UNKNOWN"
                ),
                research_available_at=available,
                research_pit_status=(
                    "PIT_VERIFIED" if verified else "PIT_ASSUMED"
                ),
                research_policy=POLICY,
                research_valid_from=available,
                research_valid_to=None,
                research_accepted_at=(
                    accepted.isoformat() if accepted else None
                ),
                research_source_refs=json.dumps(
                    sorted({row["raw_payload_id"], *(p for _, p in matches)})
                ),
            )
            if table == "financial_facts":
                values.pop("research_valid_to")
                values["research_period_type"] = period_basis(row)
            _write(connection, table, row["observation_id"], values)
            if table == "financial_facts":
                key = tuple(
                    row[name]
                    for name in (
                        "issuer_cik",
                        "taxonomy",
                        "concept",
                        "unit",
                        "period_kind",
                        "period_start",
                        "period_end",
                    )
                )
                key = (*key, values["research_period_type"])
                partitions[key].append(
                    (
                        available,
                        row["filing_date"],
                        row["accession_number"],
                        row["revision_id"],
                        row["observation_id"],
                    )
                )
    for versions in partitions.values():
        ordered = sorted(versions)
        for i, row in enumerate(ordered):
            # Same-time versions are deterministically superseded; all evidence is retained.
            until = ordered[i + 1][0] if i + 1 < len(ordered) else None
            _write(
                connection,
                "financial_facts",
                row[-1],
                {"research_valid_to": until},
            )


def period_basis(row: sqlite3.Row) -> str:
    """Economic duration basis, without inventing a fiscal-quarter label."""
    if row["period_start"] is None:
        return "instant"
    days = (
        date.fromisoformat(row["period_end"])
        - date.fromisoformat(row["period_start"])
    ).days + 1
    if 300 <= days <= 380:
        return "annual"
    if 70 <= days <= 105:
        return "quarter"
    if 150 <= days <= 200:
        return "ytd_6_months"
    if 240 <= days <= 290:
        return "ytd_9_months"
    return "duration_unresolved"
