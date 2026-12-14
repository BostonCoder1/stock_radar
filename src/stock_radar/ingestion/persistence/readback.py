"""Read and check committed canonical SQLite rows without reissuing decisions."""

import json
import sqlite3

from stock_radar.ingestion.contracts.filing_record import FilingRecord
from stock_radar.ingestion.contracts.financial_fact import FinancialFact
from stock_radar.ingestion.normalization.sec.admission import (
    SecAdmissionProof,
    decode_sec_admission,
)

from stock_radar.ingestion.contracts.quality_pit import (
    QualityClassification,
    RecordRevisionRef,
)
from stock_radar.ingestion.persistence.decoding import (
    StoredAssessment,
    StoredWrite,
    decode_audit_lists,
    decode_disposition,
    decode_observation,
    utc_time,
)
from stock_radar.ingestion.persistence.encoding import (
    CANDIDATE,
    candidate_lineage,
    json_text,
    revision_data,
    revision_identity,
    storage_key,
)

_ASSESSMENTS = """
SELECT a.*, o.revision_id, o.observation_key, o.observation_json,
       o.raw_payload_id, r.record_type, r.source_namespace,
       r.source_record_key, r.source_revision_fingerprint, r.schema_version,
       p.run_id AS raw_run_id, p.request_id AS raw_request_id,
       w.assessment_ids_json AS first_assessment_ids
FROM canonical_assessments AS a
JOIN canonical_observations AS o USING (observation_id)
JOIN canonical_revisions AS r USING (revision_id)
LEFT JOIN raw_payloads AS p ON p.raw_payload_id = o.raw_payload_id
LEFT JOIN canonical_write_audit AS w ON w.write_id = a.first_write_id
"""


def assessment_row(
    connection: sqlite3.Connection, assessment_id: str
) -> sqlite3.Row | None:
    row: sqlite3.Row | None = connection.execute(
        _ASSESSMENTS + " WHERE a.assessment_id = ?", (assessment_id,)
    ).fetchone()
    return row


def revision_assessments(
    connection: sqlite3.Connection, revision_id: str
) -> tuple[StoredAssessment, ...]:
    rows = connection.execute(
        _ASSESSMENTS
        + " WHERE o.revision_id = ? ORDER BY o.observation_id, a.assessment_id",
        (revision_id,),
    )
    results = tuple(map(decode_assessment_row, rows))
    for write_id in sorted({result.first_write_id for result in results}):
        validate_audit(connection, write_id)
    return results


def decode_assessment_row(row: sqlite3.Row) -> StoredAssessment:
    candidate, revision = decode_observation(row["observation_json"])
    _validate_observation(row, candidate, revision)
    assessment, proof = _decode_admission(row["assessment_json"], candidate)
    disposition = decode_disposition(assessment, revision, candidate)
    if disposition.classification is not QualityClassification.PIT_UNKNOWN:
        raise ValueError("invalid admitted disposition")
    return StoredAssessment(
        *_stored_ids(row), candidate, revision, disposition, proof
    )


def _decode_admission(
    encoded: str, candidate: CANDIDATE
) -> tuple[str, SecAdmissionProof | None]:
    fields = json.loads(encoded)
    if not isinstance(fields, dict) or "sec_admission" not in fields:
        return encoded, None
    if json_text(fields) != encoded or not isinstance(
        candidate, (FilingRecord, FinancialFact)
    ):
        raise ValueError("invalid SEC admission assessment")
    payload = fields.pop("sec_admission")
    if not isinstance(payload, dict) or set(payload) != {
        "fingerprint",
        "evidence",
    }:
        raise ValueError("invalid stored SEC admission fields")
    if not all(type(value) is str for value in payload.values()):
        raise ValueError("invalid stored SEC admission value")
    proof = decode_sec_admission(
        payload["fingerprint"], payload["evidence"], candidate
    )
    return json_text(fields), proof


def _stored_ids(row: sqlite3.Row) -> tuple[str, str, str, str]:
    return (
        row["revision_id"],
        row["observation_id"],
        row["assessment_id"],
        row["first_write_id"],
    )


def _validate_observation(
    row: sqlite3.Row, candidate: CANDIDATE, revision: RecordRevisionRef
) -> None:
    _validate_revision_columns(row, revision_identity(revision))
    _validate_capture_link(row, revision)
    key = storage_key(
        "capture",
        (json_text(revision_data(revision)), candidate_lineage(candidate)),
    )
    _validate_assessment_keys(row, key)


def _validate_capture_link(
    row: sqlite3.Row, revision: RecordRevisionRef
) -> None:
    locator = revision.lineage
    if (row["raw_payload_id"], row["raw_run_id"], row["raw_request_id"]) != (
        locator.raw_payload_id,
        locator.run_id,
        locator.request_id,
    ):
        raise ValueError("stored capture linkage differs")


def _validate_revision_columns(
    row: sqlite3.Row, identity: tuple[str, str, str, str, int]
) -> None:
    actual = (
        row["record_type"],
        row["source_namespace"],
        row["source_record_key"],
        row["source_revision_fingerprint"],
        row["schema_version"],
    )
    if actual != identity or row["revision_id"] != storage_key(
        "revision", identity
    ):
        raise ValueError("stored revision key differs")


def _validate_assessment_keys(row: sqlite3.Row, observation_key: str) -> None:
    observation_id = storage_key(
        "observation", (row["revision_id"], observation_key)
    )
    assessment_key = storage_key("assessment-content", row["assessment_json"])
    assessment_id = storage_key("assessment", (observation_id, assessment_key))
    if (observation_key, observation_id, assessment_key, assessment_id) != (
        row["observation_key"],
        row["observation_id"],
        row["assessment_key"],
        row["assessment_id"],
    ):
        raise ValueError("stored assessment key differs")
    _validate_assessment_columns(row)


def _validate_assessment_columns(row: sqlite3.Row) -> None:
    if (
        row["quality_classification"],
        row["pit_classification"],
        row["available_at"],
    ) != ("pit_unknown", "pit_unknown", None):
        raise ValueError("stored classification differs")
    first = json.loads(row["first_assessment_ids"])
    if type(first) is not list or row["assessment_id"] not in first:
        raise ValueError("stored first write linkage differs")


def write_row(
    connection: sqlite3.Connection, write_id: str
) -> sqlite3.Row | None:
    row: sqlite3.Row | None = connection.execute(
        "SELECT * FROM canonical_write_audit WHERE write_id = ?", (write_id,)
    ).fetchone()
    return row


def validate_audit(connection: sqlite3.Connection, write_id: str) -> None:
    row = write_row(connection, write_id)
    if row is None:
        raise ValueError("stored first write missing")
    decode_write_row(connection, row)


def decode_write_row(
    connection: sqlite3.Connection, row: sqlite3.Row
) -> StoredWrite:
    ids, quarantine = decode_audit_lists(
        row["assessment_ids_json"], row["quarantine_json"]
    )
    keys = [_audit_assessment_key(connection, key) for key in ids]
    keys.extend(_quarantine_keys(row["quarantine_json"]))
    if not _matches_audit_digest(keys, row["input_digest"], not quarantine):
        raise ValueError("stored write digest differs")
    return StoredWrite(
        row["write_id"],
        utc_time(row["committed_at"]),
        row["input_digest"],
        ids,
        quarantine,
    )


def _matches_audit_digest(
    keys: list[tuple[str, str, str | None, str | None]],
    digest: str,
    no_quarantine: bool,
) -> bool:
    if not keys:
        return False
    if storage_key("write", sorted(keys, key=json_text)) == digest:
        return True
    # Archived SEC metric batches commit in immutable source-row order.
    return (
        no_quarantine
        and all("sec_admission" in json.loads(key[1]) for key in keys)
        and storage_key("write", keys) == digest
    )


def _audit_assessment_key(
    connection: sqlite3.Connection, key: str
) -> tuple[str, str, str | None, str | None]:
    row = assessment_row(connection, key)
    if row is None:
        raise ValueError("stored audit assessment missing")
    assessment = decode_assessment_row(row)
    return (
        json_text(revision_data(assessment.revision)),
        row["assessment_json"],
        row["observation_json"],
        None,
    )


def _quarantine_keys(
    encoded: str,
) -> list[tuple[str, str, str | None, str | None]]:
    # The quarantine shape was checked by decode_audit_lists.
    return [
        (
            json_text(item["revision"]),
            json_text(item["assessment"]),
            None,
            json_text(item["candidate"]),
        )
        for item in json.loads(encoded)
    ]
