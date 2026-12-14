"""Bounded HTTP retry execution and attempt evidence."""

from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parsedate_to_datetime
from math import isfinite
from stock_radar.ingestion.contracts.errors import (
    AcquisitionError,
    FailureCode,
)
from stock_radar.ingestion.contracts.acquisition_policy import (
    AcquisitionPolicy,
)
from stock_radar.ingestion.contracts.acquisition_results import AttemptEvidence
from stock_radar.ingestion.contracts.http_requests import HttpRequest
from stock_radar.ingestion.contracts.http_responses import HttpResponse
from stock_radar.ingestion.acquisition.rate_limiting import Clock, RateLimiter
from stock_radar.ingestion.transport.http_transport import (
    Transport,
    TransportError,
)


@dataclass
class RetryingClient:
    """Retain response evidence before making retry or envelope decisions."""

    transport: Transport
    clock: Clock
    limiter: RateLimiter
    policy: AcquisitionPolicy
    requests_per_minute: int
    max_attempts: int
    attempts: list[AttemptEvidence] = field(default_factory=list)

    def fetch(self, request: HttpRequest) -> HttpResponse:
        for attempt_number in range(1, self.max_attempts + 1):
            self.limiter.wait(self.requests_per_minute)
            response = self._send_and_record_attempt(request, attempt_number)
            if response is not None and 200 <= response.status < 300:
                return response
            if response is not None and not _is_retryable_http_status(
                response.status
            ):
                raise AcquisitionError(FailureCode.HTTP_ERROR)
            if attempt_number == self.max_attempts:
                raise AcquisitionError(FailureCode.RETRIES_EXHAUSTED)
            delay = retry_delay(
                response, attempt_number, self.policy, self.clock.now()
            )
            self.clock.sleep(delay)
        raise AcquisitionError(FailureCode.RETRIES_EXHAUSTED)

    def _send_and_record_attempt(
        self, request: HttpRequest, attempt_number: int
    ) -> HttpResponse | None:
        try:
            response = self.transport.send(
                request, self.policy.timeout_seconds
            )
        except TransportError:
            response = None
        self.attempts.append(
            AttemptEvidence(
                request.page,
                attempt_number,
                self.clock.now(),
                response,
            )
        )
        return response


def _is_retryable_http_status(status: int) -> bool:
    return status in (429, 500, 502, 503, 504)


def retry_delay(
    response: HttpResponse | None,
    attempt_number: int,
    policy: AcquisitionPolicy,
    now: datetime,
) -> float:
    """Honor Retry-After without sleeping beyond the configured budget."""
    backoff = policy.initial_backoff_seconds
    for _ in range(min(attempt_number - 1, 1024)):
        backoff = min(backoff * 2, policy.max_retry_delay_seconds)
    retry_after = response.header("retry-after") if response else None
    delay = max(backoff, _retry_after_seconds(retry_after, now))
    if delay > policy.max_retry_delay_seconds:
        raise AcquisitionError(FailureCode.RETRY_DELAY)
    return delay


def _retry_after_seconds(value: str | None, now: datetime) -> float:
    if value is None:
        return 0.0
    if value.isascii() and value.isdecimal():
        seconds = float(value)
        if isfinite(seconds):
            return seconds
        raise AcquisitionError(FailureCode.RETRY_DELAY)
    try:
        timestamp = parsedate_to_datetime(value)
        return max(0.0, (timestamp - now).total_seconds())
    except (ValueError, TypeError, OverflowError):
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE) from None
