"""Group SecurityMaster observations by assignment, content and assertion."""

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256

from stock_radar.ingestion.contracts.security_master import (
    IdentityEvidence,
    IdentityRawLineage,
    SecurityMaster,
    _validate_evidence_reference,
)

_REVISION_KEY = tuple[str, str, str, str]
_CAPTURE_KEY = tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SecurityRevisionGroup:
    """One source revision with all distinct original observations."""

    assignment_key: str
    content_fingerprint: str
    listing_evidence_id: str
    issuer_evidence_id: str | None
    observations: tuple[SecurityMaster, ...]

    def __post_init__(self) -> None:
        if type(self.observations) is not tuple or not self.observations:
            raise ValueError(
                "security revision group requires a nonempty tuple"
            )
        expected = _group_revision_key(self)
        for record in self.observations:
            _validate_observation(record)
            if _revision_key(record) != expected:
                raise ValueError("security revision group identity mismatch")
        object.__setattr__(
            self,
            "observations",
            _distinct_captures(self.observations),
        )


def _group_revision_key(group: SecurityRevisionGroup) -> _REVISION_KEY:
    required = (
        group.assignment_key,
        group.content_fingerprint,
        group.listing_evidence_id,
    )
    issuer = group.issuer_evidence_id
    if any(type(value) is not str for value in required) or (
        issuer is not None and (type(issuer) is not str or not issuer)
    ):
        raise ValueError("security revision group identity mismatch")
    return (*required, issuer or "")


def security_assignment_key(record: SecurityMaster) -> str:
    """Derive a logical key independently of the claimed security ID."""
    _validate_observation(record)
    return _assignment_key(record)


def security_content_fingerprint(record: SecurityMaster) -> str:
    """Hash normalized claim content independently of assertion and capture."""
    _validate_observation(record)
    return _content_fingerprint(record)


def group_security_revisions(
    records: tuple[SecurityMaster, ...],
) -> tuple[SecurityRevisionGroup, ...]:
    """Retain all revisions and distinct captures in canonical order."""
    if type(records) is not tuple:
        raise ValueError("security revisions require an immutable tuple")
    groups: dict[_REVISION_KEY, list[SecurityMaster]] = {}
    for record in records:
        _validate_observation(record)
        groups.setdefault(_revision_key(record), []).append(record)
    return tuple(
        SecurityRevisionGroup(
            assignment,
            content,
            listing,
            issuer or None,
            tuple(observations),
        )
        for (assignment, content, listing, issuer), observations in sorted(
            groups.items()
        )
    )


def _revision_key(record: SecurityMaster) -> _REVISION_KEY:
    namespace = record.source_namespace
    return (
        _assignment_key(record),
        _content_fingerprint(record),
        record.evidence.qualified_id(namespace),
        (
            record.issuer_evidence.qualified_id(namespace)
            if record.issuer_evidence is not None
            else ""
        ),
    )


def _assignment_key(record: SecurityMaster) -> str:
    return _digest(
        (
            "security-master/assignment/v1",
            *record.source_namespace,
            record.source_symbol,
            _date_text(record.effective_from),
        )
    )


def _content_fingerprint(record: SecurityMaster) -> str:
    return _digest(
        (
            "security-master/content/v1",
            record.schema_version,
            *record.source_namespace,
            record.source_symbol,
            record.security_id,
            record.exchange,
            record.currency,
            _date_text(record.effective_from),
            _date_text(record.effective_to),
            record.issuer_cik,
            _evidence_support(record.evidence),
            _evidence_support(record.issuer_evidence),
        )
    )


def _evidence_support(
    evidence: IdentityEvidence | None,
) -> tuple[str | None, str | None, str | None, bool] | None:
    if evidence is None:
        return None
    return (
        evidence.provider.value if evidence.provider is not None else None,
        _date_text(evidence.effective_from),
        _date_text(evidence.effective_to),
        evidence.open_ended,
    )


def _date_text(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def _digest(fields: tuple[object, ...]) -> str:
    data = json.dumps(fields, ensure_ascii=True, separators=(",", ":"))
    return "v1:" + sha256(data.encode("ascii")).hexdigest()


def _distinct_captures(
    observations: tuple[SecurityMaster, ...],
) -> tuple[SecurityMaster, ...]:
    # Every member already matches the group's content and assertion identity.
    by_capture: dict[tuple[_CAPTURE_KEY, _CAPTURE_KEY], SecurityMaster] = {}
    for record in observations:
        capture = (
            _capture_key(record.evidence),
            _capture_key(record.issuer_evidence),
        )
        by_capture.setdefault(capture, record)
    return tuple(by_capture[key] for key in sorted(by_capture))


def _capture_key(evidence: IdentityEvidence | None) -> _CAPTURE_KEY:
    if evidence is None or evidence.raw_lineage is None:
        return ()
    raw = evidence.raw_lineage
    return (
        raw.run_id,
        raw.request_id,
        raw.raw_payload_id,
        raw.record_locator,
        _capture_timestamp(raw.ingested_at),
    )


def _capture_timestamp(value: datetime) -> str:
    error = "invalid security revision capture timestamp"
    if not isinstance(value, datetime):
        raise ValueError(error)
    try:
        offset = datetime.utcoffset(value)
    except Exception:
        # A caller-provided tzinfo callback can raise any ordinary exception.
        raise ValueError(error) from None
    if offset is None or timedelta.__eq__(offset, timedelta(0)) is not True:
        raise ValueError(error)
    return datetime.isoformat(datetime.replace(value, tzinfo=timezone.utc))


def _validate_observation(record: SecurityMaster) -> None:
    if type(record) is not SecurityMaster:
        raise ValueError("security revisions require SecurityMaster records")
    _validate_identifiers(record.security_id, record.source_identity)
    if type(record.source_symbol) is not str:
        raise ValueError("invalid security revision source symbol")
    if record.currency is not None and type(record.currency) is not str:
        raise ValueError("invalid security revision currency")
    exchange = record.exchange
    if exchange is not None and (
        type(exchange) is not str or not exchange.strip()
    ):
        raise ValueError("invalid security revision exchange label")
    _validate_evidence_identifiers(record.evidence)
    if record.issuer_evidence is not None:
        _validate_evidence_identifiers(record.issuer_evidence)


def _validate_evidence_identifiers(evidence: IdentityEvidence) -> None:
    if type(evidence) is not IdentityEvidence:
        raise ValueError("invalid security revision evidence")
    _validate_identifiers(
        *evidence.assertion_version, evidence.evidence_reference
    )
    raw = evidence.raw_lineage
    if raw is not None:
        if type(raw) is not IdentityRawLineage:
            raise ValueError("invalid security revision capture lineage")
        _validate_identifiers(
            raw.run_id, raw.request_id, raw.raw_payload_id, raw.record_locator
        )


def _validate_identifiers(*values: str) -> None:
    for value in values:
        if type(value) is not str:
            raise ValueError("invalid security revision identifier")
        try:
            _validate_evidence_reference(value)
        except ValueError:
            raise ValueError("invalid security revision identifier") from None
