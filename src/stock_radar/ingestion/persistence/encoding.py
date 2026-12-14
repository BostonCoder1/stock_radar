"""Explicit internal v1 storage encoding for canonical decisions."""

import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from hashlib import sha256

from stock_radar.ingestion.contracts.filing_record import FilingRecord
from stock_radar.ingestion.contracts.financial_fact import FinancialFact
from stock_radar.ingestion.contracts.price_bar import PriceBar
from stock_radar.ingestion.contracts.publication_evidence import (
    PublicationClaim,
)
from stock_radar.ingestion.contracts.quality_pit import (
    QualityFinding,
    QualityPitResult,
    RecordRevisionRef,
    SecurityEvidenceRef,
    SourceLineageLocator,
)
from stock_radar.ingestion.contracts.security_master import (
    IdentityEvidence,
    SecurityMaster,
)
from stock_radar.ingestion.quality.publication import PublicationPitDecision

CANDIDATE = PriceBar | FinancialFact | FilingRecord | SecurityMaster
ENCODING_VERSION = 1


def json_text(value: object) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def storage_key(domain: str, value: object) -> str:
    payload = json_text((domain, ENCODING_VERSION, value)).encode("ascii")
    return sha256(payload).hexdigest()


def _scalar(value: object) -> str | int | bool | None:
    if value is None:
        return None
    if type(value) is int or type(value) is bool:
        return value
    if isinstance(value, Enum) and type(value.value) is str:
        return value.value
    if isinstance(value, str):
        return str.__str__(value)
    if type(value) is Decimal and value.is_finite():
        return str(value)
    if type(value) is date:
        return value.isoformat()
    if isinstance(value, datetime):
        return _utc_text(value)
    raise ValueError("unsupported canonical storage value")


def _utc_text(value: datetime) -> str:
    try:
        if datetime.utcoffset(value) == timedelta(0):
            return datetime.isoformat(value)
    except (TypeError, ValueError, RuntimeError, OverflowError):
        pass
    raise ValueError("unsupported canonical storage timestamp") from None


def _fields(value: object, names: str) -> dict[str, object]:
    return {name: _scalar(getattr(value, name)) for name in names.split()}


def revision_identity(
    revision: RecordRevisionRef,
) -> tuple[str, str, str, str, int]:
    return (
        revision.record_type.value,
        json_text(revision.source_namespace),
        revision.source_record_key,
        revision.source_revision_fingerprint,
        revision.schema_version,
    )


def _locator(locator: SourceLineageLocator) -> dict[str, object]:
    return {
        **_fields(
            locator,
            "run_id request_id raw_payload_id record_index assertion_reference sec_dataset",
        ),
        "fact_branch": locator.fact_branch,
    }


def revision_data(revision: RecordRevisionRef) -> dict[str, object]:
    return {
        **_fields(
            revision,
            "record_type source_record_key source_revision_fingerprint schema_version",
        ),
        "source_namespace": revision.source_namespace,
        "lineage": _locator(revision.lineage),
        "listing_evidence": _evidence_ref(revision.listing_evidence),
        "issuer_evidence": _evidence_ref(revision.issuer_evidence),
    }


def _evidence_ref(
    evidence: SecurityEvidenceRef | None,
) -> dict[str, object] | None:
    if evidence is None:
        return None
    if type(evidence) is not SecurityEvidenceRef:
        raise ValueError("unsupported canonical evidence reference")
    return {"qualified_id": evidence.qualified_id, "capture": evidence.capture}


def candidate_lineage(candidate: CANDIDATE) -> dict[str, object]:
    if isinstance(candidate, SecurityMaster):
        return {
            "evidence": _identity_evidence(candidate.evidence),
            "issuer_evidence": _identity_evidence(candidate.issuer_evidence),
        }
    names = {
        PriceBar: "record_index binding_evidence_reference",
        FinancialFact: "taxonomy concept original_unit record_index",
        FilingRecord: "dataset row_index",
    }[type(candidate)]
    lineage = candidate.lineage
    return {
        "lineage": _fields(
            lineage,
            "provider run_id request_id raw_payload_id ingested_at " + names,
        )
    }


def _identity_evidence(
    evidence: IdentityEvidence | None,
) -> dict[str, object] | None:
    if evidence is None:
        return None
    raw = evidence.raw_lineage
    return {
        **_fields(
            evidence,
            "authority assertion_id revision evidence_reference effective_from effective_to open_ended provider",
        ),
        "raw_lineage": (
            _fields(
                raw,
                "run_id request_id raw_payload_id ingested_at record_locator",
            )
            if raw is not None
            else None
        ),
    }


_CONTENT_FIELDS = {
    PriceBar: "security_id source_symbol trading_date source_timestamp_ms open high low close volume currency interval adjustment_policy",
    FinancialFact: "issuer_cik taxonomy concept value original_unit period_start period_end period_kind fiscal_year fiscal_period source_frame form_type filing_date accession_number security_id canonical_metric",
    FilingRecord: "issuer_cik accession_number form_type filing_date report_date accepted_at acceptance_evidence primary_document document_url",
    SecurityMaster: "security_id provider source_symbol source_identity exchange currency effective_from effective_to issuer_cik",
}


def _candidate_field(value: object, quarantine: bool) -> object:
    if quarantine and type(value) is Decimal and not value.is_finite():
        return {"nonfinite_decimal_v1": str(value)}
    return _scalar(value)


def candidate_data(
    candidate: CANDIDATE, *, quarantine: bool = False
) -> dict[str, object]:
    names = _CONTENT_FIELDS[type(candidate)] + " schema_version available_at"
    content = {
        name: _candidate_field(getattr(candidate, name), quarantine)
        for name in names.split()
    }
    return {
        **content,
        **candidate_lineage(candidate),
    }


def _finding(finding: QualityFinding) -> dict[str, object]:
    return {
        **_fields(finding, "code severity evidence_locator field"),
        "related_revision": (
            revision_data(finding.related_revision)
            if finding.related_revision is not None
            else None
        ),
    }


def _claim(claim: PublicationClaim) -> dict[str, object]:
    artifact = claim.artifact
    return {
        **_fields(claim, "semantics authority_id schema_version"),
        "target": revision_data(claim.target),
        "artifact": {
            **_fields(
                artifact,
                "source artifact_locator entry_locator content_sha256 schema_version",
            ),
            "capture": (
                _locator(artifact.capture)
                if artifact.capture is not None
                else None
            ),
        },
        "timestamp": _fields(
            claim.timestamp,
            "original precision timezone_semantics utc_timestamp",
        ),
    }


def assessment_data(decision: PublicationPitDecision) -> dict[str, object]:
    return {
        "encoding_version": ENCODING_VERSION,
        "quality": _quality_data(decision.quality),
        "publication": _publication_data(decision),
    }


def _quality_data(quality: QualityPitResult) -> dict[str, object]:
    return {
        **_fields(
            quality,
            "classification available_at policy_version schema_version provenance",
        ),
        "reasons": [reason.value for reason in quality.reasons],
        "findings": [_finding(finding) for finding in quality.findings],
        "evidence_references": quality.evidence_references,
        "corroborating_filing_revisions": [
            revision_data(revision)
            for revision in quality.corroborating_filing_revisions
        ],
    }


def _publication_data(decision: PublicationPitDecision) -> dict[str, object]:
    return {
        **_fields(
            decision,
            "classification reason available_at verified_semantics policy_version schema_version",
        ),
        "claims": [_claim(claim) for claim in decision.claims],
        "evidence_references": [
            _claim(claim) for claim in decision.evidence_references
        ],
    }
