"""Normalize the committed Massive unadjusted daily-bars profile."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, DecimalException
from hashlib import sha256
import json
from typing import cast

from stock_radar.ingestion.contracts.ingestion_requests import IngestionRequest
from stock_radar.ingestion.contracts.normalization_results import (
    InvalidNormalizationBatchError,
    PriceBarIssueCode,
    PriceBarMappingIssue,
    PriceBarNormalizationResult,
)
from stock_radar.ingestion.contracts.price_bar import (
    MAX_TIMESTAMP_MS,
    MIN_TIMESTAMP_MS,
    PriceBar,
    PriceBarLineage,
    SecurityBinding,
    utc_trading_date,
)
from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.contracts.raw_capture import (
    CommittedRawBatch,
    CommittedRawPayload,
    RawPayloadRef,
    RawRunStatus,
)
from stock_radar.ingestion.raw_capture.sqlite_store import SqliteRawStore

_OHLCV_FIELDS = ("o", "h", "l", "c", "v")


@dataclass(frozen=True, slots=True)
class _JsonNumber:
    """Keep a numeric token distinct from a quoted JSON string."""

    token: str


class _MappingError(ValueError):
    def __init__(
        self, code: PriceBarIssueCode, field_name: str | None = None
    ) -> None:
        super().__init__(code.value)
        self.code = code
        self.field_name = field_name


def normalize_massive_price_bars(
    store: SqliteRawStore,
    run_id: str,
    request_id: str,
    bindings: tuple[SecurityBinding, ...],
) -> PriceBarNormalizationResult:
    """Map a run only after Component 3 verifies its durable capture."""
    if type(store) is not SqliteRawStore:
        raise TypeError("production normalization requires a SqliteRawStore")
    batch = SqliteRawStore.load_complete_batch(store, run_id, request_id)
    return _normalize_batch(batch, bindings)


def normalize_massive_price_bars_fixture(
    batch: CommittedRawBatch,
    bindings: tuple[SecurityBinding, ...],
) -> PriceBarNormalizationResult:
    """Map synthetic batch fixtures without establishing durable provenance."""
    return _normalize_batch(batch, bindings)


def _normalize_batch(
    batch: CommittedRawBatch,
    bindings: tuple[SecurityBinding, ...],
) -> PriceBarNormalizationResult:
    """Map admitted price candidates and report unmappable evidence."""
    _validate_batch(batch)
    if not isinstance(bindings, tuple) or any(
        not isinstance(binding, SecurityBinding) for binding in bindings
    ):
        raise TypeError("security bindings require an immutable typed tuple")
    bars: list[PriceBar] = []
    issues: list[PriceBarMappingIssue] = []
    for payload in batch.payloads:
        for outcome in _map_payload(payload, batch.request, bindings):
            if isinstance(outcome, PriceBar):
                bars.append(outcome)
            else:
                issues.append(outcome)
    return PriceBarNormalizationResult(tuple(bars), tuple(issues))


def _validate_batch(batch: CommittedRawBatch) -> None:
    if not isinstance(batch, CommittedRawBatch):
        raise InvalidNormalizationBatchError("committed raw batch is required")
    request, receipt = batch.request, batch.receipt
    if (
        request.provider is not Provider.MASSIVE
        or request.scope is not Scope.MARKET_PRICES
    ):
        raise InvalidNormalizationBatchError(
            "Massive market prices are required"
        )
    if not _is_complete_batch(batch):
        raise InvalidNormalizationBatchError("complete capture is required")
    if (receipt.source, receipt.run_id, receipt.request_id) != (
        request.provider,
        request.run_id,
        request.request_id,
    ):
        raise InvalidNormalizationBatchError("capture request lineage differs")
    _validate_payloads(batch)


def _validate_payloads(batch: CommittedRawBatch) -> None:
    last_ordinal = 0
    seen_ids: set[str] = set()
    for payload in batch.payloads:
        _validate_payload(payload, batch, last_ordinal)
        _verify_response(payload)
        reference = payload.reference
        if reference.raw_payload_id in seen_ids:
            raise InvalidNormalizationBatchError("repeated payload identity")
        seen_ids.add(reference.raw_payload_id)
        last_ordinal = reference.attempt_ordinal


def _is_complete_batch(batch: CommittedRawBatch) -> bool:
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


def _validate_payload(
    payload: CommittedRawPayload,
    batch: CommittedRawBatch,
    last_ordinal: int,
) -> None:
    ref = payload.reference
    receipt = batch.receipt
    if (ref.source, ref.run_id, ref.request_id) != (
        receipt.source,
        receipt.run_id,
        receipt.request_id,
    ) or ref.raw_payload_id not in receipt.raw_payload_ids:
        raise InvalidNormalizationBatchError("payload lineage differs")
    if (
        ref.page.dataset != "daily_bars"
        or ref.page.identifier not in batch.request.symbols
    ):
        raise InvalidNormalizationBatchError(
            "Massive daily-bars profile is required"
        )
    if not last_ordinal < ref.attempt_ordinal <= receipt.attempt_count:
        raise InvalidNormalizationBatchError("payload order differs")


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
    request: IngestionRequest,
    bindings: tuple[SecurityBinding, ...],
) -> Iterator[PriceBar | PriceBarMappingIssue]:
    ref = payload.reference
    try:
        records = _read_records(payload.response.body, ref.page.identifier)
    except _MappingError as error:
        yield PriceBarMappingIssue(
            error.code, ref, field_name=error.field_name
        )
        return
    for index, record in enumerate(records):
        try:
            yield _map_record(record, ref, index, request, bindings)
        except _MappingError as error:
            yield PriceBarMappingIssue(
                error.code, ref, index, error.field_name
            )


def _read_records(body: bytes, symbol: str) -> list[object]:
    envelope = _decode_envelope(body)
    _check_profile_fields(envelope, symbol)
    declared = envelope.get("resultsCount")
    if "results" not in envelope:
        if _matches_count(declared, 0) and envelope.get("status") == "OK":
            return []
        raise _MappingError(PriceBarIssueCode.MALFORMED_PAGE, "results")
    records = envelope["results"]
    if not isinstance(records, list):
        raise _MappingError(PriceBarIssueCode.MALFORMED_PAGE, "results")
    if "resultsCount" in envelope and not _matches_count(
        declared, len(records)
    ):
        raise _MappingError(PriceBarIssueCode.MALFORMED_PAGE, "resultsCount")
    return records


def _matches_count(value: object, count: int) -> bool:
    return _finite_decimal(value) == count


def _decode_envelope(body: bytes) -> dict[str, object]:
    try:
        envelope: object = json.loads(
            body,
            parse_int=_JsonNumber,
            parse_float=_JsonNumber,
            parse_constant=_JsonNumber,
            object_pairs_hook=_unique_fields,
        )
    except (ValueError, RecursionError):
        raise _MappingError(PriceBarIssueCode.MALFORMED_PAGE) from None
    if not isinstance(envelope, dict):
        raise _MappingError(PriceBarIssueCode.MALFORMED_PAGE)
    if envelope.get("status") not in (None, "OK", "DELAYED") or (
        "error" in envelope or "message" in envelope
    ):
        raise _MappingError(PriceBarIssueCode.MALFORMED_PAGE)
    return cast(dict[str, object], envelope)


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON field")
    return fields


def _check_profile_fields(record: dict[str, object], symbol: str) -> None:
    if record.get("ticker", symbol) != symbol:
        raise _MappingError(PriceBarIssueCode.SOURCE_SYMBOL_MISMATCH, "ticker")
    if record.get("adjusted", False) is not False:
        raise _MappingError(PriceBarIssueCode.ADJUSTMENT_MISMATCH, "adjusted")


def _map_record(
    value: object,
    ref: RawPayloadRef,
    index: int,
    request: IngestionRequest,
    bindings: tuple[SecurityBinding, ...],
) -> PriceBar:
    if not isinstance(value, dict):
        raise _MappingError(PriceBarIssueCode.MALFORMED_RECORD)
    record = cast(dict[str, object], value)
    _check_profile_fields(record, ref.page.identifier)
    timestamp = _timestamp(record.get("t"))
    trading_date = utc_trading_date(timestamp)
    if not request.start_date <= trading_date <= request.end_date:
        raise _MappingError(PriceBarIssueCode.OUTSIDE_REQUEST_WINDOW, "t")
    values = tuple(_number(record.get(key), key) for key in _OHLCV_FIELDS)
    binding = _resolve_binding(ref.page.identifier, trading_date, bindings)
    lineage = PriceBarLineage(
        ref.source,
        ref.run_id,
        ref.request_id,
        ref.raw_payload_id,
        index,
        ref.retrieved_at,
        binding.evidence_reference,
    )
    return _build_bar(binding, trading_date, timestamp, values, lineage)


def _timestamp(value: object) -> int:
    numeric = _finite_decimal(value)
    if (
        numeric is None
        or not MIN_TIMESTAMP_MS <= numeric <= MAX_TIMESTAMP_MS
        or numeric != numeric.to_integral_value()
    ):
        raise _MappingError(PriceBarIssueCode.INVALID_TIMESTAMP, "t")
    return int(numeric)


def _number(value: object, field_name: str) -> Decimal:
    numeric = _finite_decimal(value)
    if numeric is None:
        raise _MappingError(
            PriceBarIssueCode.INVALID_NUMERIC_FIELD, field_name
        )
    return numeric


def _finite_decimal(value: object) -> Decimal | None:
    if not isinstance(value, _JsonNumber):
        return None
    try:
        numeric = Decimal(value.token)
    except DecimalException:
        return None
    return numeric if numeric.is_finite() else None


def _resolve_binding(
    symbol: str,
    trading_date: date,
    bindings: tuple[SecurityBinding, ...],
) -> SecurityBinding:
    matches = tuple(
        binding
        for binding in bindings
        if binding.applies_to(symbol, trading_date)
    )
    if not matches:
        raise _MappingError(PriceBarIssueCode.MISSING_SECURITY_BINDING)
    if len(matches) != 1:
        raise _MappingError(PriceBarIssueCode.AMBIGUOUS_SECURITY_BINDING)
    return matches[0]


def _build_bar(
    binding: SecurityBinding,
    trading_date: date,
    timestamp: int,
    values: tuple[Decimal, ...],
    lineage: PriceBarLineage,
) -> PriceBar:
    open_price, high, low, close, volume = values
    return PriceBar(
        binding.security_id,
        binding.source_symbol,
        trading_date,
        timestamp,
        open_price,
        high,
        low,
        close,
        volume,
        binding.currency,
        _record_key(binding.security_id, trading_date),
        _revision_fingerprint(timestamp, values),
        lineage,
    )


def _record_key(security_id: str, trading_date: date) -> str:
    parts = (
        "massive/daily/unadjusted/key/v1",
        security_id,
        trading_date.isoformat(),
    )
    return "v1:" + _digest(parts)


def _revision_fingerprint(timestamp: int, values: tuple[Decimal, ...]) -> str:
    return _digest(
        (
            "massive/ohlcv/revision/v1",
            timestamp,
            *map(_decimal_identity, values),
        )
    )


def _digest(parts: tuple[str | int, ...]) -> str:
    return sha256(
        json.dumps(parts, separators=(",", ":")).encode()
    ).hexdigest()


def _decimal_identity(value: Decimal) -> str:
    """Encode equal decimals identically without context rounding."""
    if value.is_zero():
        return "0"
    sign, digits, exponent = value.as_tuple()
    coefficient = "".join(map(str, digits))
    significant = coefficient.rstrip("0")
    return f"{sign}:{significant}:{int(exponent) + len(coefficient) - len(significant)}"
