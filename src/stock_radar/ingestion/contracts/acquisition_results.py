"""Immutable attempt evidence, page observations and acquisition results."""

from dataclasses import dataclass
from datetime import date, datetime
from stock_radar.ingestion.contracts.errors import FailureCode
from stock_radar.ingestion.contracts.ingestion_requests import IngestionRequest
from stock_radar.ingestion.contracts.http_requests import PageRequest
from stock_radar.ingestion.contracts.http_responses import HttpResponse


@dataclass(frozen=True)
class AttemptEvidence:
    """Every received response, including failures and retry attempts."""

    page: PageRequest
    attempt_number: int
    retrieved_at: datetime
    response: HttpResponse | None


@dataclass(frozen=True)
class PageInspection:
    """Envelope observations only; no canonical records or PIT conclusions."""

    continuations: tuple[PageRequest, ...]
    record_count: int
    observed_start: date | None = None
    observed_end: date | None = None
    requested_window_verified: bool = True


@dataclass(frozen=True)
class PageReceipt:
    """Validated page linked to its original response by attempt index."""

    attempt_index: int
    inspection: PageInspection


@dataclass(frozen=True)
class AcquisitionResult:
    """In-memory handoff for raw capture; failures retain all received bytes."""

    request: IngestionRequest
    attempts: tuple[AttemptEvidence, ...]
    pages: tuple[PageReceipt, ...]
    pending: tuple[PageRequest, ...]
    error: FailureCode | None

    @property
    def complete(self) -> bool:
        """Require both validated traversal and provider coverage evidence."""
        return self.traversal_complete and self.requested_window_verified

    @property
    def traversal_complete(self) -> bool:
        """All planned pages were received and validated."""
        return self.error is None and not self.pending

    @property
    def requested_window_verified(self) -> bool:
        """Coverage cannot be inferred from a short or sparse response."""
        return (
            self.traversal_complete
            and bool(self.pages)
            and all(
                page.inspection.requested_window_verified
                for page in self.pages
            )
        )

    @property
    def page_count(self) -> int:
        return len(self.pages)

    @property
    def attempt_count(self) -> int:
        return len(self.attempts)
