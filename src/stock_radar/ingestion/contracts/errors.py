"""Typed ingestion policy and acquisition failures."""

from enum import Enum


class PolicyError(ValueError):
    """Invalid request or configuration; acquisition must not proceed."""


class FailureCode(str, Enum):
    """Stable failures suitable for a future ingestion-run ledger."""

    HTTP_ERROR = "http_error"
    RETRIES_EXHAUSTED = "retries_exhausted"
    MALFORMED_RESPONSE = "malformed_response"
    INCOMPLETE = "incomplete"
    PAGINATION_ERROR = "pagination_error"
    PAGE_LIMIT = "page_limit"
    RETRY_DELAY = "retry_delay_exceeds_budget"


class AcquisitionError(ValueError):
    """Internal controlled failure; never include response or credential text."""

    def __init__(self, code: FailureCode) -> None:
        self.code = code
        super().__init__(code.value)
