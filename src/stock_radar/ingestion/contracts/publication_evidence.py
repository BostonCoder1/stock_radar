"""Immutable, structurally validated publication claims."""

import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from enum import Enum

from stock_radar.ingestion.contracts.filing_record import (
    FILING_RECORD_SCHEMA_VERSION,
    SUBMISSIONS,
    SUBMISSIONS_HISTORY,
)
from stock_radar.ingestion.contracts.provider_types import Provider
from stock_radar.ingestion.contracts.quality_pit import (
    RecordRevisionRef,
    RecordType,
    SecurityEvidenceRef,
    SourceLineageLocator,
    _PAYLOAD_ID,
    _PRICE_BAR_SCHEMA_VERSION,
    _SEC_SOURCE_ID,
)
from stock_radar.ingestion.contracts.security_master import (
    SCHEMA_VERSION as SECURITY_MASTER_SCHEMA_VERSION,
    _validate_evidence_reference,
)

PUBLICATION_CLAIM_SCHEMA_VERSION = 1
PUBLICATION_ARTIFACT_SCHEMA_VERSION = 1
_ARTIFACT_SOURCES = frozenset(provider.value for provider in Provider)
_TARGET_DATASETS = {
    RecordType.PRICE_BAR: (None,),
    RecordType.FINANCIAL_FACT: ("companyfacts",),
    RecordType.FILING_RECORD: (SUBMISSIONS, SUBMISSIONS_HISTORY),
    RecordType.SECURITY_MASTER: (),
}
_DATE_TEXT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_DATETIME_TEXT = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}"
    r"(?::(?P<seconds>[0-9]{2})(?P<fraction>\.[0-9]{3}(?:[0-9]{3})?)?)?"
    r"(?P<offset>Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?"
)
_TIMESTAMP_ERROR = "invalid publication timestamp claim"
_REVISION_ERROR = "invalid publication target revision"


class PublicationSemantics(str, Enum):
    ORIGINAL_RELEASE = "original_release"
    OBSERVABLE_BY = "observable_by"


class TimestampPrecision(str, Enum):
    DATE = "date"
    MINUTE = "minute"
    SECOND = "second"
    MILLISECOND = "millisecond"
    MICROSECOND = "microsecond"


class TimestampTimezone(str, Enum):
    DATE_ONLY = "date_only"
    OFFSET_FREE = "offset_free"
    UNKNOWN_OFFSET = "unknown_offset"
    EXPLICIT_OFFSET = "explicit_offset"


@dataclass(frozen=True, slots=True)
class PublicationTimestamp:
    """Original timestamp text and its structurally interpretable precision."""

    original: str
    precision: TimestampPrecision
    timezone_semantics: TimestampTimezone = field(init=False)
    utc_timestamp: datetime | None = field(init=False)

    def __post_init__(self) -> None:
        if (
            type(self.original) is not str
            or type(self.precision) is not TimestampPrecision
        ):
            raise ValueError(_TIMESTAMP_ERROR)
        try:
            semantics, timestamp = _parse_timestamp(
                self.original, self.precision
            )
        except (ValueError, OverflowError):
            raise ValueError(_TIMESTAMP_ERROR) from None
        object.__setattr__(self, "timezone_semantics", semantics)
        object.__setattr__(self, "utc_timestamp", timestamp)


def _parse_timestamp(
    text: str, precision: TimestampPrecision
) -> tuple[TimestampTimezone, datetime | None]:
    if precision is TimestampPrecision.DATE:
        if _DATE_TEXT.fullmatch(text) is None:
            raise ValueError(_TIMESTAMP_ERROR)
        date.fromisoformat(text)
        return TimestampTimezone.DATE_ONLY, None
    parsed = _DATETIME_TEXT.fullmatch(text)
    if parsed is None or _datetime_precision(parsed) is not precision:
        raise ValueError(_TIMESTAMP_ERROR)
    value = datetime.fromisoformat(text)
    offset = parsed["offset"]
    if offset is None:
        return TimestampTimezone.OFFSET_FREE, None
    if offset == "-00:00":
        return TimestampTimezone.UNKNOWN_OFFSET, None
    return TimestampTimezone.EXPLICIT_OFFSET, value.astimezone(timezone.utc)


def _datetime_precision(parsed: re.Match[str]) -> TimestampPrecision:
    if parsed["seconds"] is None:
        return TimestampPrecision.MINUTE
    fraction = parsed["fraction"]
    if fraction is None:
        return TimestampPrecision.SECOND
    if len(fraction) == 4:
        return TimestampPrecision.MILLISECOND
    return TimestampPrecision.MICROSECOND


@dataclass(frozen=True, slots=True)
class PublicationArtifactRef:
    """Opaque location of an artifact cited by a publication claim."""

    source: str
    artifact_locator: str
    entry_locator: str | None = None
    content_sha256: str | None = None
    capture: SourceLineageLocator | None = None
    schema_version: int = PUBLICATION_ARTIFACT_SCHEMA_VERSION

    def __post_init__(self) -> None:
        _validate_publication_schema(
            self.schema_version, PUBLICATION_ARTIFACT_SCHEMA_VERSION
        )
        for identifier in (self.source, self.artifact_locator):
            _validate_publication_identifier(identifier)
        if self.entry_locator is not None:
            _validate_publication_identifier(self.entry_locator)
        digest = self.content_sha256
        if digest is not None and (
            type(digest) is not str or _PAYLOAD_ID.fullmatch(digest) is None
        ):
            raise ValueError("invalid publication artifact digest")
        if self.capture is not None:
            _validate_artifact_capture(self.source, self.capture)


def _validate_artifact_capture(
    source: str, capture: SourceLineageLocator
) -> None:
    _validate_lineage(capture)
    if (
        source not in _ARTIFACT_SOURCES
        or not _has_capture_coordinates(capture)
        or capture.assertion_reference is not None
        or (
            capture.sec_dataset is not None
            and source != Provider.SEC_EDGAR.value
        )
        or (
            capture.fact_branch is not None
            and capture.sec_dataset != "companyfacts"
        )
    ):
        raise ValueError("invalid publication artifact capture")


def _has_capture_coordinates(locator: SourceLineageLocator) -> bool:
    return all(
        value is not None
        for value in (
            locator.run_id,
            locator.request_id,
            locator.raw_payload_id,
        )
    )


def _validate_publication_identifier(value: str) -> None:
    if type(value) is not str:
        raise ValueError("invalid publication identifier")
    try:
        _validate_evidence_reference(value)
    except ValueError:
        raise ValueError("invalid publication identifier") from None
    _reject_credential_identifier(value)


def _reject_credential_identifier(value: str) -> None:
    prefix, separator, _ = value.partition(":")
    label = re.sub(r"[-_.]", "", prefix.lower())
    if separator and label in {
        "authorization",
        "proxyauthorization",
        "bearer",
        "password",
        "passwd",
        "apikey",
        "xapikey",
        "token",
        "authtoken",
        "accesstoken",
        "refreshtoken",
        "secret",
        "clientsecret",
    }:
        raise ValueError("invalid publication identifier")


def _validate_publication_schema(value: int, version: int) -> None:
    if type(value) is not int or value != version:
        raise ValueError("unsupported publication evidence schema")


@dataclass(frozen=True, slots=True)
class PublicationClaim:
    """Caller-supplied assertion about an exact revision's publication."""

    target: RecordRevisionRef
    semantics: PublicationSemantics
    authority_id: str
    artifact: PublicationArtifactRef
    timestamp: PublicationTimestamp
    schema_version: int = PUBLICATION_CLAIM_SCHEMA_VERSION

    def __post_init__(self) -> None:
        _validate_publication_schema(
            self.schema_version, PUBLICATION_CLAIM_SCHEMA_VERSION
        )
        if type(self.semantics) is not PublicationSemantics:
            raise ValueError("invalid publication semantics")
        if type(self.artifact) is not PublicationArtifactRef:
            raise ValueError("invalid publication artifact reference")
        if type(self.timestamp) is not PublicationTimestamp:
            raise ValueError(_TIMESTAMP_ERROR)
        _validate_publication_identifier(self.authority_id)
        _validate_target(self.target)


def _validate_target(target: RecordRevisionRef) -> None:
    if (
        type(target) is not RecordRevisionRef
        or type(target.record_type) is not RecordType
    ):
        raise ValueError(_REVISION_ERROR)
    _validate_target_fields(target)
    _validate_lineage(target.lineage)
    for evidence in (target.listing_evidence, target.issuer_evidence):
        if evidence is not None:
            if type(evidence) is not SecurityEvidenceRef:
                raise ValueError(_REVISION_ERROR)
            replace(evidence)
            for identifier in evidence.capture[1:5]:
                _reject_credential_identifier(identifier)
    replace(target)
    _validate_target_lineage(target)


def _validate_target_fields(target: RecordRevisionRef) -> None:
    namespace = target.source_namespace
    if type(namespace) is not tuple or any(
        type(part) is not str for part in namespace
    ):
        raise ValueError(_REVISION_ERROR)
    if (
        type(target.source_record_key) is not str
        or _SEC_SOURCE_ID.fullmatch(target.source_record_key) is None
    ):
        raise ValueError(_REVISION_ERROR)
    fingerprint = target.source_revision_fingerprint
    pattern = (
        _PAYLOAD_ID
        if target.record_type is RecordType.PRICE_BAR
        else _SEC_SOURCE_ID
    )
    if type(fingerprint) is not str or pattern.fullmatch(fingerprint) is None:
        raise ValueError(_REVISION_ERROR)
    _validate_target_namespace_and_schema(target)


def _validate_target_namespace_and_schema(target: RecordRevisionRef) -> None:
    for identifier in target.source_namespace:
        _reject_credential_identifier(identifier)
    version = {
        RecordType.PRICE_BAR: _PRICE_BAR_SCHEMA_VERSION,
        RecordType.FINANCIAL_FACT: 1,
        RecordType.FILING_RECORD: FILING_RECORD_SCHEMA_VERSION,
        RecordType.SECURITY_MASTER: SECURITY_MASTER_SCHEMA_VERSION,
    }[target.record_type]
    if (
        type(target.schema_version) is not int
        or target.schema_version != version
    ):
        raise ValueError(_REVISION_ERROR)
    if (
        target.record_type is RecordType.PRICE_BAR
        and target.source_namespace != (Provider.MASSIVE.value,)
    ):
        raise ValueError(_REVISION_ERROR)


def _validate_lineage(locator: SourceLineageLocator) -> None:
    if type(locator) is not SourceLineageLocator:
        raise ValueError("invalid publication lineage locator")
    replace(locator)
    for identifier in (locator.run_id, locator.request_id):
        if identifier is not None:
            _reject_credential_identifier(identifier)


def _validate_target_lineage(target: RecordRevisionRef) -> None:
    locator = target.lineage
    if locator == SourceLineageLocator():
        return
    if (
        not _has_capture_coordinates(locator)
        or locator.record_index is None
        or locator.assertion_reference is not None
    ):
        raise ValueError(_REVISION_ERROR)
    if locator.sec_dataset not in _TARGET_DATASETS[target.record_type]:
        raise ValueError(_REVISION_ERROR)
    if (locator.fact_branch is not None) != (
        target.record_type is RecordType.FINANCIAL_FACT
    ):
        raise ValueError(_REVISION_ERROR)
