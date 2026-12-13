"""Resolve approved identity assertions without fetching or PIT classification."""

from collections.abc import Iterator
from itertools import combinations
from datetime import date, timedelta

from stock_radar.ingestion.contracts.financial_fact import is_issuer_cik
from stock_radar.ingestion.contracts.price_bar import SecurityBinding
from stock_radar.ingestion.contracts.provider_types import Provider
from stock_radar.ingestion.contracts.security_master import (
    BindingResolution,
    IdentityEvidence,
    IdentityStatus,
    IssuerResolution,
    SecurityMaster,
    SymbolResolution,
)


def _validate_inputs(
    records: tuple[SecurityMaster, ...], effective_date: date
) -> None:
    if not isinstance(records, tuple) or any(
        not isinstance(record, SecurityMaster) for record in records
    ):
        raise TypeError("identity assertions require an immutable typed tuple")
    if type(effective_date) is not date:
        raise ValueError("identity resolution requires a calendar date")


def _possibly_applies(record: SecurityMaster, effective_date: date) -> bool:
    return (
        record.effective_from is None
        or record.effective_from <= effective_date
    ) and (
        record.effective_to is None or effective_date <= record.effective_to
    )


def _interval_status(
    record: SecurityMaster, evidence: IdentityEvidence
) -> IdentityStatus:
    first, last = record.effective_from, record.effective_to
    if (
        first is None
        or evidence.effective_from is None
        or (evidence.effective_to is None and not evidence.open_ended)
        or (last is None and not evidence.open_ended)
    ):
        return IdentityStatus.INSUFFICIENT_EFFECTIVE_DATE
    if first < evidence.effective_from or (
        evidence.effective_to is not None
        and last is not None
        and last > evidence.effective_to
    ):
        return IdentityStatus.INVALID_IDENTITY_EVIDENCE
    return IdentityStatus.RESOLVED


def _evidence_details(
    records: tuple[SecurityMaster, ...],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    evidence = tuple(
        (record.source_namespace, item)
        for record in records
        for item in _evidence_items(record)
    )
    references = tuple(
        sorted({item.evidence_reference for _, item in evidence})
    )
    identifiers = tuple(
        sorted({item.qualified_id(namespace) for namespace, item in evidence})
    )
    return references, identifiers


def _evidence_items(record: SecurityMaster) -> tuple[IdentityEvidence, ...]:
    if record.issuer_evidence is None:
        return (record.evidence,)
    return (record.evidence, record.issuer_evidence)


def _evidence_status(records: tuple[SecurityMaster, ...]) -> IdentityStatus:
    statuses = {
        _interval_status(record, evidence)
        for record in records
        for evidence in _evidence_items(record)
    }
    for status in (
        IdentityStatus.INVALID_IDENTITY_EVIDENCE,
        IdentityStatus.INSUFFICIENT_EFFECTIVE_DATE,
    ):
        if status in statuses:
            return status
    return IdentityStatus.RESOLVED


def _source_conflict(left: SecurityMaster, right: SecurityMaster) -> bool:
    if left.provider is not right.provider:
        return False
    if (
        left.source_symbol == right.source_symbol
        and left.security_id != right.security_id
    ):
        return True
    if left.source_namespace != right.source_namespace:
        return False
    return left.security_id != right.security_id or (
        left.source_symbol != right.source_symbol
        and left.evidence.assertion_version == right.evidence.assertion_version
    )


def _source_conflict_records(
    candidates: tuple[SecurityMaster, ...],
    active: tuple[SecurityMaster, ...],
) -> tuple[SecurityMaster, ...]:
    return tuple(
        record
        for candidate in candidates
        for other in active
        if _source_conflict(candidate, other)
        for record in (candidate, other)
    )


def _issuer_conflicts(
    security_ids: set[str],
    records: tuple[SecurityMaster, ...],
) -> Iterator[tuple[SecurityMaster, SecurityMaster]]:
    linked = tuple(
        record
        for record in records
        if record.security_id in security_ids and record.issuer_cik is not None
    )
    for left, right in combinations(linked, 2):
        if (
            left.security_id == right.security_id
            and left.issuer_cik != right.issuer_cik
        ):
            yield left, right


def _conflicting_records(
    candidates: tuple[SecurityMaster, ...],
    active: tuple[SecurityMaster, ...],
) -> tuple[SecurityMaster, ...]:
    security_ids = {record.security_id for record in candidates}
    issuer_conflicts = tuple(
        record
        for pair in _issuer_conflicts(security_ids, active)
        for record in pair
    )
    return _source_conflict_records(candidates, active) + issuer_conflicts


def _symbol_conflict(matches: tuple[SecurityMaster, ...]) -> bool:
    return len({record.security_id for record in matches}) > 1 or any(
        len({value for value in values if value is not None}) > 1
        for values in (
            (record.exchange for record in matches),
            (record.currency for record in matches),
            (record.issuer_cik for record in matches),
        )
    )


def _symbol_status(matches: tuple[SecurityMaster, ...]) -> IdentityStatus:
    if not matches:
        return IdentityStatus.MISSING_BINDING
    if _symbol_conflict(matches):
        return IdentityStatus.CONFLICTING_EVIDENCE
    status = _evidence_status(matches)
    if status is not IdentityStatus.RESOLVED:
        return status
    if len(matches) != 1:
        return IdentityStatus.AMBIGUOUS_BINDING
    return IdentityStatus.RESOLVED


def resolve_provider_symbol(
    records: tuple[SecurityMaster, ...],
    provider: Provider,
    source_symbol: str,
    trading_date: date,
) -> SymbolResolution:
    """Resolve an exact symbol on a date and preserve competing evidence."""
    _validate_inputs(records, trading_date)
    active = tuple(
        record for record in records if _possibly_applies(record, trading_date)
    )
    matches = tuple(
        dict.fromkeys(
            record
            for record in active
            if record.provider is provider
            and record.source_symbol == source_symbol
        )
    )
    conflicts = _conflicting_records(matches, active)
    if conflicts:
        refs, evidence_ids = _evidence_details(conflicts)
        return SymbolResolution(
            IdentityStatus.CONFLICTING_EVIDENCE, None, refs, evidence_ids
        )
    return _resolve_symbol_matches(matches)


def _resolve_symbol_matches(
    matches: tuple[SecurityMaster, ...]
) -> SymbolResolution:
    refs, evidence_ids = _evidence_details(matches)
    status = _symbol_status(matches)
    return SymbolResolution(
        status,
        matches[0] if status is IdentityStatus.RESOLVED else None,
        refs,
        evidence_ids,
    )


def project_security_binding(
    records: tuple[SecurityMaster, ...],
    source_symbol: str,
    trading_date: date,
) -> BindingResolution:
    """Project one sufficiently evidenced Massive assignment into PriceBar input."""
    result = resolve_provider_symbol(
        records, Provider.MASSIVE, source_symbol, trading_date
    )
    record = result.assignment
    if record is None:
        return BindingResolution(
            result.status,
            None,
            result.evidence_references,
            result.evidence_ids,
        )
    binding = _as_binding(record, records, trading_date)
    status = (
        IdentityStatus.RESOLVED
        if binding is not None
        else IdentityStatus.MISSING_REQUIRED_METADATA
    )
    return BindingResolution(
        status, binding, result.evidence_references, result.evidence_ids
    )


def _as_binding(
    record: SecurityMaster,
    records: tuple[SecurityMaster, ...],
    trading_date: date,
) -> SecurityBinding | None:
    if (
        record.exchange is None
        or record.currency is None
        or record.effective_from is None
    ):
        return None
    first, last = _unambiguous_bounds(
        record, records, trading_date, record.effective_from
    )
    return SecurityBinding(
        record.source_symbol,
        record.security_id,
        record.exchange,
        record.currency,
        first,
        last,
        record.evidence.qualified_id(record.source_namespace),
    )


def _unambiguous_bounds(
    assignment: SecurityMaster,
    records: tuple[SecurityMaster, ...],
    trading_date: date,
    first: date,
) -> tuple[date, date | None]:
    """Keep a projected binding clear of competing claims on adjacent dates."""
    last = assignment.effective_to
    for other_first, other_last in _competing_intervals(assignment, records):
        if other_last is not None and other_last < trading_date:
            first = max(first, other_last + timedelta(days=1))
        if other_first is not None and other_first > trading_date:
            before = other_first - timedelta(days=1)
            last = before if last is None else min(last, before)
    return first, last


def _competing_intervals(
    assignment: SecurityMaster,
    records: tuple[SecurityMaster, ...],
) -> Iterator[tuple[date | None, date | None]]:
    for record in records:
        if _source_conflict(assignment, record) or (
            record.provider is assignment.provider
            and record.source_symbol == assignment.source_symbol
        ):
            yield record.effective_from, record.effective_to
    for left, right in _issuer_conflicts({assignment.security_id}, records):
        first = max(
            left.effective_from or date.min, right.effective_from or date.min
        )
        last = min(
            left.effective_to or date.max, right.effective_to or date.max
        )
        if first <= last:
            yield first, last


def _issuer_candidates(
    active: tuple[SecurityMaster, ...],
    issuer_cik: str,
) -> tuple[SecurityMaster, ...]:
    targets = tuple(
        record for record in active if record.issuer_cik == issuer_cik
    )
    security_ids = {record.security_id for record in targets}
    symbols = {(record.provider, record.source_symbol) for record in targets}
    return tuple(
        record
        for record in active
        if (
            record.security_id in security_ids
            and record.issuer_cik is not None
        )
        or (record.provider, record.source_symbol) in symbols
    )


def _issuer_status(
    matches: tuple[SecurityMaster, ...],
) -> IdentityStatus:
    if not matches:
        return IdentityStatus.MISSING_BINDING
    symbols = {(record.provider, record.source_symbol) for record in matches}
    if any(
        _symbol_conflict(
            tuple(
                record
                for record in matches
                if (record.provider, record.source_symbol) == symbol
            )
        )
        for symbol in symbols
    ):
        return IdentityStatus.CONFLICTING_EVIDENCE
    return _evidence_status(matches)


def lookup_issuer_securities(
    records: tuple[SecurityMaster, ...],
    issuer_cik: str,
    effective_date: date,
) -> IssuerResolution:
    """Return all evidenced securities for a CIK on the given effective date."""
    _validate_inputs(records, effective_date)
    if not is_issuer_cik(issuer_cik):
        return IssuerResolution(IdentityStatus.INVALID_IDENTITY_EVIDENCE)
    active = tuple(
        record
        for record in records
        if _possibly_applies(record, effective_date)
    )
    matches = _issuer_candidates(active, issuer_cik)
    conflicts = _conflicting_records(matches, active)
    if conflicts:
        refs, evidence_ids = _evidence_details(conflicts)
        return IssuerResolution(
            IdentityStatus.CONFLICTING_EVIDENCE, (), refs, evidence_ids
        )
    return _resolve_issuer_matches(matches)


def _resolve_issuer_matches(
    matches: tuple[SecurityMaster, ...],
) -> IssuerResolution:
    status = _issuer_status(matches)
    refs, evidence_ids = _evidence_details(matches)
    ids = (
        tuple(sorted({record.security_id for record in matches}))
        if status is IdentityStatus.RESOLVED
        else ()
    )
    return IssuerResolution(status, ids, refs, evidence_ids)
