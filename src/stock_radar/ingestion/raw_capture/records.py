"""Encode acquisition evidence as stable SQLite rows."""

from dataclasses import asdict, replace
from datetime import date, datetime
from hashlib import sha256
import json
from typing import NamedTuple

from stock_radar.ingestion.contracts.acquisition_results import (
    AcquisitionResult,
    AttemptEvidence,
    PageInspection,
)
from stock_radar.ingestion.contracts.http_requests import PageRequest
from stock_radar.ingestion.contracts.filing_record import SecPrimaryDocument
from stock_radar.ingestion.contracts.ingestion_requests import IngestionRequest
from stock_radar.ingestion.contracts.massive_reference import (
    DatedTickerReference,
    parse_reference_date,
)
from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.contracts.raw_capture import RawRunStatus
from stock_radar.ingestion.raw_capture.metadata import (
    safe_page,
    safe_response_headers,
)


class RunRow(NamedTuple):
    run_id: str
    request_id: str
    source: str
    request_hash: str
    request_json: str
    attempt_count: int
    page_count: int
    status: str
    traversal_complete: bool
    window_verified: bool
    error_code: str | None
    pending_json: str


class AttemptRow(NamedTuple):
    run_id: str
    request_id: str
    ordinal: int
    attempt_number: int
    page_json: str
    retrieved_at: str
    inspection_json: str | None
    response_received: int


class PayloadRow(NamedTuple):
    raw_payload_id: str
    run_id: str
    request_id: str
    ordinal: int
    http_status: int
    headers_json: str
    body_complete: bool
    sha256: str
    byte_count: int
    body: bytes

    def __repr__(self) -> str:
        return f"PayloadRow(raw_payload_id={self.raw_payload_id!r})"


def _encode_date(value: object) -> str:
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError("unsupported raw evidence value")


def _json(value: object) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), default=_encode_date
    )


def payload_id(run_id: str, request_id: str, ordinal: int) -> str:
    return sha256(_json((run_id, request_id, ordinal)).encode()).hexdigest()


def request_digest(request_json: str) -> str:
    return sha256(("v1:" + request_json).encode()).hexdigest()


def _encode_request(request: IngestionRequest) -> str:
    fields = asdict(request)
    if request.primary_document is None:
        del fields["primary_document"]
    if request.ticker_reference is None:
        del fields["ticker_reference"]
    return _json(fields)


def encode_run(result: AcquisitionResult) -> RunRow:
    request = result.request
    request_json = _encode_request(request)
    status, reason = _run_outcome(result)
    return RunRow(
        request.run_id,
        request.request_id,
        request.provider.value,
        request_digest(request_json),
        request_json,
        result.attempt_count,
        result.page_count,
        status.value,
        result.traversal_complete,
        result.requested_window_verified,
        reason,
        _json(tuple(asdict(safe_page(page)) for page in result.pending)),
    )


def _run_outcome(result: AcquisitionResult) -> tuple[RawRunStatus, str | None]:
    if result.error is not None:
        return RawRunStatus.FAILED, result.error.value
    if result.complete:
        return RawRunStatus.COMPLETE, None
    reason = "window_unverified" if result.traversal_complete else "incomplete"
    return RawRunStatus.INCOMPLETE, reason


def encode_attempt(
    run: RunRow,
    ordinal: int,
    attempt: AttemptEvidence,
    inspection: PageInspection | None,
    continuation_ordinals: tuple[int, ...],
) -> AttemptRow:
    return AttemptRow(
        run.run_id,
        run.request_id,
        ordinal,
        attempt.attempt_number,
        _json(asdict(safe_page(attempt.page))),
        attempt.retrieved_at.isoformat(),
        (
            _encode_inspection(inspection, continuation_ordinals)
            if inspection is not None
            else None
        ),
        int(attempt.response is not None),
    )


def _encode_inspection(
    inspection: PageInspection,
    continuation_ordinals: tuple[int, ...],
) -> str:
    continuations = tuple(safe_page(page) for page in inspection.continuations)
    record = asdict(replace(inspection, continuations=continuations))
    if continuation_ordinals:
        record["continuation_attempt_ordinals"] = continuation_ordinals
    return _json(record)


def encode_payload(
    run: RunRow,
    ordinal: int,
    attempt: AttemptEvidence,
) -> PayloadRow | None:
    response = attempt.response
    if response is None:
        return None
    return PayloadRow(
        payload_id(run.run_id, run.request_id, ordinal),
        run.run_id,
        run.request_id,
        ordinal,
        response.status,
        _json(safe_response_headers(response.headers)),
        response.body_complete,
        sha256(response.body).hexdigest(),
        len(response.body),
        response.body,
    )


def decode_request(request_json: str) -> IngestionRequest:
    record = json.loads(request_json)
    target = record.get("primary_document")
    return IngestionRequest(
        record["run_id"],
        record["request_id"],
        Provider(record["provider"]),
        Scope(record["scope"]),
        date.fromisoformat(record["start_date"]),
        date.fromisoformat(record["end_date"]),
        datetime.fromisoformat(record["cutoff"]),
        tuple(record["symbols"]),
        tuple(record["ciks"]),
        SecPrimaryDocument(**target) if target is not None else None,
        _decode_reference(record.get("ticker_reference")),
    )


def _decode_reference(
    fields: dict[str, str | None] | None
) -> DatedTickerReference | None:
    if fields is None:
        return None
    symbol, authorization_id = fields["symbol"], fields["authorization_id"]
    if not isinstance(symbol, str) or not isinstance(authorization_id, str):
        raise ValueError("invalid stored ticker reference identity")
    return DatedTickerReference(
        symbol,
        parse_reference_date(fields["requested_date"]),
        authorization_id,
        fields["expected_mic"],
        fields["expected_currency"],
        fields["expected_security_type"],
        fields["expected_cik"],
    )


def decode_page(record: dict[str, str | int | None]) -> PageRequest:
    filing_from = record["filing_from"]
    filing_to = record["filing_to"]
    expected_count = record["expected_count"]
    original_url = record["original_url"]
    return PageRequest(
        str(record["dataset"]),
        str(record["identifier"]),
        str(record["url"]),
        expected_count if isinstance(expected_count, int) else None,
        original_url if isinstance(original_url, str) else None,
        (
            date.fromisoformat(filing_from)
            if isinstance(filing_from, str)
            else None
        ),
        date.fromisoformat(filing_to) if isinstance(filing_to, str) else None,
    )
