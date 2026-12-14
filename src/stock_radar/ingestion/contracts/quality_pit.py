"""Immutable quality decisions for normalized candidates."""

import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum

from stock_radar.ingestion.contracts.errors import PolicyError
from stock_radar.ingestion.contracts.filing_record import (
    FILING_RECORD_SCHEMA_VERSION,
    SUBMISSIONS,
    SUBMISSIONS_HISTORY,
    FilingRecord,
    FilingRecordLineage,
)
from stock_radar.ingestion.contracts.financial_fact import (
    SOURCE_NAME_PATTERN,
    UNIT_PATTERN,
    FinancialFact,
    FinancialFactLineage,
    is_issuer_cik,
)
from stock_radar.ingestion.contracts.price_bar import PriceBar, PriceBarLineage
from stock_radar.ingestion.contracts.provider_types import Provider
from stock_radar.ingestion.contracts.security_master import (
    SCHEMA_VERSION as SECURITY_MASTER_SCHEMA_VERSION,
    IdentityEvidence,
    SecurityMaster,
    _RESERVED_URI_SCHEMES,
    _validate_evidence_reference,
)
from stock_radar.ingestion.policy.input_validation import (
    _validate_run_or_request_id,
)
from stock_radar.ingestion.quality.revisions import (
    _capture_key,
    _revision_key,
    _validate_observation,
)

RESULT_SCHEMA_VERSION = 1
PRICE_BAR_QUALITY_POLICY = "price-bar-quality-v1"
SEC_FACT_QUALITY_POLICY = "sec-financial-fact-quality-v1"
SEC_FILING_QUALITY_POLICY = "sec-filing-record-quality-v1"
SECURITY_MASTER_QUALITY_POLICY = "security-master-quality-v1"
_PRICE_BAR_SCHEMA_VERSION = 1
_EVALUATOR_ISSUANCE = object()
_PAYLOAD_ID = re.compile(r"[0-9a-f]{64}")
_PRICE_BAR_SOURCE_KEY = re.compile(r"v1:[0-9a-f]{64}")
_SEC_SOURCE_ID = re.compile(r"v1:[0-9a-f]{64}")
_SEC_SOURCE_NAMESPACE = (Provider.SEC_EDGAR.value,)
_EVIDENCE_ID = re.compile(r"evidence-v2\.[0-9a-f]{64}")


def is_qualified_binding_reference(value: object) -> bool:
    return type(value) is str and _EVIDENCE_ID.fullmatch(value) is not None


class QualityClassification(str, Enum):
    INVALID = "invalid"
    PIT_UNKNOWN = "pit_unknown"
    PIT_ELIGIBLE = "pit_eligible"


class PriceBarProvenance(str, Enum):
    UNVERIFIED = "unverified"
    SEC_SOURCE_REVISION_VERIFIED = "sec_source_revision_verified"
    RAW_CAPTURE_VERIFIED = "raw_capture_verified"
    RAW_CAPTURE_VERIFIED_REVISION_UNVERIFIED = (
        "raw_capture_verified_revision_unverified"
    )
    RAW_VERIFIED_IDENTITY_AUTHORITY_UNVERIFIED = (
        "raw_verified_identity_authority_unverified"
    )


class QualitySeverity(str, Enum):
    ERROR = "error"
    WARNING = "warning"


class RecordType(str, Enum):
    PRICE_BAR = "price_bar"
    FINANCIAL_FACT = "financial_fact"
    FILING_RECORD = "filing_record"
    SECURITY_MASTER = "security_master"


class FindingCode(str, Enum):
    INVALID_DECIMAL = "invalid_decimal"
    NONPOSITIVE_PRICE = "nonpositive_price"
    NEGATIVE_VOLUME = "negative_volume"
    REVERSED_RANGE = "reversed_range"
    PRICE_OUTSIDE_RANGE = "price_outside_range"
    TRADING_DATE_MISMATCH = "trading_date_mismatch"
    INVALID_PRICE_PROFILE = "invalid_price_profile"
    INVALID_LINEAGE = "invalid_lineage"
    RAW_CONTEXT_MISSING = "raw_context_missing"
    RAW_CONTEXT_UNSUPPORTED = "raw_context_unsupported"
    RAW_LINEAGE_MISMATCH = "raw_lineage_mismatch"
    RAW_RECORD_MISMATCH = "raw_record_mismatch"
    SOURCE_REVISION_MISMATCH = "source_revision_mismatch"
    BINDING_CONTEXT_MISSING = "binding_context_missing"
    BINDING_CONTEXT_UNSUPPORTED = "binding_context_unsupported"
    BINDING_MISMATCH = "binding_mismatch"
    IDENTITY_CONFLICT = "identity_conflict"
    IDENTITY_AUTHORITY_UNVERIFIED = "identity_authority_unverified"
    IDENTITY_BOUNDS_CONTRADICTION = "identity_bounds_contradiction"
    IDENTITY_BOUNDS_UNRESOLVED = "identity_bounds_unresolved"
    IDENTITY_OVERLAP_UNRESOLVED = "identity_overlap_unresolved"
    INVALID_SEC_IDENTITY = "invalid_sec_identity"
    INVALID_SEC_PERIOD = "invalid_sec_period"
    INVALID_SEC_UNIT = "invalid_sec_unit"
    INVALID_SEC_DATE = "invalid_sec_date"
    INVALID_SEC_ACCEPTANCE = "invalid_sec_acceptance"
    INVALID_SEC_DOCUMENT = "invalid_sec_document"
    SEC_SOURCE_MISMATCH = "sec_source_mismatch"
    SEC_FILING_CORROBORATION_MISSING = "sec_filing_corroboration_missing"
    SEC_FILING_CORROBORATION_UNSUPPORTED = (
        "sec_filing_corroboration_unsupported"
    )
    SEC_FILING_CORROBORATION_MISMATCH = "sec_filing_corroboration_mismatch"


class ClassificationReason(str, Enum):
    QUALITY_FAILURE = "quality_failure"
    PUBLICATION_UNVERIFIED = "publication_unverified"


class FindingLocation(str, Enum):
    CANDIDATE = "candidate"
    RAW_CAPTURE = "raw_capture"
    SECURITY_BINDING = "security_binding"
    FILING_CORROBORATION = "filing_corroboration"


class QualityField(str, Enum):
    OPEN = "open"
    HIGH = "high"
    LOW = "low"
    CLOSE = "close"
    VOLUME = "volume"
    TRADING_DATE = "trading_date"
    LINEAGE = "lineage"
    VALUE = "value"
    PERIOD = "period"
    UNIT = "unit"
    ISSUER_CIK = "issuer_cik"
    ACCESSION = "accession"
    SOURCE_BRANCH = "source_branch"
    FILING_DATE = "filing_date"
    REPORT_DATE = "report_date"
    ACCEPTANCE = "acceptance"
    DOCUMENT = "document"
    FORM = "form"
    REVISION = "revision"
    ASSIGNMENT = "assignment"
    EXCHANGE = "exchange"
    CURRENCY = "currency"
    LISTING_EVIDENCE = "listing_evidence"
    ISSUER_EVIDENCE = "issuer_evidence"


@dataclass(frozen=True, slots=True)
class QualityFinding:
    code: FindingCode
    severity: QualitySeverity
    evidence_locator: FindingLocation
    field: QualityField | None = None
    related_revision: "RecordRevisionRef | None" = None

    def __post_init__(self) -> None:
        if not (
            isinstance(self.code, FindingCode)
            and isinstance(self.severity, QualitySeverity)
            and isinstance(self.evidence_locator, FindingLocation)
            and (self.field is None or isinstance(self.field, QualityField))
        ):
            raise ValueError("invalid quality finding")
        if self.related_revision is not None and (
            type(self.related_revision) is not RecordRevisionRef
            or self.related_revision.record_type
            is not RecordType.SECURITY_MASTER
        ):
            raise ValueError("invalid related identity revision")


@dataclass(frozen=True, slots=True)
class SourceLineageLocator:
    """Raw record location, or an assertion locator for identity evidence."""

    run_id: str | None = None
    request_id: str | None = None
    raw_payload_id: str | None = None
    record_index: int | None = None
    assertion_reference: str | None = field(default=None, repr=False)
    sec_dataset: str | None = None
    fact_branch: tuple[str, str, str] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        _validate_capture_identifier(self.run_id)
        _validate_capture_identifier(self.request_id)
        if self.raw_payload_id is not None and (
            type(self.raw_payload_id) is not str
            or _PAYLOAD_ID.fullmatch(self.raw_payload_id) is None
        ):
            raise ValueError("invalid quality raw payload locator")
        if self.record_index is not None and (
            type(self.record_index) is not int or self.record_index < 0
        ):
            raise ValueError("invalid quality record index")
        if self.assertion_reference is not None and (
            type(self.assertion_reference) is not str
            or not is_qualified_binding_reference(self.assertion_reference)
        ):
            raise ValueError("invalid quality assertion locator")

        _validate_sec_locator(self)


def _validate_sec_locator(locator: SourceLineageLocator) -> None:
    if locator.sec_dataset is not None and (
        type(locator.sec_dataset) is not str
        or locator.sec_dataset
        not in ("companyfacts", SUBMISSIONS, SUBMISSIONS_HISTORY)
    ):
        raise ValueError("invalid SEC quality dataset locator")
    branch = locator.fact_branch
    if branch is None:
        return
    if type(branch) is not tuple or len(branch) != 3:
        raise ValueError("invalid SEC quality fact locator")
    patterns = (SOURCE_NAME_PATTERN, SOURCE_NAME_PATTERN, UNIT_PATTERN)
    if any(
        type(value) is not str or pattern.fullmatch(value) is None
        for pattern, value in zip(patterns, branch, strict=True)
    ):
        raise ValueError("invalid SEC quality fact locator")


def _validate_capture_identifier(value: str | None) -> None:
    if value is None:
        return
    if type(value) is not str:
        raise ValueError("invalid quality capture identifier")
    try:
        _validate_run_or_request_id(value, "capture identifier")
    except PolicyError:
        raise ValueError("invalid quality capture identifier") from None
    prefix, separator, _ = value.partition(":")
    if separator and prefix.lower() in _RESERVED_URI_SCHEMES:
        raise ValueError("invalid quality capture identifier")


@dataclass(frozen=True, slots=True)
class SecurityEvidenceRef:
    """One assertion ID and its optional provider capture locator."""

    qualified_id: str
    capture: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not is_qualified_binding_reference(self.qualified_id):
            raise ValueError("invalid identity evidence identifier")
        if type(self.capture) is not tuple:
            raise ValueError("invalid identity capture locator")
        if self.capture:
            _validate_identity_capture(self.capture)


def _validate_identity_capture(capture: tuple[str, ...]) -> None:
    if len(capture) != 6 or any(type(value) is not str for value in capture):
        raise ValueError("invalid identity capture locator")
    if capture[0] not in (Provider.MASSIVE.value, Provider.SEC_EDGAR.value):
        raise ValueError("invalid identity capture provider")
    for value in capture[1:5]:
        _validate_evidence_reference(value)
    if (
        re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
            r"(?:\.[0-9]{6})?\+00:00",
            capture[5],
        )
        is None
    ):
        raise ValueError("invalid identity capture timestamp")
    try:
        datetime.fromisoformat(capture[5])
    except ValueError:
        raise ValueError("invalid identity capture timestamp") from None


@dataclass(frozen=True, slots=True)
class RecordRevisionRef:
    record_type: RecordType
    source_namespace: tuple[str, ...]
    source_record_key: str = field(repr=False)
    source_revision_fingerprint: str
    schema_version: int
    lineage: SourceLineageLocator
    listing_evidence: SecurityEvidenceRef | None = field(
        default=None, kw_only=True
    )
    issuer_evidence: SecurityEvidenceRef | None = field(
        default=None, kw_only=True
    )

    def __post_init__(self) -> None:
        _validate_security_revision(self)
        if self.record_type is RecordType.PRICE_BAR and (
            type(self.source_record_key) is not str
            or _PRICE_BAR_SOURCE_KEY.fullmatch(self.source_record_key) is None
        ):
            raise ValueError("invalid PriceBar source record key")
        _validate_sec_revision_identity(self)
        if not isinstance(self.lineage, SourceLineageLocator):
            raise ValueError("invalid quality lineage locator")
        if not isinstance(self.source_namespace, tuple) or any(
            not isinstance(part, str) for part in self.source_namespace
        ):
            raise ValueError("source namespace requires immutable text")


def _validate_security_revision(revision: RecordRevisionRef) -> None:
    listing, issuer = revision.listing_evidence, revision.issuer_evidence
    if revision.record_type is not RecordType.SECURITY_MASTER:
        if listing is not None or issuer is not None:
            raise ValueError("identity evidence requires a security revision")
        return
    if type(listing) is not SecurityEvidenceRef or (
        issuer is not None and type(issuer) is not SecurityEvidenceRef
    ):
        raise ValueError("invalid security revision evidence")
    if type(revision.lineage) is not SourceLineageLocator or (
        revision.lineage != SourceLineageLocator()
    ):
        raise ValueError("security capture locators require evidence roles")
    _validate_security_namespace(revision.source_namespace)
    _validate_security_revision_keys(revision)


def _validate_security_namespace(namespace: tuple[str, ...]) -> None:
    if (
        type(namespace) is not tuple
        or len(namespace) != 2
        or (
            type(namespace[0]) is not str
            or namespace[0]
            not in (Provider.MASSIVE.value, Provider.SEC_EDGAR.value)
            or type(namespace[1]) is not str
        )
    ):
        raise ValueError("invalid security revision namespace")
    _validate_evidence_reference(namespace[1])


def _validate_security_revision_keys(revision: RecordRevisionRef) -> None:
    if (
        type(revision.schema_version) is not int
        or revision.schema_version != SECURITY_MASTER_SCHEMA_VERSION
    ):
        raise ValueError("unsupported security revision schema")
    for value in (
        revision.source_record_key,
        revision.source_revision_fingerprint,
    ):
        if (
            type(value) is not str
            or _PRICE_BAR_SOURCE_KEY.fullmatch(value) is None
        ):
            raise ValueError("invalid security revision key")


def _validate_sec_revision_identity(revision: RecordRevisionRef) -> None:
    if revision.record_type in (
        RecordType.FINANCIAL_FACT,
        RecordType.FILING_RECORD,
    ):
        if not isinstance(revision.record_type, RecordType):
            raise ValueError("invalid SEC quality record type")
        _validate_sec_namespace(revision.source_namespace)
        if not all(
            type(value) is str and _SEC_SOURCE_ID.fullmatch(value) is not None
            for value in (
                revision.source_record_key,
                revision.source_revision_fingerprint,
            )
        ):
            raise ValueError("invalid SEC quality source identity")


def _validate_sec_namespace(namespace: tuple[str, ...]) -> None:
    if (
        type(namespace) is not tuple
        or len(namespace) != 1
        or type(namespace[0]) is not str
        or namespace != _SEC_SOURCE_NAMESPACE
    ):
        raise ValueError("invalid SEC quality source namespace")


@dataclass(frozen=True, slots=True)
class QualityPitResult:
    candidate: PriceBar | FinancialFact | FilingRecord | SecurityMaster = (
        field(repr=False)
    )
    revision: RecordRevisionRef
    findings: tuple[QualityFinding, ...]
    classification: QualityClassification
    available_at: datetime | None
    reasons: tuple[ClassificationReason, ...]
    evidence_references: tuple[str, ...] = field(repr=False)
    policy_version: str
    schema_version: int = RESULT_SCHEMA_VERSION
    corroborating_filing_revisions: tuple[RecordRevisionRef, ...] = field(
        default=(), kw_only=True
    )

    _issuance: object | None = field(default=None, init=False, repr=False)
    _provenance: PriceBarProvenance = field(
        default=PriceBarProvenance.UNVERIFIED, init=False
    )

    def __post_init__(self) -> None:
        _validate_candidate_revision(self)
        _validate_result_sequences(self)
        _validate_security_result_evidence(self)
        _canonicalize_corroboration(self)
        object.__setattr__(
            self, "findings", _canonical_findings(self.findings)
        )
        _validate_classification(self)
        if (
            type(self.schema_version) is not int
            or self.schema_version != RESULT_SCHEMA_VERSION
        ):
            raise ValueError("unsupported quality result schema version")

    @property
    def is_evaluator_issued(self) -> bool:
        """True for decisions issued by the in-process evaluator."""
        return self._issuance is _EVALUATOR_ISSUANCE

    @property
    def provenance(self) -> PriceBarProvenance:
        """Runtime context assessment, independent of publication availability."""
        return self._provenance


def _mark_evaluator_issued(
    result: QualityPitResult,
    provenance: PriceBarProvenance = PriceBarProvenance.UNVERIFIED,
) -> QualityPitResult:
    # An init=False field is not carried over by dataclasses.replace().
    object.__setattr__(result, "_issuance", _EVALUATOR_ISSUANCE)
    object.__setattr__(result, "_provenance", provenance)
    return result


def _validate_candidate_revision(result: QualityPitResult) -> None:
    if (
        type(result.revision) is not RecordRevisionRef
        or type(result.revision.schema_version) is not int
    ):
        raise ValueError("invalid quality revision")
    expected = _policy_revision(result)
    if result.revision != expected:
        raise ValueError("candidate and quality revision differ")


def _policy_revision(result: QualityPitResult) -> RecordRevisionRef:
    policy, candidate = result.policy_version, result.candidate
    if policy == PRICE_BAR_QUALITY_POLICY:
        if not isinstance(candidate, PriceBar):
            raise ValueError("quality policy requires a PriceBar")
        return price_bar_revision(candidate)
    if policy == SEC_FACT_QUALITY_POLICY and isinstance(
        candidate, FinancialFact
    ):
        return sec_record_revision(candidate)
    if policy == SEC_FILING_QUALITY_POLICY and isinstance(
        candidate, FilingRecord
    ):
        return sec_record_revision(candidate)
    if policy == SECURITY_MASTER_QUALITY_POLICY and isinstance(
        candidate, SecurityMaster
    ):
        return security_master_revision(candidate)
    raise ValueError("unsupported quality policy version")


def security_master_revision(record: SecurityMaster) -> RecordRevisionRef:
    """Derive a revision from the original candidate with Slice 1 recipes."""
    _validate_security_candidate(record)
    key, fingerprint, listing, issuer = _revision_key(record)
    return RecordRevisionRef(
        RecordType.SECURITY_MASTER,
        record.source_namespace,
        key,
        fingerprint,
        record.schema_version,
        SourceLineageLocator(),
        listing_evidence=_security_evidence_ref(record.evidence, listing),
        issuer_evidence=(
            _security_evidence_ref(record.issuer_evidence, issuer)
            if record.issuer_evidence is not None
            else None
        ),
    )


def _validate_security_candidate(record: SecurityMaster) -> None:
    _validate_observation(record)
    if record.available_at is not None:
        raise ValueError("identity evidence requires unknown availability")
    cik = record.issuer_cik
    if cik is not None and (
        not isinstance(cik, str) or not is_issuer_cik(str.__str__(cik))
    ):
        raise ValueError("invalid issuer CIK")
    # Reapply Component 4D contract checks while retaining the supplied record.
    replace(record)
    replace(record.evidence)
    if record.issuer_evidence is not None:
        replace(record.issuer_evidence)


def security_evidence_ids(revision: RecordRevisionRef) -> tuple[str, ...]:
    """Return qualified IDs in listing then issuer role order."""
    return tuple(
        item.qualified_id
        for item in (revision.listing_evidence, revision.issuer_evidence)
        if item is not None
    )


def _validate_security_result_evidence(result: QualityPitResult) -> None:
    if isinstance(result.candidate, SecurityMaster):
        if result.evidence_references != security_evidence_ids(
            result.revision
        ):
            raise ValueError("candidate and quality evidence differ")
    elif any(
        finding.related_revision is not None for finding in result.findings
    ):
        raise ValueError(
            "related identity revisions require a security candidate"
        )


def _security_evidence_ref(
    evidence: IdentityEvidence, qualified_id: str
) -> SecurityEvidenceRef:
    capture = () if evidence.provider is None else _capture_key(evidence)
    return SecurityEvidenceRef(
        qualified_id,
        (
            (evidence.provider.value, *capture)
            if capture and evidence.provider
            else ()
        ),
    )


def sec_record_revision(
    record: FinancialFact | FilingRecord,
) -> RecordRevisionRef:
    is_fact = isinstance(record, FinancialFact)
    version = 1 if is_fact else FILING_RECORD_SCHEMA_VERSION
    if (
        type(record.schema_version) is not int
        or record.schema_version != version
    ):
        raise ValueError("unsupported SEC quality candidate schema version")
    if isinstance(record, FilingRecord):
        _validate_sec_document_locators(record)
    record_type = (
        RecordType.FINANCIAL_FACT if is_fact else RecordType.FILING_RECORD
    )
    return RecordRevisionRef(
        record_type,
        _SEC_SOURCE_NAMESPACE,
        record.source_record_key,
        record.source_revision_fingerprint,
        record.schema_version,
        _sec_record_locator(record.lineage),
    )


def _validate_sec_document_locators(record: FilingRecord) -> None:
    paths = (record.primary_document, record.document_url)
    for path in paths:
        if path is None:
            continue
        if type(path) is not str or re.search(
            r"[?#@=\x00-\x1f\x7f]|%(?!20)", path
        ):
            raise ValueError("invalid SEC quality document locator")


def _sec_record_locator(
    lineage: FinancialFactLineage | FilingRecordLineage,
) -> SourceLineageLocator:
    if not isinstance(lineage, (FinancialFactLineage, FilingRecordLineage)):
        return SourceLineageLocator()
    ids = (lineage.run_id, lineage.request_id, lineage.raw_payload_id)
    if isinstance(lineage, FinancialFactLineage):
        return SourceLineageLocator(
            *ids,
            lineage.record_index,
            sec_dataset="companyfacts",
            fact_branch=(
                lineage.taxonomy,
                lineage.concept,
                lineage.original_unit,
            ),
        )
    return SourceLineageLocator(
        *ids, lineage.row_index, sec_dataset=lineage.dataset
    )


def price_bar_revision(bar: PriceBar) -> RecordRevisionRef:
    if (
        type(bar.schema_version) is not int
        or bar.schema_version != _PRICE_BAR_SCHEMA_VERSION
    ):
        raise ValueError("unsupported PriceBar schema version")
    return RecordRevisionRef(
        RecordType.PRICE_BAR,
        (Provider.MASSIVE.value,),
        bar.source_record_key,
        bar.source_revision_fingerprint,
        bar.schema_version,
        _price_bar_locator(bar.lineage),
    )


def _price_bar_locator(lineage: PriceBarLineage) -> SourceLineageLocator:
    if not isinstance(lineage, PriceBarLineage):
        return SourceLineageLocator()
    if type(lineage.binding_evidence_reference) is not str:
        raise ValueError("invalid quality binding locator")
    try:
        _validate_evidence_reference(lineage.binding_evidence_reference)
    except ValueError:
        raise ValueError("invalid quality binding locator") from None
    return SourceLineageLocator(
        lineage.run_id,
        lineage.request_id,
        lineage.raw_payload_id,
        lineage.record_index,
    )


def _validate_result_sequences(result: QualityPitResult) -> None:
    if not isinstance(result.findings, tuple) or any(
        not isinstance(item, QualityFinding) for item in result.findings
    ):
        raise ValueError("quality findings require an immutable typed tuple")
    if not isinstance(result.reasons, tuple) or any(
        not isinstance(item, ClassificationReason) for item in result.reasons
    ):
        raise ValueError(
            "classification reasons require an immutable typed tuple"
        )
    if not isinstance(result.evidence_references, tuple) or any(
        not is_qualified_binding_reference(item)
        for item in result.evidence_references
    ):
        raise ValueError("invalid quality evidence reference")


def _canonical_findings(
    findings: tuple[QualityFinding, ...],
) -> tuple[QualityFinding, ...]:
    return tuple(sorted(set(findings), key=_finding_sort_key))


def _canonicalize_corroboration(result: QualityPitResult) -> None:
    revisions = result.corroborating_filing_revisions
    if type(revisions) is not tuple or (
        revisions and not isinstance(result.candidate, FinancialFact)
    ):
        raise ValueError("invalid filing corroboration evidence")
    for revision in revisions:
        _validate_filing_corroboration_revision(revision)
    object.__setattr__(
        result,
        "corroborating_filing_revisions",
        tuple(sorted(set(revisions), key=_corroboration_sort_key)),
    )


def _validate_filing_corroboration_revision(
    revision: RecordRevisionRef,
) -> None:
    if not isinstance(revision, RecordRevisionRef):
        raise ValueError("invalid filing corroboration evidence")
    locator = revision.lineage
    if (
        revision.record_type is not RecordType.FILING_RECORD
        or revision.source_namespace != _SEC_SOURCE_NAMESPACE
        or type(revision.schema_version) is not int
        or revision.schema_version != FILING_RECORD_SCHEMA_VERSION
        or locator.sec_dataset not in (SUBMISSIONS, SUBMISSIONS_HISTORY)
        or locator.fact_branch is not None
        or locator.assertion_reference is not None
        or locator.record_index is None
        or not (
            locator.run_id and locator.request_id and locator.raw_payload_id
        )
    ):
        raise ValueError("invalid filing corroboration evidence")


def _corroboration_sort_key(
    revision: RecordRevisionRef,
) -> tuple[str, str, str, str, str, str, int]:
    locator = revision.lineage
    return (
        revision.source_record_key,
        revision.source_revision_fingerprint,
        locator.run_id or "",
        locator.request_id or "",
        locator.raw_payload_id or "",
        locator.sec_dataset or "",
        locator.record_index if locator.record_index is not None else -1,
    )


def _finding_sort_key(
    finding: QualityFinding,
) -> tuple[int, str, str, str, tuple[tuple[str, ...], ...]]:
    return (
        0 if finding.severity is QualitySeverity.ERROR else 1,
        finding.code.value,
        finding.field.value if finding.field is not None else "",
        finding.evidence_locator.value,
        _related_revision_sort_key(finding.related_revision),
    )


def _related_revision_sort_key(
    revision: RecordRevisionRef | None,
) -> tuple[tuple[str, ...], ...]:
    if revision is None:
        return ()
    return (
        revision.source_namespace,
        (revision.source_record_key, revision.source_revision_fingerprint),
        *(
            (item.qualified_id, *item.capture) if item is not None else ()
            for item in (revision.listing_evidence, revision.issuer_evidence)
        ),
    )


def _validate_classification(result: QualityPitResult) -> None:
    if (
        result.available_at is not None
        or result.classification is QualityClassification.PIT_ELIGIBLE
    ):
        raise ValueError(
            "quality results require unverified publication availability"
        )
    classification, reason = unverified_disposition(result.findings)
    if result.classification is not classification or result.reasons != (
        reason,
    ):
        raise ValueError("classification differs from quality findings")


def unverified_disposition(
    findings: tuple[QualityFinding, ...],
) -> tuple[QualityClassification, ClassificationReason]:
    if any(finding.severity is QualitySeverity.ERROR for finding in findings):
        return (
            QualityClassification.INVALID,
            ClassificationReason.QUALITY_FAILURE,
        )
    return (
        QualityClassification.PIT_UNKNOWN,
        ClassificationReason.PUBLICATION_UNVERIFIED,
    )
