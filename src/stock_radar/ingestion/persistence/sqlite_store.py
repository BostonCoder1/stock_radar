"""Append versioned canonical observations and their assessments atomically."""

import json
import logging
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import InvalidOperation
from pathlib import Path

from stock_radar.ingestion.contracts.filing_record import FilingRecord
from stock_radar.ingestion.contracts.financial_fact import FinancialFact
from stock_radar.ingestion.contracts.normalization_results import (
    InvalidNormalizationBatchError,
)
from stock_radar.ingestion.contracts.price_bar import PriceBar
from stock_radar.ingestion.contracts.publication_evidence import (
    _reject_credential_identifier,
)
from stock_radar.ingestion.contracts.quality_pit import (
    PriceBarProvenance,
    QualityClassification,
    QualityPitResult,
)
from stock_radar.ingestion.contracts.raw_capture import RawCaptureError
from stock_radar.ingestion.contracts.security_master import SecurityMaster
from stock_radar.ingestion.normalization.massive_price_bars import _record_key
from stock_radar.ingestion.normalization.sec.admission import (
    SecAdmittedRow,
    SecAdmissionProof,
    normalize_archived_sec_metrics,
)
from stock_radar.ingestion.raw_capture.sec_admission import (
    SecAdmissionSelection,
)
from stock_radar.ingestion.persistence.decoding import (
    StoredAssessment,
    StoredWrite,
)
from stock_radar.ingestion.persistence.readback import (
    assessment_row,
    decode_assessment_row,
    decode_write_row,
    revision_assessments,
    validate_audit,
    write_row,
)
from stock_radar.ingestion.persistence.financial_identity import (
    refresh_sec_identities,
)
from stock_radar.ingestion.persistence.price_relational import (
    recover_raw_batch,
    synchronize_stock_prices,
)
from stock_radar.ingestion.persistence.sec_relational import (
    initialize_canonical_schema,
    synchronize_sec_observation,
    synchronize_sec_derivations,
)
from stock_radar.ingestion.persistence.encoding import (
    ENCODING_VERSION,
    assessment_data,
    candidate_data,
    candidate_lineage,
    json_text,
    revision_data,
    revision_identity,
    storage_key,
)
from stock_radar.ingestion.quality.price_bars import _verified_raw_issue
from stock_radar.ingestion.quality.publication import (
    PublicationPitDecision,
    evaluate_publication_pit,
)
from stock_radar.ingestion.quality.sec_records import (
    _admitted_sec_quality,
    evaluate_archived_sec_quality,
    evaluate_verified_filing_record_quality,
    evaluate_verified_financial_fact_quality,
)
from stock_radar.ingestion.raw_capture.sqlite_store import SqliteRawStore

_SCHEMA = Path(__file__).with_name("schema.sql")
_LOGGER = logging.getLogger(__name__)


class CanonicalWriteError(RuntimeError):
    """Base error for canonical persistence."""


class InvalidCanonicalWriteError(CanonicalWriteError):
    """Input is malformed or lacks the required evidence."""


class CanonicalReplayConflictError(CanonicalWriteError):
    """A committed key was reused with different data."""


class CanonicalStorageError(CanonicalWriteError):
    """The canonical database operation failed."""


class CanonicalReadError(RuntimeError):
    """Canonical readback could not complete."""


class CanonicalRecordNotFoundError(CanonicalReadError):
    """No committed record matches the requested identifier."""


class CanonicalReadIntegrityError(CanonicalReadError):
    """Committed content does not match the supported encoding or identity."""


@dataclass(frozen=True, slots=True)
class CanonicalWriteReceipt:
    write_id: str
    committed_at: datetime
    assessment_ids: tuple[str, ...]
    quarantine_count: int


@dataclass(frozen=True, slots=True)
class _PreparedDecision:
    decision: PublicationPitDecision
    revision_json: str
    assessment_json: str
    observation_json: str | None
    quarantine_candidate_json: str | None

    def input_key(self) -> tuple[str, str, str | None, str | None]:
        return (
            self.revision_json,
            self.assessment_json,
            self.observation_json,
            self.quarantine_candidate_json,
        )


class SqliteCanonicalStore:
    """Write to the same durable file used by SqliteRawStore."""

    def __init__(self, database_path: Path) -> None:
        self._path = database_path.absolute()
        try:
            self._raw = SqliteRawStore(self._path)
            with closing(self._connect()) as connection, connection:
                schema = _SCHEMA.read_text(encoding="utf-8")
                connection.execute("BEGIN IMMEDIATE")
                initialize_canonical_schema(connection, schema)
        except (OSError, sqlite3.Error, RawCaptureError):
            raise CanonicalStorageError(
                "canonical storage initialization failed"
            ) from None

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._path, isolation_level=None)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA recursive_triggers = ON")
            connection.execute("PRAGMA synchronous = FULL")
        except sqlite3.Error:
            connection.close()
            raise
        return connection

    def store_unresolved_price_capture(
        self, run_id: str, request_id: str
    ) -> int:
        """Store a complete raw price batch before identity-based admission."""
        batch = self._raw.load_complete_batch(run_id, request_id)
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            return recover_raw_batch(connection, batch)

    def commit(
        self, write_id: str, decisions: tuple[PublicationPitDecision, ...]
    ) -> CanonicalWriteReceipt:
        """Commit an immutable decision batch or return its original receipt."""
        prepared = _prepare_batch(write_id, decisions)
        digest = storage_key("write", [item.input_key() for item in prepared])
        try:
            with closing(self._connect()) as connection, connection:
                connection.execute("BEGIN IMMEDIATE")
                for item in prepared:
                    if item.observation_json is not None:
                        _verify_raw(item.decision.quality, self._raw)
                return _commit_batch(connection, write_id, digest, prepared)
        except sqlite3.Error:
            _LOGGER.error("canonical_storage_operation_failed")
            raise CanonicalStorageError(
                "canonical storage operation failed"
            ) from None

    def commit_archived_sec(
        self,
        write_id: str,
        proof: SecAdmissionProof,
        supporting_archives: tuple[Path, ...] = (),
    ) -> CanonicalWriteReceipt:
        """Commit one reverified archived SEC row with its versioned proof."""
        archives = (self._path, *supporting_archives)
        try:
            with closing(self._connect()) as connection, connection:
                connection.execute("BEGIN IMMEDIATE")
                item = _prepare_archived_sec(write_id, proof, archives)
                digest = storage_key("write", [item.input_key()])
                return _commit_batch(connection, write_id, digest, (item,))
        except sqlite3.Error:
            raise CanonicalStorageError("archived SEC write failed") from None
        except (ValueError, RawCaptureError, OSError) as error:
            raise InvalidCanonicalWriteError(
                "archived SEC admission failed"
            ) from error

    def commit_archived_financial_metrics(
        self,
        write_id: str,
        window: SecAdmissionSelection,
        concepts: frozenset[str],
    ) -> CanonicalWriteReceipt:
        """Commit one issuer's additional metrics from a verified local snapshot."""
        try:
            with closing(self._connect()) as connection, connection:
                connection.execute("BEGIN IMMEDIATE")
                rows = normalize_archived_sec_metrics(
                    window, (self._path,), concepts
                )
                prepared = tuple(
                    _prepare_sec_metric(write_id, row) for row in rows
                )
                if not prepared:
                    raise ValueError("no eligible archived financial metrics")
                digest = storage_key(
                    "write", [item.input_key() for item in prepared]
                )
                return _commit_batch(connection, write_id, digest, prepared)
        except (sqlite3.Error, RawCaptureError, ValueError) as error:
            raise InvalidCanonicalWriteError(
                "archived metrics admission failed"
            ) from error

    def refresh_sec_identity_projection(self) -> None:
        """Reapply approved local identity evidence without changing canonical rows."""
        try:
            with closing(self._connect()) as connection, connection:
                connection.execute("BEGIN IMMEDIATE")
                refresh_sec_identities(connection)
        except sqlite3.Error:
            raise CanonicalStorageError(
                "SEC identity refresh failed"
            ) from None

    @contextmanager
    def _read_transaction(self) -> Iterator[sqlite3.Connection]:
        try:
            with closing(self._connect()) as connection, connection:
                connection.row_factory = sqlite3.Row
                connection.execute("BEGIN")
                yield connection
        except sqlite3.Error:
            raise CanonicalReadError("canonical read failed") from None
        except (
            TypeError,
            ValueError,
            KeyError,
            IndexError,
            InvalidOperation,
            OverflowError,
            RecursionError,
        ):
            raise CanonicalReadIntegrityError(
                "invalid stored canonical data"
            ) from None

    def read_assessment(self, assessment_id: str) -> StoredAssessment:
        """Return one recorded assessment with its candidate and lineage."""
        _validate_read_id(assessment_id)
        with self._read_transaction() as connection:
            row = assessment_row(connection, assessment_id)
            if row is None:
                raise CanonicalRecordNotFoundError(
                    "canonical assessment not found"
                )
            assessment = decode_assessment_row(row)
            validate_audit(connection, assessment.first_write_id)
            return assessment

    def read_revision(self, revision_id: str) -> tuple[StoredAssessment, ...]:
        """Return every observation/assessment pair for one stored revision."""
        _validate_read_id(revision_id)
        with self._read_transaction() as connection:
            results = revision_assessments(connection, revision_id)
            if not results:
                raise CanonicalRecordNotFoundError(
                    "canonical revision not found"
                )
            return results

    def read_write(self, write_id: str) -> StoredWrite:
        """Return the committed write audit and its quarantined decisions."""
        _validate_read_id(write_id)
        with self._read_transaction() as connection:
            row = write_row(connection, write_id)
            if row is None:
                raise CanonicalRecordNotFoundError("canonical write not found")
            return decode_write_row(connection, row)


def _validate_read_id(identifier: str) -> None:
    if type(identifier) is not str or not identifier or len(identifier) > 128:
        raise CanonicalReadError("invalid canonical read identifier")


def _prepare_batch(
    write_id: str, decisions: tuple[PublicationPitDecision, ...]
) -> tuple[_PreparedDecision, ...]:
    if type(write_id) is not str or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", write_id
    ):
        raise InvalidCanonicalWriteError("invalid canonical write ID")
    if type(decisions) is not tuple or not decisions:
        raise InvalidCanonicalWriteError(
            "canonical writes require a nonempty tuple"
        )
    try:
        entries = (_prepare(decision) for decision in decisions)
        indexed = {json_text(item.input_key()): item for item in entries}
        return tuple(indexed[key] for key in sorted(indexed))
    except (TypeError, ValueError, AttributeError, KeyError, OverflowError):
        raise InvalidCanonicalWriteError(
            "invalid canonical decision"
        ) from None


def _prepare_archived_sec(
    write_id: str, proof: SecAdmissionProof, archives: tuple[Path, ...]
) -> _PreparedDecision:
    quality = evaluate_archived_sec_quality(
        proof, archives, source_archive=archives[0]
    )
    return _prepare_sec_quality(write_id, proof, quality)


def _prepare_sec_metric(
    write_id: str, row: SecAdmittedRow
) -> _PreparedDecision:
    return _prepare_sec_quality(
        write_id, row.proof, _admitted_sec_quality(row)
    )


def _prepare_sec_quality(
    write_id: str, proof: SecAdmissionProof, quality: QualityPitResult
) -> _PreparedDecision:
    if (
        quality.provenance
        is not PriceBarProvenance.SEC_SOURCE_REVISION_VERIFIED
    ):
        raise ValueError("archived SEC row failed quality")
    decision = evaluate_publication_pit(quality)
    (item,) = _prepare_batch(write_id, (decision,))
    audit = assessment_data(decision)
    audit["sec_admission"] = {
        "fingerprint": proof.fingerprint,
        "evidence": proof.evidence_json,
    }
    return replace(item, assessment_json=json_text(audit))


def _validate_decision(decision: PublicationPitDecision) -> None:
    if (
        type(decision) is not PublicationPitDecision
        or not decision.is_evaluator_issued
    ):
        raise ValueError("publication evaluator issuance required")
    quality = decision.quality
    if (
        type(quality) is not QualityPitResult
        or not quality.is_evaluator_issued
    ):
        raise ValueError("quality evaluator issuance required")
    replace(quality)
    expected = replace(decision)
    if expected != decision or quality.candidate.available_at is not None:
        raise ValueError("publication decision differs")


def _prepare(decision: PublicationPitDecision) -> _PreparedDecision:
    _validate_decision(decision)
    revision = revision_data(decision.revision)
    admissible = decision.classification is QualityClassification.PIT_UNKNOWN
    candidate = candidate_data(
        decision.quality.candidate, quarantine=not admissible
    )
    observation = (
        _observation_json(revision, candidate) if admissible else None
    )
    return _PreparedDecision(
        decision,
        json_text(revision),
        json_text(assessment_data(decision)),
        observation,
        None if admissible else json_text(candidate),
    )


def _observation_json(
    revision: dict[str, object], candidate: dict[str, object]
) -> str:
    return json_text(
        {
            "encoding_version": ENCODING_VERSION,
            "revision": revision,
            "candidate": candidate,
        }
    )


def _verify_raw(quality: QualityPitResult, store: SqliteRawStore) -> None:
    candidate = quality.candidate
    if isinstance(candidate, SecurityMaster):
        return
    try:
        _reject_credential_identifier(candidate.lineage.run_id)
        _reject_credential_identifier(candidate.lineage.request_id)
        if isinstance(candidate, PriceBar):
            _verify_price(quality, candidate, store)
        else:
            _verify_sec(quality, candidate, store)
    except (RawCaptureError, InvalidNormalizationBatchError, ValueError):
        raise InvalidCanonicalWriteError(
            "verified canonical raw evidence required"
        ) from None


def _verify_price(
    quality: QualityPitResult, candidate: PriceBar, store: SqliteRawStore
) -> None:
    lineage = candidate.lineage
    batch = store.load_complete_batch(lineage.run_id, lineage.request_id)
    if (
        quality.provenance
        not in (
            PriceBarProvenance.RAW_CAPTURE_VERIFIED,
            PriceBarProvenance.RAW_VERIFIED_IDENTITY_AUTHORITY_UNVERIFIED,
        )
        or _verified_raw_issue(candidate, batch, None) is not None
        or candidate.source_record_key
        != _record_key(candidate.security_id, candidate.trading_date)
    ):
        raise ValueError("unverified price source revision")


def _verify_sec(
    quality: QualityPitResult,
    candidate: FinancialFact | FilingRecord,
    store: SqliteRawStore,
) -> None:
    checked = (
        evaluate_verified_financial_fact_quality(candidate, store)
        if isinstance(candidate, FinancialFact)
        else evaluate_verified_filing_record_quality(candidate, store)
    )
    required = PriceBarProvenance.SEC_SOURCE_REVISION_VERIFIED
    if (
        quality.provenance is not required
        or checked.provenance is not required
    ):
        raise ValueError("unverified SEC source revision")


def _commit_batch(
    connection: sqlite3.Connection,
    write_id: str,
    digest: str,
    prepared: tuple[_PreparedDecision, ...],
) -> CanonicalWriteReceipt:
    replay = _replay(connection, write_id, digest)
    if replay is not None:
        return replay
    assessment_ids: list[str] = []
    quarantine: list[dict[str, object]] = []
    for item in prepared:
        if item.observation_json is None:
            quarantine.append(_quarantine_data(item))
        else:
            assessment_ids.append(
                _insert_assessment(connection, write_id, item)
            )
    receipt = _insert_audit(
        connection, write_id, digest, tuple(assessment_ids), quarantine
    )
    synchronize_sec_derivations(connection, write_id)
    synchronize_stock_prices(connection, write_id)
    return receipt


def _quarantine_data(item: _PreparedDecision) -> dict[str, object]:
    return {
        "revision": json.loads(item.revision_json),
        "assessment": json.loads(item.assessment_json),
        "candidate": json.loads(item.quarantine_candidate_json or "null"),
    }


def _replay(
    connection: sqlite3.Connection, write_id: str, digest: str
) -> CanonicalWriteReceipt | None:
    row = connection.execute(
        "SELECT input_digest, committed_at, assessment_ids_json, quarantine_json"
        " FROM canonical_write_audit WHERE write_id = ?",
        (write_id,),
    ).fetchone()
    if row is None:
        return None
    if row[0] != digest:
        raise CanonicalReplayConflictError(
            "canonical write ID conflicts with committed input"
        )
    return CanonicalWriteReceipt(
        write_id,
        datetime.fromisoformat(row[1]),
        tuple(json.loads(row[2])),
        len(json.loads(row[3])),
    )


def _insert_audit(
    connection: sqlite3.Connection,
    write_id: str,
    digest: str,
    ids: tuple[str, ...],
    quarantine: list[dict[str, object]],
) -> CanonicalWriteReceipt:
    committed_at = datetime.now(timezone.utc)
    connection.execute(
        "INSERT INTO canonical_write_audit VALUES (?, ?, ?, ?, ?)",
        (
            write_id,
            digest,
            committed_at.isoformat(),
            json_text(ids),
            json_text(quarantine),
        ),
    )
    return CanonicalWriteReceipt(write_id, committed_at, ids, len(quarantine))


def _insert_revision(
    connection: sqlite3.Connection, item: _PreparedDecision
) -> str:
    identity = revision_identity(item.decision.revision)
    revision_id = storage_key("revision", identity)
    row = connection.execute(
        "SELECT record_type, source_namespace, source_record_key,"
        " source_revision_fingerprint, schema_version FROM canonical_revisions"
        " WHERE revision_id = ?",
        (revision_id,),
    ).fetchone()
    if row is None:
        connection.execute(
            "INSERT INTO canonical_revisions VALUES (?, ?, ?, ?, ?, ?)",
            (revision_id, *identity),
        )
    elif row != identity:
        raise CanonicalReplayConflictError(
            "canonical revision identity conflicts"
        )
    return revision_id


def _observation_id(
    item: _PreparedDecision, revision_id: str
) -> tuple[str, str]:
    lineage = candidate_lineage(item.decision.quality.candidate)
    key = storage_key("capture", (item.revision_json, lineage))
    return storage_key("observation", (revision_id, key)), key


def _insert_observation(
    connection: sqlite3.Connection, item: _PreparedDecision
) -> str:
    revision_id = _insert_revision(connection, item)
    observation_id, key = _observation_id(item, revision_id)
    raw_id = item.decision.revision.lineage.raw_payload_id
    row = connection.execute(
        "SELECT revision_id, observation_key, raw_payload_id, observation_json"
        " FROM canonical_observations WHERE observation_id = ?",
        (observation_id,),
    ).fetchone()
    values = (revision_id, key, raw_id, item.observation_json)
    if row is None:
        connection.execute(
            "INSERT INTO canonical_observations VALUES (?, ?, ?, ?, ?)",
            (observation_id, *values),
        )
    elif row != values:
        raise CanonicalReplayConflictError(
            "canonical observation identity conflicts"
        )
    return observation_id


def _insert_assessment(
    connection: sqlite3.Connection, write_id: str, item: _PreparedDecision
) -> str:
    observation_id = _insert_observation(connection, item)
    key = storage_key("assessment-content", item.assessment_json)
    assessment_id = storage_key("assessment", (observation_id, key))
    row = _existing_assessment(connection, assessment_id)
    if row is None:
        _write_assessment_row(
            connection,
            (
                assessment_id,
                observation_id,
                write_id,
                key,
                item.assessment_json,
            ),
        )
    elif row != (observation_id, key, item.assessment_json):
        raise CanonicalReplayConflictError(
            "canonical assessment identity conflicts"
        )
    return assessment_id


def _existing_assessment(
    connection: sqlite3.Connection, assessment_id: str
) -> object:
    return connection.execute(
        "SELECT observation_id, assessment_key, assessment_json FROM canonical_assessments"
        " WHERE assessment_id = ?",
        (assessment_id,),
    ).fetchone()


def _write_assessment_row(
    connection: sqlite3.Connection, values: tuple[str, str, str, str, str]
) -> None:
    connection.execute(
        "INSERT INTO canonical_assessments VALUES "
        "(?, ?, ?, ?, 'pit_unknown', 'pit_unknown', NULL, ?)",
        values,
    )
    synchronize_sec_observation(connection, values[1])
