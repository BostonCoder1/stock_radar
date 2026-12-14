"""Validate daily Massive price candidates without assigning availability."""

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from stock_radar.ingestion.contracts.http_requests import PageRequest
from stock_radar.ingestion.contracts.price_bar import (
    AdjustmentPolicy,
    BarInterval,
    PriceBar,
    PriceBarLineage,
    SecurityBinding,
    utc_trading_date,
)
from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.contracts.quality_pit import (
    FindingCode,
    FindingLocation,
    PriceBarProvenance,
    QualityField,
    QualityFinding,
    QualityPitResult,
    QualitySeverity,
    PRICE_BAR_QUALITY_POLICY,
    _mark_evaluator_issued,
    price_bar_revision,
    is_qualified_binding_reference,
    unverified_disposition,
)
from stock_radar.ingestion.contracts.raw_capture import (
    CommittedRawBatch,
    CommittedRawPayload,
    RawPayloadRef,
)
from stock_radar.ingestion.contracts.security_master import (
    BindingResolution,
    IdentityStatus,
    SecurityMaster,
)
from stock_radar.ingestion.normalization.massive_price_bars import (
    _record_key,
    _revision_fingerprint,
)
from stock_radar.ingestion.normalization.security_master import (
    project_security_binding,
)
from stock_radar.ingestion.raw_capture.sqlite_store import SqliteRawStore


@dataclass(frozen=True, slots=True)
class PriceBarQualityContext:
    """Caller supplies verified capture metadata and an approved selected binding."""

    payload: RawPayloadRef | None = None
    binding: SecurityBinding | None = None


def evaluate_price_bar_quality(
    bar: PriceBar,
    context: PriceBarQualityContext = PriceBarQualityContext(),
) -> QualityPitResult:
    """Retain the candidate and report deterministic quality and PIT status."""
    findings = _candidate_findings(bar) + _lineage_findings(bar, context)
    return _result(bar, findings)


def _candidate_findings(bar: PriceBar) -> tuple[QualityFinding, ...]:
    return (
        _numeric_findings(bar) + _range_findings(bar) + _profile_findings(bar)
    )


def evaluate_verified_price_bar_quality(
    bar: PriceBar,
    store: SqliteRawStore,
    assertions: tuple[SecurityMaster, ...],
) -> QualityPitResult:
    """Check a candidate against durable capture and Component 4D projection."""
    if type(store) is not SqliteRawStore:
        raise TypeError("verified quality requires a SqliteRawStore")
    price_bar_revision(bar)
    if not isinstance(bar.lineage, PriceBarLineage) or not _valid_lineage(
        bar.lineage
    ):
        return evaluate_price_bar_quality(bar)
    batch = SqliteRawStore.load_complete_batch(
        store, bar.lineage.run_id, bar.lineage.request_id
    )
    return _evaluate_verified_batch(bar, batch, assertions)


def _evaluate_verified_batch(
    bar: PriceBar,
    batch: CommittedRawBatch,
    assertions: tuple[SecurityMaster, ...],
) -> QualityPitResult:
    projection = (
        project_security_binding(
            assertions, bar.source_symbol, bar.trading_date
        )
        if type(bar.trading_date) is date
        else None
    )
    binding = projection.binding if projection is not None else None
    raw_issue = _verified_raw_issue(bar, batch, binding)
    identity_issue = _projected_identity_issue(bar, projection)
    findings = _candidate_findings(bar) + tuple(
        issue for issue in (raw_issue, identity_issue) if issue is not None
    )
    return _result(
        bar, findings, _production_provenance(raw_issue, identity_issue)
    )


def _production_provenance(
    raw_issue: QualityFinding | None,
    identity_issue: QualityFinding,
) -> PriceBarProvenance:
    if raw_issue is not None:
        if raw_issue.code is FindingCode.SOURCE_REVISION_MISMATCH:
            return PriceBarProvenance.RAW_CAPTURE_VERIFIED_REVISION_UNVERIFIED
        return PriceBarProvenance.UNVERIFIED
    if identity_issue.code is FindingCode.IDENTITY_AUTHORITY_UNVERIFIED:
        return PriceBarProvenance.RAW_VERIFIED_IDENTITY_AUTHORITY_UNVERIFIED
    return PriceBarProvenance.RAW_CAPTURE_VERIFIED


def _projected_identity_issue(
    bar: PriceBar,
    projected: BindingResolution | None,
) -> QualityFinding:
    location = FindingLocation.SECURITY_BINDING
    if projected is None:
        return QualityFinding(
            FindingCode.BINDING_CONTEXT_UNSUPPORTED,
            QualitySeverity.WARNING,
            location,
        )
    if projected.status is IdentityStatus.CONFLICTING_EVIDENCE:
        return QualityFinding(
            FindingCode.IDENTITY_CONFLICT, QualitySeverity.ERROR, location
        )
    issue = _binding_finding(bar, projected.binding)
    return issue or QualityFinding(
        FindingCode.IDENTITY_AUTHORITY_UNVERIFIED,
        QualitySeverity.WARNING,
        location,
    )


def _verified_raw_issue(
    bar: PriceBar,
    batch: CommittedRawBatch,
    binding: SecurityBinding | None,
) -> QualityFinding | None:
    payload = _located_daily_payload(bar, batch)
    if payload is None or not _matches_payload(bar, payload.reference):
        return _raw_error(FindingCode.RAW_LINEAGE_MISMATCH)
    values = _verified_row_values(bar, payload)
    if values is None:
        return _raw_error(FindingCode.RAW_RECORD_MISMATCH)
    if not _source_revision_matches(bar, values, binding):
        return _raw_error(FindingCode.SOURCE_REVISION_MISMATCH)
    return None


def _raw_error(code: FindingCode) -> QualityFinding:
    return QualityFinding(
        code, QualitySeverity.ERROR, FindingLocation.RAW_CAPTURE
    )


def _source_revision_matches(
    bar: PriceBar,
    values: tuple[Decimal, ...],
    binding: SecurityBinding | None,
) -> bool:
    timestamp = bar.source_timestamp_ms
    if (
        _revision_fingerprint(timestamp, values)
        != bar.source_revision_fingerprint
    ):
        return False
    if binding is None:
        return True
    day = utc_trading_date(timestamp)
    return _record_key(binding.security_id, day) == bar.source_record_key


def _located_daily_payload(
    bar: PriceBar,
    batch: CommittedRawBatch,
) -> CommittedRawPayload | None:
    if (
        batch.request.provider is not Provider.MASSIVE
        or batch.request.scope is not Scope.MARKET_PRICES
    ):
        return None
    return next(
        (
            item
            for item in batch.payloads
            if item.reference.raw_payload_id == bar.lineage.raw_payload_id
        ),
        None,
    )


class _RawNumber(str):
    """A JSON number token, distinguishable from quoted values."""


def _verified_row_values(
    bar: PriceBar, payload: CommittedRawPayload
) -> tuple[Decimal, ...] | None:
    try:
        envelope = json.loads(
            payload.response.body.decode("utf-8"),
            parse_int=_RawNumber,
            parse_float=_RawNumber,
            object_pairs_hook=_unique_raw_fields,
        )
        if not isinstance(envelope, dict) or not _raw_profile_matches(
            bar, envelope
        ):
            return None
        records = envelope.get("results")
        if not isinstance(records, list) or bar.lineage.record_index >= len(
            records
        ):
            return None
        row = records[bar.lineage.record_index]
        return _matching_raw_values(bar, row)
    except (ValueError, InvalidOperation, RecursionError):
        return None


def _unique_raw_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate raw record field")
    return fields


def _raw_profile_matches(bar: PriceBar, record: dict[str, object]) -> bool:
    return (
        record.get("ticker", bar.source_symbol) == bar.source_symbol
        and record.get("adjusted", False) is False
    )


def _matching_raw_values(
    bar: PriceBar, row: object
) -> tuple[Decimal, ...] | None:
    if not isinstance(row, dict) or not _raw_profile_matches(bar, row):
        return None
    timestamp = row.get("t")
    if (
        not isinstance(timestamp, _RawNumber)
        or Decimal(timestamp) != bar.source_timestamp_ms
    ):
        return None
    tokens = tuple(row.get(key) for key in ("o", "h", "l", "c", "v"))
    values = tuple(
        Decimal(token) for token in tokens if isinstance(token, _RawNumber)
    )
    return (
        values
        if values == (bar.open, bar.high, bar.low, bar.close, bar.volume)
        else None
    )


def _numeric_findings(bar: PriceBar) -> tuple[QualityFinding, ...]:
    values = (
        (QualityField.OPEN, bar.open),
        (QualityField.HIGH, bar.high),
        (QualityField.LOW, bar.low),
        (QualityField.CLOSE, bar.close),
        (QualityField.VOLUME, bar.volume),
    )
    findings = []
    for field, value in values:
        code = _numeric_issue(field, value)
        if code is not None:
            findings.append(_candidate_error(code, field))
    return tuple(findings)


def _numeric_issue(field: QualityField, value: object) -> FindingCode | None:
    if not isinstance(value, Decimal) or not value.is_finite():
        return FindingCode.INVALID_DECIMAL
    if field is QualityField.VOLUME:
        return FindingCode.NEGATIVE_VOLUME if value < 0 else None
    return FindingCode.NONPOSITIVE_PRICE if value <= 0 else None


def _range_findings(bar: PriceBar) -> tuple[QualityFinding, ...]:
    if not all(
        isinstance(value, Decimal) and value.is_finite()
        for value in (bar.low, bar.high)
    ):
        return ()
    if bar.low > bar.high:
        return (
            _candidate_error(FindingCode.REVERSED_RANGE, QualityField.HIGH),
        )
    return tuple(
        _candidate_error(FindingCode.PRICE_OUTSIDE_RANGE, field)
        for field, value in (
            (QualityField.OPEN, bar.open),
            (QualityField.CLOSE, bar.close),
        )
        if isinstance(value, Decimal)
        and value.is_finite()
        and not bar.low <= value <= bar.high
    )


def _profile_findings(bar: PriceBar) -> tuple[QualityFinding, ...]:
    findings = []
    if not _trading_date_matches(bar):
        findings.append(
            _candidate_error(
                FindingCode.TRADING_DATE_MISMATCH, QualityField.TRADING_DATE
            )
        )
    if (
        bar.interval is not BarInterval.DAILY
        or bar.adjustment_policy is not AdjustmentPolicy.UNADJUSTED
    ):
        findings.append(_candidate_error(FindingCode.INVALID_PRICE_PROFILE))
    return tuple(findings)


def _trading_date_matches(bar: PriceBar) -> bool:
    try:
        return (
            type(bar.trading_date) is date
            and utc_trading_date(bar.source_timestamp_ms) == bar.trading_date
        )
    except ValueError:
        return False


def _candidate_error(
    code: FindingCode, field: QualityField | None = None
) -> QualityFinding:
    return QualityFinding(
        code, QualitySeverity.ERROR, FindingLocation.CANDIDATE, field
    )


def _valid_lineage(lineage: PriceBarLineage) -> bool:
    return (
        lineage.provider is Provider.MASSIVE
        and type(lineage.record_index) is int
        and lineage.record_index >= 0
        and isinstance(lineage.ingested_at, datetime)
        and lineage.ingested_at.utcoffset() == timedelta(0)
        and all(
            isinstance(value, str) and bool(value.strip())
            for value in (
                lineage.run_id,
                lineage.request_id,
                lineage.raw_payload_id,
                lineage.binding_evidence_reference,
            )
        )
    )


def _lineage_findings(
    bar: PriceBar,
    context: PriceBarQualityContext,
) -> tuple[QualityFinding, ...]:
    if not isinstance(bar.lineage, PriceBarLineage) or not _valid_lineage(
        bar.lineage
    ):
        return (
            _candidate_error(
                FindingCode.INVALID_LINEAGE, QualityField.LINEAGE
            ),
        )
    return tuple(
        finding
        for finding in (
            _raw_finding(bar, context.payload),
            _binding_finding(bar, context.binding),
        )
        if finding is not None
    )


def _raw_finding(
    bar: PriceBar, payload: RawPayloadRef | None
) -> QualityFinding | None:
    location = FindingLocation.RAW_CAPTURE
    if payload is None:
        return QualityFinding(
            FindingCode.RAW_CONTEXT_MISSING, QualitySeverity.WARNING, location
        )
    if not _supported_payload(payload):
        return QualityFinding(
            FindingCode.RAW_CONTEXT_UNSUPPORTED,
            QualitySeverity.WARNING,
            location,
        )
    if not _matches_payload(bar, payload):
        return QualityFinding(
            FindingCode.RAW_LINEAGE_MISMATCH, QualitySeverity.ERROR, location
        )
    return None


def _supported_payload(payload: RawPayloadRef) -> bool:
    return (
        isinstance(payload, RawPayloadRef)
        and isinstance(payload.page, PageRequest)
        and isinstance(payload.sha256, str)
        and re.fullmatch(r"[0-9a-f]{64}", payload.sha256) is not None
        and type(payload.byte_count) is int
        and payload.byte_count >= 0
        and type(payload.attempt_ordinal) is int
        and payload.attempt_ordinal > 0
    )


def _matches_payload(bar: PriceBar, payload: RawPayloadRef) -> bool:
    lineage = bar.lineage
    return (
        payload.source is lineage.provider
        and payload.raw_payload_id == lineage.raw_payload_id
        and payload.run_id == lineage.run_id
        and payload.request_id == lineage.request_id
        and payload.retrieved_at == lineage.ingested_at
        and payload.page.dataset == "daily_bars"
        and payload.page.identifier == bar.source_symbol
    )


def _binding_finding(
    bar: PriceBar, binding: SecurityBinding | None
) -> QualityFinding | None:
    location = FindingLocation.SECURITY_BINDING
    if binding is None:
        return QualityFinding(
            FindingCode.BINDING_CONTEXT_MISSING,
            QualitySeverity.WARNING,
            location,
        )
    if not isinstance(
        binding, SecurityBinding
    ) or not is_qualified_binding_reference(binding.evidence_reference):
        return QualityFinding(
            FindingCode.BINDING_CONTEXT_UNSUPPORTED,
            QualitySeverity.WARNING,
            location,
        )
    if not _matches_binding(bar, binding):
        return QualityFinding(
            FindingCode.BINDING_MISMATCH, QualitySeverity.ERROR, location
        )
    return None


def _matches_binding(bar: PriceBar, binding: SecurityBinding) -> bool:
    return (
        type(bar.trading_date) is date
        and binding.applies_to(bar.source_symbol, bar.trading_date)
        and binding.security_id == bar.security_id
        and binding.currency == bar.currency
        and binding.evidence_reference
        == bar.lineage.binding_evidence_reference
    )


def _result(
    bar: PriceBar,
    findings: tuple[QualityFinding, ...],
    provenance: PriceBarProvenance = PriceBarProvenance.UNVERIFIED,
) -> QualityPitResult:
    status, reason = unverified_disposition(findings)
    reference = getattr(bar.lineage, "binding_evidence_reference", None)
    references = (
        (reference,)
        if isinstance(reference, str)
        and is_qualified_binding_reference(reference)
        else ()
    )
    result = QualityPitResult(
        bar,
        price_bar_revision(bar),
        findings,
        status,
        None,
        (reason,),
        references,
        PRICE_BAR_QUALITY_POLICY,
    )
    return _mark_evaluator_issued(result, provenance)
