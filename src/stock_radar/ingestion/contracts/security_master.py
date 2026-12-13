"""Immutable, evidence-backed identity assertions for listed securities."""

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from enum import Enum
from hashlib import sha256

from stock_radar.ingestion.contracts.financial_fact import is_issuer_cik
from stock_radar.ingestion.contracts.price_bar import SecurityBinding
from stock_radar.ingestion.contracts.provider_types import Provider

SCHEMA_VERSION = 1
_MAX_REFERENCE_LENGTH = 128
_REFERENCE_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(?::v?[0-9]+)?")
_RESERVED_URI_SCHEMES = frozenset(
    {"http", "https", "ftp", "file", "mailto", "tel", "data", "javascript"}
)


def _require_text(*values: str) -> None:
    if any(
        not isinstance(value, str) or not value.strip() for value in values
    ):
        raise ValueError("nonempty identity fields are required")


def _validate_evidence_reference(value: str) -> None:
    if (
        not isinstance(value, str)
        or len(value) > _MAX_REFERENCE_LENGTH
        or _REFERENCE_PATTERN.fullmatch(value) is None
        or (
            ":" in value
            and value.partition(":")[0].lower() in _RESERVED_URI_SCHEMES
        )
    ):
        raise ValueError("invalid identity evidence reference")


def _validate_interval(first: date | None, last: date | None) -> None:
    if any(
        value is not None and type(value) is not date
        for value in (first, last)
    ):
        raise ValueError("effective bounds require calendar dates")
    if first is not None and last is not None and last < first:
        raise ValueError("effective interval is reversed")


@dataclass(frozen=True, slots=True)
class IdentityRawLineage:
    run_id: str
    request_id: str
    raw_payload_id: str
    ingested_at: datetime
    record_locator: str = field(repr=False)

    def __post_init__(self) -> None:
        _require_text(
            self.run_id,
            self.request_id,
            self.raw_payload_id,
        )
        _validate_evidence_reference(self.record_locator)
        if not isinstance(self.ingested_at, datetime) or (
            self.ingested_at.utcoffset() != timedelta(0)
        ):
            raise ValueError("identity retrieval time must be UTC")


@dataclass(frozen=True, slots=True)
class IdentityEvidence:
    """Approved assertion reference and the interval it supports."""

    authority: str
    assertion_id: str
    revision: str
    evidence_reference: str = field(repr=False)
    effective_from: date | None = None
    effective_to: date | None = None
    open_ended: bool = False
    provider: Provider | None = None
    raw_lineage: IdentityRawLineage | None = None

    def __post_init__(self) -> None:
        _require_text(
            self.authority,
            self.assertion_id,
            self.revision,
        )
        _validate_evidence_reference(self.evidence_reference)
        _validate_interval(self.effective_from, self.effective_to)
        if type(self.open_ended) is not bool or (
            self.open_ended
            and (self.effective_from is None or self.effective_to is not None)
        ):
            raise ValueError("invalid open-ended evidence")
        _validate_raw_evidence(self)

    @property
    def assertion_version(self) -> tuple[str, str, str]:
        return self.authority, self.assertion_id, self.revision

    def qualified_id(self, namespace: tuple[str, str]) -> str:
        """Identify an assertion revision in its provider and source namespace."""
        parts = (*namespace, *self.assertion_version, self.evidence_reference)
        payload = json.dumps(parts, ensure_ascii=True, separators=(",", ":"))
        return "evidence-v2." + sha256(payload.encode("ascii")).hexdigest()


def _validate_raw_evidence(evidence: IdentityEvidence) -> None:
    if (
        evidence.provider is not None
        and evidence.provider is not Provider.MASSIVE
        and evidence.provider is not Provider.SEC_EDGAR
    ):
        raise ValueError("unsupported identity evidence provider")
    if evidence.raw_lineage is not None and (
        not isinstance(evidence.raw_lineage, IdentityRawLineage)
        or evidence.provider is None
    ):
        raise ValueError("raw identity lineage requires a provider")


@dataclass(frozen=True, slots=True)
class SecurityMaster:
    """One provider-symbol assignment for a caller-supplied stable identity."""

    security_id: str
    provider: Provider
    source_symbol: str
    source_identity: str
    evidence: IdentityEvidence
    exchange: str | None = None
    currency: str | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    issuer_cik: str | None = None
    issuer_evidence: IdentityEvidence | None = None
    schema_version: int = SCHEMA_VERSION
    available_at: None = field(default=None, init=False)

    def __post_init__(self) -> None:
        _require_text(
            self.security_id, self.source_identity, self.source_symbol
        )
        _validate_interval(self.effective_from, self.effective_to)
        _validate_listing(self)
        _validate_issuer(self)
        if not isinstance(self.evidence, IdentityEvidence):
            raise ValueError("identity evidence is required")
        if (
            type(self.schema_version) is not int
            or self.schema_version != SCHEMA_VERSION
        ):
            raise ValueError("unsupported identity schema version")

    @property
    def source_namespace(self) -> tuple[str, str]:
        return self.provider.value, self.source_identity


def _validate_listing(record: SecurityMaster) -> None:
    if (
        record.provider is not Provider.MASSIVE
        and record.provider is not Provider.SEC_EDGAR
    ):
        raise ValueError("unsupported identity provider")
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9.\-]{0,31}", record.source_symbol):
        raise ValueError("invalid provider symbol")
    if record.exchange is not None:
        _require_text(record.exchange)
    if record.currency is not None and (
        not isinstance(record.currency, str)
        or not re.fullmatch(r"[A-Z]{3}", record.currency)
    ):
        raise ValueError("currency requires a three-letter uppercase code")


def _validate_issuer(record: SecurityMaster) -> None:
    if record.issuer_cik is not None:
        if not is_issuer_cik(record.issuer_cik):
            raise ValueError("invalid issuer CIK")
        if not isinstance(record.issuer_evidence, IdentityEvidence):
            raise ValueError("issuer linkage evidence is required")
    elif record.issuer_evidence is not None:
        raise ValueError("issuer linkage evidence requires a CIK")


class IdentityStatus(str, Enum):
    RESOLVED = "resolved"
    MISSING_BINDING = "missing_binding"
    AMBIGUOUS_BINDING = "ambiguous_binding"
    CONFLICTING_EVIDENCE = "conflicting_evidence"
    INSUFFICIENT_EFFECTIVE_DATE = "insufficient_effective_date"
    MISSING_REQUIRED_METADATA = "missing_required_metadata"
    INVALID_IDENTITY_EVIDENCE = "invalid_identity_evidence"


@dataclass(frozen=True, slots=True)
class SymbolResolution:
    status: IdentityStatus
    assignment: SecurityMaster | None = None
    evidence_references: tuple[str, ...] = field(default=(), repr=False)
    evidence_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _validate_evidence_references(self.evidence_references)
        _validate_qualified_ids(self.evidence_ids)


@dataclass(frozen=True, slots=True)
class BindingResolution:
    status: IdentityStatus
    binding: SecurityBinding | None = None
    evidence_references: tuple[str, ...] = field(default=(), repr=False)
    evidence_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _validate_evidence_references(self.evidence_references)
        _validate_qualified_ids(self.evidence_ids)
        if self.binding is not None:
            _validate_evidence_reference(self.binding.evidence_reference)


@dataclass(frozen=True, slots=True)
class IssuerResolution:
    status: IdentityStatus
    security_ids: tuple[str, ...] = ()
    evidence_references: tuple[str, ...] = field(default=(), repr=False)
    evidence_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_immutable_text(self.security_ids)
        _validate_evidence_references(self.evidence_references)
        _validate_qualified_ids(self.evidence_ids)


def _require_immutable_text(values: tuple[str, ...]) -> None:
    if not isinstance(values, tuple):
        raise TypeError("identity results require immutable tuples")
    _require_text(*values)


def _validate_evidence_references(values: tuple[str, ...]) -> None:
    if not isinstance(values, tuple):
        raise TypeError("identity results require immutable tuples")
    for value in values:
        _validate_evidence_reference(value)


def _validate_qualified_ids(values: tuple[str, ...]) -> None:
    if not isinstance(values, tuple):
        raise TypeError("identity results require immutable tuples")
    for value in values:
        if not isinstance(value, str) or not re.fullmatch(
            r"evidence-v2\.[0-9a-f]{64}", value
        ):
            raise ValueError("invalid qualified evidence identifier")
