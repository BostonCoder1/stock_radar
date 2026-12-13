"""Decode the explicit v1 SQLite format into unissued audit snapshots."""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import cast

from stock_radar.ingestion.normalization.sec.admission import SecAdmissionProof
from stock_radar.ingestion.contracts.filing_record import (
    FILING_RECORD_SCHEMA_VERSION,
    FilingRecord,
    FilingRecordLineage,
)
from stock_radar.ingestion.contracts.financial_fact import (
    FactPeriodKind,
    FinancialFact,
    FinancialFactLineage,
)
from stock_radar.ingestion.contracts.price_bar import PriceBar, PriceBarLineage
from stock_radar.ingestion.contracts.provider_types import Provider
from stock_radar.ingestion.contracts.publication_evidence import (
    PublicationArtifactRef,
    PublicationClaim,
    PublicationSemantics,
    PublicationTimestamp,
    TimestampPrecision,
)
from stock_radar.ingestion.contracts.quality_pit import (
    PRICE_BAR_QUALITY_POLICY,
    SEC_FACT_QUALITY_POLICY,
    SEC_FILING_QUALITY_POLICY,
    SECURITY_MASTER_QUALITY_POLICY,
    RESULT_SCHEMA_VERSION,
    unverified_disposition,
    ClassificationReason,
    FindingCode,
    FindingLocation,
    PriceBarProvenance,
    QualityClassification,
    QualityField,
    QualityFinding,
    QualityPitResult,
    QualitySeverity,
    RecordRevisionRef,
    RecordType,
    SecurityEvidenceRef,
    SourceLineageLocator,
)
from stock_radar.ingestion.contracts.security_master import (
    SCHEMA_VERSION as SECURITY_MASTER_SCHEMA_VERSION,
    IdentityEvidence,
    IdentityRawLineage,
    SecurityMaster,
)
from stock_radar.ingestion.persistence.encoding import (
    CANDIDATE,
    ENCODING_VERSION,
    _claim,
    _quality_data,
    candidate_data,
    json_text,
    revision_data,
)
from stock_radar.ingestion.quality.publication import (
    PUBLICATION_PIT_POLICY_VERSION,
    PUBLICATION_PIT_SCHEMA_VERSION,
    PublicationPitReason,
    _canonical_claims,
    _publication_reason,
)


@dataclass(frozen=True, slots=True)
class RecordedQuality:
    classification: QualityClassification
    reasons: tuple[ClassificationReason, ...]
    findings: tuple[QualityFinding, ...] = field(repr=False)
    policy_version: str
    schema_version: int
    recorded_provenance: PriceBarProvenance
    evidence_references: tuple[str, ...] = field(repr=False)
    corroborating_filing_revisions: tuple[RecordRevisionRef, ...] = field(
        repr=False
    )
    available_at: None = None


@dataclass(frozen=True, slots=True)
class RecordedDisposition:
    quality: RecordedQuality
    classification: QualityClassification
    reason: PublicationPitReason
    available_at: None
    verified_semantics: None
    policy_version: str
    schema_version: int
    claims: tuple[PublicationClaim, ...] = field(repr=False)
    evidence_references: tuple[PublicationClaim, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class StoredAssessment:
    revision_id: str
    observation_id: str
    assessment_id: str
    first_write_id: str
    candidate: CANDIDATE = field(repr=False)
    revision: RecordRevisionRef = field(repr=False)
    disposition: RecordedDisposition
    sec_admission: SecAdmissionProof | None = None


@dataclass(frozen=True, slots=True)
class QuarantinedDecision:
    revision: RecordRevisionRef = field(repr=False)
    disposition: RecordedDisposition
    candidate_snapshot_json: str | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class StoredWrite:
    write_id: str
    committed_at: datetime
    input_digest: str
    assessment_ids: tuple[str, ...]
    quarantine: tuple[QuarantinedDecision, ...] = field(repr=False)


class _Fields:
    """Read exact JSON primitive types before using domain constructors."""

    def __init__(self, value: object) -> None:
        if type(value) is not dict:
            raise ValueError("invalid stored object")
        self.values = cast(dict[str, object], value)

    def text(self, key: str) -> str:
        return _text(self.values[key])

    def optional_text(self, key: str) -> str | None:
        return None if self.values[key] is None else self.text(key)

    def integer(self, key: str) -> int:
        value = self.values[key]
        if type(value) is not int:
            raise ValueError("invalid stored integer")
        return value

    def optional_integer(self, key: str) -> int | None:
        return None if self.values[key] is None else self.integer(key)

    def boolean(self, key: str) -> bool:
        value = self.values[key]
        if type(value) is not bool:
            raise ValueError("invalid stored boolean")
        return value

    def day(self, key: str) -> date:
        return date.fromisoformat(self.text(key))

    def optional_day(self, key: str) -> date | None:
        return None if self.values[key] is None else self.day(key)

    def time(self, key: str) -> datetime:
        return utc_time(self.text(key))

    def optional_time(self, key: str) -> datetime | None:
        return None if self.values[key] is None else self.time(key)

    def decimal(self, key: str) -> Decimal:
        value = Decimal(self.text(key))
        if not value.is_finite():
            raise ValueError("invalid stored Decimal")
        return value

    def array(self, key: str) -> tuple[object, ...]:
        return _array(self.values[key])

    def texts(self, key: str) -> tuple[str, ...]:
        return tuple(map(_text, self.array(key)))


def _text(value: object) -> str:
    if type(value) is not str:
        raise ValueError("invalid stored text")
    return value


def _array(value: object) -> tuple[object, ...]:
    if type(value) is not list:
        raise ValueError("invalid stored array")
    return tuple(value)


def utc_time(value: str) -> datetime:
    instant = datetime.fromisoformat(value)
    if instant.utcoffset() != timedelta(0) or instant.isoformat() != value:
        raise ValueError("invalid stored UTC timestamp")
    return instant


def _read_json(value: str) -> object:
    decoded: object = json.loads(value)
    if json_text(decoded) != value:
        raise ValueError("invalid stored canonical JSON")
    return decoded


def _version(fields: _Fields) -> None:
    if fields.integer("encoding_version") != ENCODING_VERSION:
        raise ValueError("unsupported stored encoding")


def _source_locator(value: object) -> SourceLineageLocator:
    data = _Fields(value)
    branch = data.values["fact_branch"]
    fact_branch = None
    if branch is not None:
        taxonomy, concept, unit = data.texts("fact_branch")
        fact_branch = taxonomy, concept, unit
    return SourceLineageLocator(
        data.optional_text("run_id"),
        data.optional_text("request_id"),
        data.optional_text("raw_payload_id"),
        data.optional_integer("record_index"),
        data.optional_text("assertion_reference"),
        data.optional_text("sec_dataset"),
        fact_branch,
    )


def _evidence_ref(value: object) -> SecurityEvidenceRef | None:
    if value is None:
        return None
    data = _Fields(value)
    return SecurityEvidenceRef(
        data.text("qualified_id"), data.texts("capture")
    )


_RECORD_SCHEMAS = {
    RecordType.PRICE_BAR: 1,
    RecordType.FINANCIAL_FACT: 1,
    RecordType.FILING_RECORD: FILING_RECORD_SCHEMA_VERSION,
    RecordType.SECURITY_MASTER: SECURITY_MASTER_SCHEMA_VERSION,
}


def _revision(value: object) -> RecordRevisionRef:
    data = _Fields(value)
    result = RecordRevisionRef(
        RecordType(data.text("record_type")),
        data.texts("source_namespace"),
        data.text("source_record_key"),
        data.text("source_revision_fingerprint"),
        data.integer("schema_version"),
        _source_locator(data.values["lineage"]),
        listing_evidence=_evidence_ref(data.values["listing_evidence"]),
        issuer_evidence=_evidence_ref(data.values["issuer_evidence"]),
    )
    if result.schema_version != _RECORD_SCHEMAS[result.record_type]:
        raise ValueError("unsupported stored revision schema")
    if json_text(revision_data(result)) != json_text(value):
        raise ValueError("invalid stored revision")
    return result


def _capture_ids(data: _Fields) -> tuple[str, str, str]:
    return (
        data.text("run_id"),
        data.text("request_id"),
        data.text("raw_payload_id"),
    )


def _price_lineage(raw: _Fields) -> PriceBarLineage:
    return PriceBarLineage(
        Provider(raw.text("provider")),
        *_capture_ids(raw),
        raw.integer("record_index"),
        raw.time("ingested_at"),
        raw.text("binding_evidence_reference"),
    )


def _price(data: _Fields, revision: RecordRevisionRef) -> PriceBar:
    lineage = _price_lineage(_Fields(data.values["lineage"]))
    return PriceBar(
        data.text("security_id"),
        data.text("source_symbol"),
        data.day("trading_date"),
        data.integer("source_timestamp_ms"),
        data.decimal("open"),
        data.decimal("high"),
        data.decimal("low"),
        data.decimal("close"),
        data.decimal("volume"),
        data.text("currency"),
        revision.source_record_key,
        revision.source_revision_fingerprint,
        lineage,
    )


def _fact_lineage(raw: _Fields) -> FinancialFactLineage:
    return FinancialFactLineage(
        Provider(raw.text("provider")),
        *_capture_ids(raw),
        raw.time("ingested_at"),
        raw.text("taxonomy"),
        raw.text("concept"),
        raw.text("original_unit"),
        raw.integer("record_index"),
    )


def _fact(data: _Fields, revision: RecordRevisionRef) -> FinancialFact:
    return FinancialFact(
        data.text("issuer_cik"),
        data.text("taxonomy"),
        data.text("concept"),
        data.decimal("value"),
        data.text("original_unit"),
        data.optional_day("period_start"),
        data.day("period_end"),
        FactPeriodKind(data.text("period_kind")),
        data.optional_integer("fiscal_year"),
        data.optional_text("fiscal_period"),
        data.optional_text("source_frame"),
        data.text("form_type"),
        data.day("filing_date"),
        data.text("accession_number"),
        revision.source_record_key,
        revision.source_revision_fingerprint,
        _fact_lineage(_Fields(data.values["lineage"])),
    )


def _filing_lineage(raw: _Fields) -> FilingRecordLineage:
    return FilingRecordLineage(
        Provider(raw.text("provider")),
        *_capture_ids(raw),
        raw.time("ingested_at"),
        raw.text("dataset"),
        raw.integer("row_index"),
    )


def _filing(data: _Fields, revision: RecordRevisionRef) -> FilingRecord:
    lineage = _filing_lineage(_Fields(data.values["lineage"]))
    return FilingRecord(
        data.text("issuer_cik"),
        data.text("accession_number"),
        data.text("form_type"),
        data.day("filing_date"),
        data.optional_day("report_date"),
        data.optional_time("accepted_at"),
        data.optional_text("acceptance_evidence"),
        data.optional_text("primary_document"),
        data.optional_text("document_url"),
        revision.source_record_key,
        revision.source_revision_fingerprint,
        data.integer("schema_version"),
        lineage,
    )


def _identity_capture(value: object) -> IdentityRawLineage | None:
    if value is None:
        return None
    data = _Fields(value)
    return IdentityRawLineage(
        *_capture_ids(data),
        data.time("ingested_at"),
        data.text("record_locator"),
    )


def _identity_evidence(value: object) -> IdentityEvidence:
    data = _Fields(value)
    provider = data.optional_text("provider")
    return IdentityEvidence(
        data.text("authority"),
        data.text("assertion_id"),
        data.text("revision"),
        data.text("evidence_reference"),
        data.optional_day("effective_from"),
        data.optional_day("effective_to"),
        data.boolean("open_ended"),
        Provider(provider) if provider is not None else None,
        _identity_capture(data.values["raw_lineage"]),
    )


def _security(data: _Fields, revision: RecordRevisionRef) -> SecurityMaster:
    issuer = data.values["issuer_evidence"]
    return SecurityMaster(
        data.text("security_id"),
        Provider(data.text("provider")),
        data.text("source_symbol"),
        data.text("source_identity"),
        _identity_evidence(data.values["evidence"]),
        data.optional_text("exchange"),
        data.optional_text("currency"),
        data.optional_day("effective_from"),
        data.optional_day("effective_to"),
        data.optional_text("issuer_cik"),
        _identity_evidence(issuer) if issuer is not None else None,
        revision.schema_version,
    )


_READ_CANDIDATE: dict[
    RecordType, Callable[[_Fields, RecordRevisionRef], CANDIDATE]
] = {
    RecordType.PRICE_BAR: _price,
    RecordType.FINANCIAL_FACT: _fact,
    RecordType.FILING_RECORD: _filing,
    RecordType.SECURITY_MASTER: _security,
}


def decode_observation(encoded: str) -> tuple[CANDIDATE, RecordRevisionRef]:
    fields = _Fields(_read_json(encoded))
    _version(fields)
    revision = _revision(fields.values["revision"])
    source = fields.values["candidate"]
    candidate = _READ_CANDIDATE[revision.record_type](
        _Fields(source), revision
    )
    if json_text(candidate_data(candidate)) != json_text(source):
        raise ValueError("stored candidate differs")
    if (
        len(fields.values) != 3
        or candidate.schema_version != revision.schema_version
    ):
        raise ValueError("stored observation differs")
    return candidate, revision


def _finding(value: object) -> QualityFinding:
    data = _Fields(value)
    name = data.optional_text("field")
    related = data.values["related_revision"]
    return QualityFinding(
        FindingCode(data.text("code")),
        QualitySeverity(data.text("severity")),
        FindingLocation(data.text("evidence_locator")),
        QualityField(name) if name is not None else None,
        _revision(related) if related is not None else None,
    )


def _artifact(value: object) -> PublicationArtifactRef:
    data = _Fields(value)
    capture = data.values["capture"]
    return PublicationArtifactRef(
        data.text("source"),
        data.text("artifact_locator"),
        data.optional_text("entry_locator"),
        data.optional_text("content_sha256"),
        _source_locator(capture) if capture is not None else None,
        data.integer("schema_version"),
    )


def _publication_claim(value: object) -> PublicationClaim:
    data = _Fields(value)
    timestamp = _Fields(data.values["timestamp"])
    claim = PublicationClaim(
        _revision(data.values["target"]),
        PublicationSemantics(data.text("semantics")),
        data.text("authority_id"),
        _artifact(data.values["artifact"]),
        PublicationTimestamp(
            timestamp.text("original"),
            TimestampPrecision(timestamp.text("precision")),
        ),
        data.integer("schema_version"),
    )
    if json_text(_claim(claim)) != json_text(value):
        raise ValueError("stored claim differs")
    return claim


_QUALITY_POLICIES = {
    RecordType.PRICE_BAR: PRICE_BAR_QUALITY_POLICY,
    RecordType.FINANCIAL_FACT: SEC_FACT_QUALITY_POLICY,
    RecordType.FILING_RECORD: SEC_FILING_QUALITY_POLICY,
    RecordType.SECURITY_MASTER: SECURITY_MASTER_QUALITY_POLICY,
}


def _recorded_quality(
    data: _Fields, revision: RecordRevisionRef
) -> RecordedQuality:
    quality = RecordedQuality(
        QualityClassification(data.text("classification")),
        tuple(map(ClassificationReason, data.texts("reasons"))),
        tuple(map(_finding, data.array("findings"))),
        data.text("policy_version"),
        data.integer("schema_version"),
        PriceBarProvenance(data.text("provenance")),
        data.texts("evidence_references"),
        tuple(map(_revision, data.array("corroborating_filing_revisions"))),
    )
    _validate_quality_record(quality, revision, data)
    return quality


def _validate_quality_record(
    quality: RecordedQuality, revision: RecordRevisionRef, data: _Fields
) -> None:
    classification, reason = unverified_disposition(quality.findings)
    if (
        quality.policy_version != _QUALITY_POLICIES[revision.record_type]
        or quality.schema_version != RESULT_SCHEMA_VERSION
        or quality.classification is not classification
        or quality.reasons != (reason,)
        or data.values["available_at"] is not None
        or len(data.values) != 9
    ):
        raise ValueError("stored quality disposition differs")


def _validate_candidate_quality(
    quality: RecordedQuality,
    candidate: CANDIDATE,
    revision: RecordRevisionRef,
    data: _Fields,
) -> None:
    unissued = QualityPitResult(
        candidate,
        revision,
        quality.findings,
        quality.classification,
        None,
        quality.reasons,
        quality.evidence_references,
        quality.policy_version,
        quality.schema_version,
        corroborating_filing_revisions=quality.corroborating_filing_revisions,
    )
    expected = _quality_data(unissued)
    expected["provenance"] = quality.recorded_provenance.value
    if json_text(expected) != json_text(data.values):
        raise ValueError("stored quality evidence differs")


def _recorded_publication(
    data: _Fields, revision: RecordRevisionRef, quality: RecordedQuality
) -> RecordedDisposition:
    claims = tuple(map(_publication_claim, data.array("claims")))
    matches = tuple(map(_publication_claim, data.array("evidence_references")))
    reason = PublicationPitReason(data.text("reason"))
    _validate_publication_evidence(revision, quality, claims, matches, reason)
    _validate_publication_record(data, quality.classification)
    return RecordedDisposition(
        quality,
        quality.classification,
        reason,
        None,
        None,
        data.text("policy_version"),
        data.integer("schema_version"),
        claims,
        matches,
    )


def _validate_publication_evidence(
    revision: RecordRevisionRef,
    quality: RecordedQuality,
    claims: tuple[PublicationClaim, ...],
    matches: tuple[PublicationClaim, ...],
    reason: PublicationPitReason,
) -> None:
    if claims != _canonical_claims(claims):
        raise ValueError("stored claim order differs")
    if matches != tuple(claim for claim in claims if claim.target == revision):
        raise ValueError("stored publication evidence differs")
    if reason is not _publication_reason(
        quality.classification, claims, matches
    ):
        raise ValueError("stored publication reason differs")


def _validate_publication_record(
    data: _Fields, classification: QualityClassification
) -> None:
    if (
        QualityClassification(data.text("classification"))
        is not classification
        or data.text("policy_version") != PUBLICATION_PIT_POLICY_VERSION
        or data.integer("schema_version") != PUBLICATION_PIT_SCHEMA_VERSION
        or data.values["available_at"] is not None
        or data.values["verified_semantics"] is not None
        or len(data.values) != 8
    ):
        raise ValueError("stored publication disposition differs")


def decode_disposition(
    encoded: str,
    revision: RecordRevisionRef,
    candidate: CANDIDATE | None = None,
) -> RecordedDisposition:
    fields = _Fields(_read_json(encoded))
    _version(fields)
    if len(fields.values) != 3:
        raise ValueError("invalid stored assessment")
    data = _Fields(fields.values["quality"])
    quality = _recorded_quality(data, revision)
    if candidate is not None:
        _validate_candidate_quality(quality, candidate, revision, data)
    return _recorded_publication(
        _Fields(fields.values["publication"]), revision, quality
    )


def decode_quarantine(value: object) -> QuarantinedDecision:
    data = _Fields(value)
    revision = _revision(data.values["revision"])
    disposition = decode_disposition(
        json_text(data.values["assessment"]), revision
    )
    if (
        disposition.classification is not QualityClassification.INVALID
        or len(data.values) != 3
    ):
        raise ValueError("invalid stored quarantine disposition")
    snapshot = data.values["candidate"]
    if snapshot is not None:
        _Fields(snapshot)
    return QuarantinedDecision(
        revision,
        disposition,
        None if snapshot is None else json_text(snapshot),
    )


def decode_audit_lists(
    assessments: str, quarantine: str
) -> tuple[tuple[str, ...], tuple[QuarantinedDecision, ...]]:
    ids = tuple(map(_text, _array(_read_json(assessments))))
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate stored assessment IDs")
    return ids, tuple(map(decode_quarantine, _array(_read_json(quarantine))))
