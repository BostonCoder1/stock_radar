"""Immutable references to committed acquisition evidence."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

from stock_radar.ingestion.contracts.http_requests import PageRequest
from stock_radar.ingestion.contracts.http_responses import HttpResponse
from stock_radar.ingestion.contracts.ingestion_requests import IngestionRequest
from stock_radar.ingestion.contracts.provider_types import Provider


class RawRunStatus(str, Enum):
    COMPLETE = "complete"
    INCOMPLETE = "incomplete"
    FAILED = "failed"


class RawCaptureError(RuntimeError):
    """Raw evidence could not be captured or handed off safely."""


class InvalidCaptureError(RawCaptureError):
    """The acquisition handoff violates its evidence contract."""


class ReplayConflictError(RawCaptureError):
    """The run and request IDs already refer to different evidence."""


class RawStorageError(RawCaptureError):
    """SQLite could not complete the operation."""


class RawIntegrityError(RawCaptureError):
    """Stored evidence failed an integrity check."""


class RawBatchUnavailableError(RawCaptureError):
    """A complete committed batch does not exist for the request."""


@dataclass(frozen=True)
class RawPayloadRef:
    raw_payload_id: str
    sha256: str
    byte_count: int
    source: Provider
    run_id: str
    request_id: str
    attempt_ordinal: int
    page: PageRequest = field(repr=False)
    retrieved_at: datetime


@dataclass(frozen=True)
class RawRunReceipt:
    run_id: str
    request_id: str
    source: Provider
    request_hash: str
    attempt_count: int
    page_count: int
    status: RawRunStatus
    committed_at: datetime
    traversal_complete: bool
    requested_window_verified: bool
    error_code: str | None
    pending: tuple[PageRequest, ...] = field(repr=False)
    raw_payload_ids: tuple[str, ...]


@dataclass(frozen=True)
class CommittedRawPayload:
    reference: RawPayloadRef
    response: HttpResponse


@dataclass(frozen=True)
class CommittedRawBatch:
    request: IngestionRequest
    receipt: RawRunReceipt
    payloads: tuple[CommittedRawPayload, ...]
