"""Read-only checks over existing SecurityMaster and canonical provenance."""

from contextlib import closing, contextmanager
from datetime import date
import json
from pathlib import Path
import sqlite3
from typing import Iterator

from stock_radar.agents.harness.evidence import TargetVerification
from stock_radar.ingestion.contracts.filing_record import FilingRecord
from stock_radar.ingestion.contracts.financial_fact import FinancialFact
from stock_radar.ingestion.contracts.provider_types import Provider
from stock_radar.ingestion.contracts.security_master import (
    IdentityStatus,
    SecurityMaster,
)
from stock_radar.ingestion.daily_ingestion import EVIDENCE, _assertions
from stock_radar.ingestion.normalization.sec.admission import _evidence_data
from stock_radar.ingestion.normalization.security_master import (
    project_security_binding,
    resolve_provider_symbol,
)
from stock_radar.ingestion.persistence.decoding import StoredAssessment
from stock_radar.ingestion.persistence.readback import (
    assessment_row,
    decode_assessment_row,
    validate_audit,
)
from stock_radar.ingestion.persistence.sec_relational import _ORIGIN, _columns
from stock_radar.ingestion.raw_capture.sec_admission import ArchivedSecSource
from stock_radar.ingestion.raw_capture.sqlite_store import (
    ArchivedRawRun,
    _read_archive_run,
    _read_run,
    _sec_inventory_run,
    read_raw_archive,
)
from stock_radar.ingestion.persistence.financial_readback import (
    FilingRow,
    FinancialPeriodRow,
)

from stock_radar.ingestion.ticker_selection import _captured_reference

from .contracts import ErrorCode, Provenance, ReadTarget, RejectedRead


@contextmanager
def readonly(database: Path) -> Iterator[sqlite3.Connection]:
    with closing(
        sqlite3.connect(
            database.resolve().as_uri() + "?mode=ro", uri=True, timeout=0
        )
    ) as db:
        db.execute("PRAGMA query_only = ON")
        db.execute("BEGIN")
        yield db


def verified_target(database: Path, target: TargetVerification) -> ReadTarget:
    if target.security_id is None:
        return ReadTarget(target.issuer_cik, None)
    day = target.identity_date
    if day is None:
        raise RejectedRead(ErrorCode.IDENTITY_UNRESOLVED)
    return _resolve_security(database, target, day)


def _resolve_security(
    database: Path,
    target: TargetVerification,
    day: date,
) -> ReadTarget:
    assertions = _assertions(database)
    symbols = {
        row.source_symbol
        for row in assertions
        if row.security_id == target.security_id
        and row.provider is Provider.MASSIVE
    }
    candidates = _security_candidates(
        assertions, target.security_id, symbols, day
    )
    if len(candidates) != 1:
        raise RejectedRead(
            ErrorCode.IDENTITY_CONFLICT
            if candidates
            else ErrorCode.IDENTITY_UNRESOLVED
        )
    return _resolve_assignment(assertions, candidates[0], target, day)


def _resolve_assignment(
    assertions: tuple[SecurityMaster, ...],
    assignment: SecurityMaster,
    target: TargetVerification,
    day: date,
) -> ReadTarget:
    symbol = assignment.source_symbol
    cik = assignment.issuer_cik or _dated_issuer(assignment, day)
    if target.issuer_cik is not None and cik is None:
        raise RejectedRead(ErrorCode.IDENTITY_UNRESOLVED)
    if target.issuer_cik is not None and cik != target.issuer_cik:
        raise RejectedRead(ErrorCode.TARGET_MISMATCH)
    return _binding_result(assertions, symbol, day, cik)


def _security_candidates(
    assertions: tuple[SecurityMaster, ...],
    security_id: str | None,
    symbols: set[str],
    day: date,
) -> list[SecurityMaster]:
    candidates = []
    for symbol in sorted(symbols):
        resolved = resolve_provider_symbol(
            assertions, Provider.MASSIVE, symbol, day
        )
        if resolved.status in (
            IdentityStatus.AMBIGUOUS_BINDING,
            IdentityStatus.CONFLICTING_EVIDENCE,
            IdentityStatus.INVALID_IDENTITY_EVIDENCE,
        ):
            raise RejectedRead(ErrorCode.IDENTITY_CONFLICT)
        if (
            resolved.assignment
            and resolved.assignment.security_id == security_id
        ):
            candidates.append(resolved.assignment)
    return candidates


def _dated_issuer(assignment: SecurityMaster, day: date) -> str | None:
    lineage = assignment.evidence.raw_lineage
    archive = EVIDENCE / "massive-historical-reference-cohort.sqlite"
    if lineage is None or not archive.is_file():
        return None
    for run in read_raw_archive(archive):
        request = run.request.ticker_reference
        if (
            request is None
            or request.requested_date != day
            or run.batch is None
        ):
            continue
        if (run.receipt.run_id, run.receipt.request_id) == (
            lineage.run_id,
            lineage.request_id,
        ):
            return _issuer_from_reference(assignment, run)
    return None


def _issuer_from_reference(
    assignment: SecurityMaster, run: ArchivedRawRun
) -> str | None:
    assert (
        assignment.evidence.raw_lineage is not None and run.batch is not None
    )
    (payload,) = run.batch.payloads
    ref = payload.reference
    expected = assignment.evidence.raw_lineage
    if (
        ref.raw_payload_id != expected.raw_payload_id
        or ref.retrieved_at != expected.ingested_at
        or "sha256-" + ref.sha256 != assignment.evidence.evidence_reference
    ):
        raise RejectedRead(ErrorCode.CORRUPT_PROVENANCE)
    identity = _captured_reference(run, assignment.source_symbol)
    if identity is None or (identity.mic, identity.currency) != (
        assignment.exchange,
        assignment.currency,
    ):
        raise RejectedRead(ErrorCode.IDENTITY_CONFLICT)
    return identity.cik


def _binding_result(
    assertions: tuple[SecurityMaster, ...],
    symbol: str,
    day: date,
    cik: str | None,
) -> ReadTarget:
    projected = project_security_binding(assertions, symbol, day).binding
    if projected is None:
        raise RejectedRead(ErrorCode.IDENTITY_UNRESOLVED)
    return ReadTarget(
        cik,
        projected.security_id,
        symbol,
        projected.exchange,
        day,
        projected.evidence_reference,
    )


def verify_sec_rows(
    database: Path,
    rows: tuple[FinancialPeriodRow | FilingRow, ...],
) -> tuple[Provenance, ...]:
    with readonly(database) as db:
        sources: dict[str, ArchivedSecSource] = {}
        return tuple(_verify_row(db, database, row, sources) for row in rows)


def _assessment(
    db: sqlite3.Connection, observation_id: str
) -> StoredAssessment:
    ids = db.execute(
        "SELECT assessment_id FROM canonical_assessments WHERE observation_id = ?",
        (observation_id,),
    ).fetchmany(2)
    if len(ids) != 1:
        raise RejectedRead(ErrorCode.CORRUPT_PROVENANCE)
    db.row_factory = sqlite3.Row
    evidence = assessment_row(db, ids[0][0])
    if evidence is None:
        raise RejectedRead(ErrorCode.CORRUPT_PROVENANCE)
    stored = decode_assessment_row(evidence)
    validate_audit(db, stored.first_write_id)
    return stored


def _verify_row(
    db: sqlite3.Connection,
    database: Path,
    row: FinancialPeriodRow | FilingRow,
    sources: dict[str, ArchivedSecSource],
) -> Provenance:
    stored = _assessment(db, row.observation_id)
    _projection(db, row)
    _check_candidate(row, stored)
    lineage = stored.revision.lineage
    if lineage.raw_payload_id is None or lineage.record_index is None:
        raise RejectedRead(ErrorCode.CORRUPT_PROVENANCE)
    source = _source(db, database, lineage.raw_payload_id, sources)
    _check_sec_source(source, row, stored)
    for proof_source in _proof_sources(stored, source):
        actual = _source(db, database, proof_source["payload_id"], sources)
        if _evidence_data(actual) != proof_source:
            raise RejectedRead(ErrorCode.CORRUPT_PROVENANCE)
    return _sec_provenance(
        row, source, lineage.record_index, lineage.fact_branch
    )


def _sec_provenance(
    row: FinancialPeriodRow | FilingRow,
    source: ArchivedSecSource,
    record_index: int,
    fact_branch: tuple[str, str, str] | None,
) -> Provenance:
    ref = source.payload.reference
    return Provenance(
        ref.source.value,
        row.observation_id,
        row.revision_id,
        ref.raw_payload_id,
        ref.sha256,
        ref.run_id,
        ref.request_id,
        ref.attempt_ordinal,
        str(record_index),
        row.source_record_key,
        row.source_revision_fingerprint,
        row.pit_status,
        row.available_at,
        fact_branch=fact_branch,
    )


_SHARED_FIELDS = ("issuer_cik", "accession_number", "form_type", "filing_date")
_FACT_FIELDS = (
    "security_id",
    "taxonomy",
    "concept",
    "value",
    "period_start",
    "period_end",
    "fiscal_year",
    "fiscal_period",
    "source_frame",
)
_FILING_FIELDS = ("report_date", "primary_document", "document_url")


def _check_candidate(
    row: FinancialPeriodRow | FilingRow, stored: StoredAssessment
) -> None:
    candidate = stored.candidate
    fields: tuple[str, ...]
    if isinstance(row, FinancialPeriodRow) and isinstance(
        candidate, FinancialFact
    ):
        if (
            row.unit != candidate.original_unit
            or row.period_kind != candidate.period_kind.value
        ):
            raise RejectedRead(ErrorCode.CORRUPT_PROVENANCE)
        fields = _FACT_FIELDS
    elif isinstance(row, FilingRow) and isinstance(candidate, FilingRecord):
        fields = _FILING_FIELDS
    else:
        raise RejectedRead(ErrorCode.CORRUPT_PROVENANCE)
    if any(
        getattr(row, name) != getattr(candidate, name)
        for name in (*_SHARED_FIELDS, *fields)
    ):
        raise RejectedRead(ErrorCode.CORRUPT_PROVENANCE)


def _projection(
    db: sqlite3.Connection, row: FinancialPeriodRow | FilingRow
) -> None:
    table, kind = (
        ("sec_filings", "filing_record")
        if isinstance(row, FilingRow)
        else ("financial_facts", "financial_fact")
    )
    columns = _columns(table)
    expected = "SELECT DISTINCT " + ", ".join(columns.values()) + _ORIGIN
    result = db.execute(
        f"{expected} AND o.observation_id = ? EXCEPT "
        f"SELECT {', '.join(columns)} FROM {table} WHERE observation_id = ?",
        (kind, row.observation_id, row.observation_id),
    ).fetchone()
    if result is not None:
        raise RejectedRead(ErrorCode.CORRUPT_PROVENANCE)


def _source(
    db: sqlite3.Connection,
    database: Path,
    payload_id: str,
    sources: dict[str, ArchivedSecSource],
) -> ArchivedSecSource:
    if payload_id not in sources:
        owner = db.execute(
            "SELECT run_id, request_id FROM raw_payloads WHERE raw_payload_id = ?",
            (payload_id,),
        ).fetchone()
        run = _read_run(db, (owner[0], owner[1])) if owner else None
        if run is None:
            raise RejectedRead(ErrorCode.CORRUPT_PROVENANCE)
        archived = _read_archive_run(db, *run)
        inventory = _sec_inventory_run(db, archived)
        for payload in inventory.inspected_pages:
            sources[payload.reference.raw_payload_id] = ArchivedSecSource(
                database, payload, archived.receipt
            )
    if payload_id not in sources:
        raise RejectedRead(ErrorCode.CORRUPT_PROVENANCE)
    return sources[payload_id]


def _check_sec_source(
    source: ArchivedSecSource,
    row: FinancialPeriodRow | FilingRow,
    stored: StoredAssessment,
) -> None:
    ref = source.payload.reference
    lineage = stored.revision.lineage
    if (
        ref.source is not Provider.SEC_EDGAR
        or ref.page.identifier != row.issuer_cik
        or (ref.run_id, ref.request_id, ref.raw_payload_id)
        != (lineage.run_id, lineage.request_id, row.raw_payload_id)
        or stored.revision_id != row.revision_id
        or stored.revision.source_record_key != row.source_record_key
        or stored.revision.source_revision_fingerprint
        != row.source_revision_fingerprint
        or stored.disposition.classification.value != row.pit_status
        or stored.disposition.available_at != row.available_at
    ):
        raise RejectedRead(ErrorCode.CORRUPT_PROVENANCE)


def _proof_sources(
    stored: StoredAssessment,
    source: ArchivedSecSource,
) -> tuple[dict[str, str], ...]:
    proof = stored.sec_admission
    if proof is None:
        if source.receipt.status.value != "complete":
            raise RejectedRead(ErrorCode.CORRUPT_PROVENANCE)
        return ()
    trace = json.loads(proof.evidence_json)
    if trace["source"] != _evidence_data(source):
        raise RejectedRead(ErrorCode.CORRUPT_PROVENANCE)
    inventory: tuple[dict[str, str], ...] = tuple(trace["filing_inventory"])
    return inventory


def price_source_identity(
    db: sqlite3.Connection,
    ref: Provenance,
) -> tuple[str, str, str]:
    row = db.execute(
        "SELECT source_record_key, source_revision_fingerprint, binding_evidence_reference "
        "FROM stock_prices WHERE observation_id = ? AND revision_id = ? AND raw_payload_id = ?",
        (ref.observation_id, ref.revision_id, ref.raw_payload_id),
    ).fetchone()
    if row is None:
        raise RejectedRead(ErrorCode.CORRUPT_PROVENANCE)
    key, revision, binding = row
    if not all(
        isinstance(value, str) and value for value in (key, revision, binding)
    ):
        raise RejectedRead(ErrorCode.CORRUPT_PROVENANCE)
    return str(key), str(revision), str(binding)
