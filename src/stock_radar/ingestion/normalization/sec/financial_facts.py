"""Normalize committed SEC Company Facts into issuer-level observations."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, DecimalException
from hashlib import sha256
import json
import re
from typing import cast

from stock_radar.ingestion.contracts.financial_fact import (
    ACCESSION_PATTERN,
    FISCAL_PERIOD_PATTERN,
    FORM_PATTERN,
    SOURCE_NAME_PATTERN,
    UNIT_PATTERN,
    FactPeriodKind,
    FinancialFact,
    FinancialFactLineage,
    is_issuer_cik,
)
from stock_radar.ingestion.contracts.financial_fact_results import (
    FinancialFactIssueCode,
    FinancialFactMappingIssue,
    FinancialFactNormalizationResult,
)
from stock_radar.ingestion.contracts.normalization_results import (
    InvalidNormalizationBatchError,
)
from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.contracts.raw_capture import (
    CommittedRawBatch,
    CommittedRawPayload,
    RawPayloadRef,
    RawRunStatus,
)
from stock_radar.ingestion.raw_capture.sqlite_store import SqliteRawStore


@dataclass(frozen=True, slots=True)
class _JsonNumber:
    token: str


@dataclass(frozen=True, slots=True)
class _UnitBranch:
    taxonomy: str
    concept: str
    unit: str
    indexes: tuple[int, int, int]
    records: tuple[object, ...]


@dataclass(frozen=True, slots=True)
class _SourceFact:
    value: Decimal
    period_start: date | None
    period_end: date
    fiscal_year: int | None
    fiscal_period: str | None
    source_frame: str | None
    form_type: str
    filing_date: date
    accession: str

    @property
    def period_kind(self) -> FactPeriodKind:
        return (
            FactPeriodKind.INSTANT
            if self.period_start is None
            else FactPeriodKind.DURATION
        )


class _MappingError(ValueError):
    def __init__(self, code: FinancialFactIssueCode, field_name: str) -> None:
        super().__init__(code.value)
        self.code = code
        self.field_name = field_name


def normalize_sec_financial_facts(
    store: SqliteRawStore,
    run_id: str,
    request_id: str,
) -> FinancialFactNormalizationResult:
    """Admit data only after Component 3 verifies its durable capture."""
    if type(store) is not SqliteRawStore:
        raise TypeError("production normalization requires a SqliteRawStore")
    batch = SqliteRawStore.load_complete_batch(store, run_id, request_id)
    return _normalize_batch(batch)


def normalize_sec_financial_facts_fixture(
    batch: CommittedRawBatch,
) -> FinancialFactNormalizationResult:
    """Map synthetic fixtures without establishing durable provenance."""
    return _normalize_batch(batch)


def _normalize_batch(
    batch: CommittedRawBatch,
) -> FinancialFactNormalizationResult:
    _validate_batch(batch)
    facts: list[FinancialFact] = []
    issues: list[FinancialFactMappingIssue] = []
    for payload in batch.payloads:
        for outcome in _map_payload(payload):
            if isinstance(outcome, FinancialFact):
                facts.append(outcome)
            else:
                issues.append(outcome)
    return FinancialFactNormalizationResult(tuple(facts), tuple(issues))


def _validate_batch(batch: CommittedRawBatch) -> None:
    if not isinstance(batch, CommittedRawBatch):
        raise InvalidNormalizationBatchError("committed raw batch is required")
    request, receipt = batch.request, batch.receipt
    if (
        request.provider is not Provider.SEC_EDGAR
        or request.scope is not Scope.FINANCIAL_FACTS
    ):
        raise InvalidNormalizationBatchError(
            "SEC financial facts are required"
        )
    if not _is_complete(batch):
        raise InvalidNormalizationBatchError("complete capture is required")
    if (receipt.source, receipt.run_id, receipt.request_id) != (
        request.provider,
        request.run_id,
        request.request_id,
    ):
        raise InvalidNormalizationBatchError("capture request lineage differs")
    _validate_payloads(batch)


def _is_complete(batch: CommittedRawBatch) -> bool:
    receipt = batch.receipt
    return (
        receipt.status is RawRunStatus.COMPLETE
        and receipt.traversal_complete is True
        and receipt.requested_window_verified is True
        and receipt.error_code is None
        and not receipt.pending
        and isinstance(batch.payloads, tuple)
        and 0
        < len(batch.payloads)
        == receipt.page_count
        <= receipt.attempt_count
    )


def _validate_payloads(batch: CommittedRawBatch) -> None:
    last_ordinal = 0
    issuers: set[str] = set()
    payload_ids: set[str] = set()
    for payload in batch.payloads:
        ref = payload.reference
        _validate_payload_ref(ref, batch)
        _verify_response(payload)
        if (
            not last_ordinal
            < ref.attempt_ordinal
            <= batch.receipt.attempt_count
        ):
            raise InvalidNormalizationBatchError("payload order differs")
        if ref.page.identifier in issuers or ref.raw_payload_id in payload_ids:
            raise InvalidNormalizationBatchError("repeated Company Facts page")
        issuers.add(ref.page.identifier)
        payload_ids.add(ref.raw_payload_id)
        last_ordinal = ref.attempt_ordinal


def _validate_payload_ref(
    ref: RawPayloadRef, batch: CommittedRawBatch
) -> None:
    receipt = batch.receipt
    identity = (ref.source, ref.run_id, ref.request_id)
    if identity != (receipt.source, receipt.run_id, receipt.request_id) or (
        ref.raw_payload_id not in receipt.raw_payload_ids
    ):
        raise InvalidNormalizationBatchError("payload lineage differs")
    cik = ref.page.identifier
    if ref.page.dataset != "companyfacts" or not is_issuer_cik(cik):
        raise InvalidNormalizationBatchError(
            "SEC Company Facts profile is required"
        )
    if not batch.request.symbols and cik not in batch.request.ciks:
        raise InvalidNormalizationBatchError(
            "payload issuer was not requested"
        )


def _verify_response(payload: CommittedRawPayload) -> None:
    ref, response = payload.reference, payload.response
    if not response.body_complete or not 200 <= response.status < 300:
        raise InvalidNormalizationBatchError("complete response is required")
    if (
        ref.byte_count != len(response.body)
        or ref.sha256 != sha256(response.body).hexdigest()
    ):
        raise InvalidNormalizationBatchError(
            "payload checksum or byte count differs"
        )


def _map_payload(
    payload: CommittedRawPayload,
    branch_identity: tuple[str, str, str] | None = None,
) -> Iterator[FinancialFact | FinancialFactMappingIssue]:
    ref = payload.reference
    try:
        facts = _read_facts(payload.response.body, ref.page.identifier)
    except _MappingError as error:
        yield FinancialFactMappingIssue(
            error.code, ref, field_name=error.field_name
        )
        return
    for branch in _iter_branches(facts, ref):
        if isinstance(branch, FinancialFactMappingIssue):
            yield branch
        elif branch_identity is None or branch_identity == (
            branch.taxonomy,
            branch.concept,
            branch.unit,
        ):
            yield from _map_branch(branch, ref)


def _read_facts(body: bytes, expected_cik: str) -> dict[str, object]:
    try:
        raw: object = json.loads(
            body,
            parse_int=_JsonNumber,
            parse_float=_JsonNumber,
            parse_constant=_JsonNumber,
            object_pairs_hook=_unique_fields,
        )
    except (ValueError, RecursionError):
        raise _MappingError(
            FinancialFactIssueCode.MALFORMED_PAYLOAD, "facts"
        ) from None
    if not isinstance(raw, dict):
        raise _MappingError(FinancialFactIssueCode.MALFORMED_PAYLOAD, "facts")
    if _normalize_cik(raw.get("cik")) != expected_cik:
        raise _MappingError(FinancialFactIssueCode.ISSUER_CIK_MISMATCH, "cik")
    facts = raw.get("facts")
    if not isinstance(facts, dict):
        raise _MappingError(FinancialFactIssueCode.MALFORMED_PAYLOAD, "facts")
    return cast(dict[str, object], facts)


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON field")
    return fields


def _normalize_cik(value: object) -> str | None:
    token = value.token if isinstance(value, _JsonNumber) else value
    if not isinstance(token, str) or not re.fullmatch(r"[0-9]{1,10}", token):
        return None
    cik = token.zfill(10)
    return cik if is_issuer_cik(cik) else None


def _malformed_branch(
    ref: RawPayloadRef,
    indexes: tuple[int, ...],
    field_name: str,
) -> FinancialFactMappingIssue:
    return FinancialFactMappingIssue(
        FinancialFactIssueCode.MALFORMED_BRANCH,
        ref,
        indexes,
        field_name=field_name,
    )


def _iter_branches(
    facts: dict[str, object],
    ref: RawPayloadRef,
) -> Iterator[_UnitBranch | FinancialFactMappingIssue]:
    for index, (taxonomy, concepts) in enumerate(facts.items()):
        if not SOURCE_NAME_PATTERN.fullmatch(taxonomy) or not isinstance(
            concepts, dict
        ):
            yield _malformed_branch(ref, (index,), "taxonomy")
            continue
        yield from _iter_concepts(taxonomy, index, concepts, ref)


def _iter_concepts(
    taxonomy: str,
    index: int,
    concepts: dict[str, object],
    ref: RawPayloadRef,
) -> Iterator[_UnitBranch | FinancialFactMappingIssue]:
    for position, (concept, fields) in enumerate(concepts.items()):
        path = (index, position)
        if not SOURCE_NAME_PATTERN.fullmatch(concept) or not isinstance(
            fields, dict
        ):
            yield _malformed_branch(ref, path, "concept")
            continue
        units = fields.get("units")
        if not isinstance(units, dict):
            yield _malformed_branch(ref, path, "units")
            continue
        yield from _iter_units(taxonomy, concept, path, units, ref)


def _iter_units(
    taxonomy: str,
    concept: str,
    path: tuple[int, int],
    units: dict[str, object],
    ref: RawPayloadRef,
) -> Iterator[_UnitBranch | FinancialFactMappingIssue]:
    for position, (unit, records) in enumerate(units.items()):
        indexes = (*path, position)
        if not UNIT_PATTERN.fullmatch(unit):
            yield FinancialFactMappingIssue(
                FinancialFactIssueCode.UNSUPPORTED_UNIT,
                ref,
                indexes,
                field_name="unit",
            )
        elif not isinstance(records, list):
            yield _malformed_branch(ref, indexes, "observations")
        else:
            yield _UnitBranch(taxonomy, concept, unit, indexes, tuple(records))


def _map_branch(
    branch: _UnitBranch,
    ref: RawPayloadRef,
) -> Iterator[FinancialFact | FinancialFactMappingIssue]:
    for index, record in enumerate(branch.records):
        try:
            fields = _parse_record(record)
        except _MappingError as error:
            yield FinancialFactMappingIssue(
                error.code,
                ref,
                branch.indexes,
                index,
                error.field_name,
            )
            continue
        lineage = _fact_lineage(branch, ref, index)
        yield _build_fact(ref.page.identifier, fields, lineage)


def _fact_lineage(
    branch: _UnitBranch,
    ref: RawPayloadRef,
    index: int,
) -> FinancialFactLineage:
    return FinancialFactLineage(
        ref.source,
        ref.run_id,
        ref.request_id,
        ref.raw_payload_id,
        ref.retrieved_at,
        branch.taxonomy,
        branch.concept,
        branch.unit,
        index,
    )


def _parse_record(value: object) -> _SourceFact:
    if not isinstance(value, dict):
        raise _MappingError(
            FinancialFactIssueCode.MALFORMED_RECORD, "observation"
        )
    record = cast(dict[str, object], value)
    start = _date_field(record, "start") if "start" in record else None
    end = _date_field(record, "end")
    if start is not None and start > end:
        raise _MappingError(FinancialFactIssueCode.INVALID_PERIOD, "start")
    return _SourceFact(
        _value(record.get("val")),
        start,
        end,
        _fiscal_year(record.get("fy")),
        _optional_label(record, "fp", FISCAL_PERIOD_PATTERN),
        _optional_label(record, "frame", SOURCE_NAME_PATTERN),
        _filing_text(record, "form", FORM_PATTERN),
        _date_field(record, "filed"),
        _filing_text(record, "accn", ACCESSION_PATTERN),
    )


def _value(value: object) -> Decimal:
    try:
        if isinstance(value, _JsonNumber):
            numeric = Decimal(value.token)
            if numeric.is_finite():
                return numeric
    except DecimalException:
        raise _MappingError(
            FinancialFactIssueCode.INVALID_NUMERIC_VALUE, "val"
        ) from None
    raise _MappingError(FinancialFactIssueCode.INVALID_NUMERIC_VALUE, "val")


def _date_field(record: dict[str, object], field_name: str) -> date:
    code = (
        FinancialFactIssueCode.INVALID_FILING_EVIDENCE
        if field_name == "filed"
        else FinancialFactIssueCode.INVALID_PERIOD
    )
    value = record.get(field_name)
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value
    ):
        raise _MappingError(code, field_name)
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise _MappingError(code, field_name) from None


def _fiscal_year(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, _JsonNumber) and re.fullmatch(
        r"[0-9]{1,4}", value.token
    ):
        year = int(value.token)
        if year > 0:
            return year
    raise _MappingError(FinancialFactIssueCode.INVALID_FISCAL_LABEL, "fy")


def _optional_label(
    record: dict[str, object],
    field_name: str,
    pattern: re.Pattern[str],
) -> str | None:
    value = record.get(field_name)
    if value is None:
        return None
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise _MappingError(
            FinancialFactIssueCode.INVALID_FISCAL_LABEL, field_name
        )
    return value


def _filing_text(
    record: dict[str, object],
    field_name: str,
    pattern: re.Pattern[str],
) -> str:
    value = record.get(field_name)
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise _MappingError(
            FinancialFactIssueCode.INVALID_FILING_EVIDENCE, field_name
        )
    return value


def _build_fact(
    issuer_cik: str,
    fields: _SourceFact,
    lineage: FinancialFactLineage,
) -> FinancialFact:
    key = _record_key(issuer_cik, fields, lineage)
    return FinancialFact(
        issuer_cik,
        lineage.taxonomy,
        lineage.concept,
        fields.value,
        lineage.original_unit,
        fields.period_start,
        fields.period_end,
        fields.period_kind,
        fields.fiscal_year,
        fields.fiscal_period,
        fields.source_frame,
        fields.form_type,
        fields.filing_date,
        fields.accession,
        key,
        _revision_fingerprint(key, fields),
        lineage,
    )


def _record_key(
    issuer_cik: str, fields: _SourceFact, lineage: FinancialFactLineage
) -> str:
    parts = (
        "sec/companyfacts/record/v1",
        issuer_cik,
        lineage.taxonomy,
        lineage.concept,
        lineage.original_unit,
        fields.period_kind.value,
        fields.period_start.isoformat() if fields.period_start else None,
        fields.period_end.isoformat(),
        fields.accession,
    )
    return "v1:" + _digest(parts)


def _revision_fingerprint(key: str, fields: _SourceFact) -> str:
    parts = (
        "sec/companyfacts/revision/v1",
        key,
        _decimal_identity(fields.value),
        fields.form_type,
        fields.filing_date.isoformat(),
        fields.fiscal_year,
        fields.fiscal_period,
        fields.source_frame,
    )
    return "v1:" + _digest(parts)


def _digest(parts: tuple[str | int | None, ...]) -> str:
    return sha256(
        json.dumps(parts, separators=(",", ":")).encode()
    ).hexdigest()


def _decimal_identity(value: Decimal) -> str:
    if value.is_zero():
        return "0"
    sign, digits, exponent = value.as_tuple()
    coefficient = "".join(map(str, digits))
    significant = coefficient.rstrip("0")
    return f"{sign}:{significant}:{int(exponent) + len(coefficient) - len(significant)}"
