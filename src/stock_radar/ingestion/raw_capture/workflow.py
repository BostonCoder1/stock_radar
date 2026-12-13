"""Validate acquisition evidence and commit raw capture."""

from datetime import datetime, timedelta

from stock_radar.ingestion.contracts.acquisition_results import (
    AcquisitionResult,
    AttemptEvidence,
    PageInspection,
    PageReceipt,
)
from stock_radar.ingestion.contracts.raw_capture import (
    InvalidCaptureError,
    RawRunReceipt,
)
from stock_radar.ingestion.raw_capture.continuations import (
    verify_complete_traversal,
)
from stock_radar.ingestion.raw_capture.records import (
    encode_attempt,
    encode_payload,
    encode_run,
)
from stock_radar.ingestion.raw_capture.sqlite_store import SqliteRawStore


def capture_raw(
    result: AcquisitionResult,
    store: SqliteRawStore,
) -> RawRunReceipt:
    """Capture acquisition evidence, including failed or incomplete runs."""
    inspections = _validate_result(result)
    _validate_reference_capture(result)
    links = verify_complete_traversal(result) if result.complete else {}
    run = encode_run(result)
    attempts = tuple(
        encode_attempt(
            run,
            index + 1,
            attempt,
            inspections.get(index),
            links.get(index, ()),
        )
        for index, attempt in enumerate(result.attempts)
    )
    payloads = tuple(
        payload
        for index, attempt in enumerate(result.attempts)
        if (payload := encode_payload(run, index + 1, attempt)) is not None
    )
    return store.commit_capture(run, attempts, payloads)


def _validate_reference_capture(result: AcquisitionResult) -> None:
    target = result.request.ticker_reference
    if target is None:
        return
    if (
        result.attempt_count > 1
        or result.page_count > 1
        or any(
            attempt.page != target.page or attempt.attempt_number != 1
            for attempt in result.attempts
        )
        or any(page != target.page for page in result.pending)
        or any(page.inspection.continuations for page in result.pages)
    ):
        raise InvalidCaptureError(
            "dated reference capture differs from approved route or budget"
        )


def _validate_result(result: AcquisitionResult) -> dict[int, PageInspection]:
    if not isinstance(result, AcquisitionResult):
        raise InvalidCaptureError("acquisition result is required")
    for attempt in result.attempts:
        _validate_attempt(attempt)
    inspections: dict[int, PageInspection] = {}
    for receipt in result.pages:
        _validate_receipt(receipt, result.attempts)
        if receipt.attempt_index <= next(reversed(inspections), -1):
            raise InvalidCaptureError(
                "receipt attempts must be in capture order"
            )
        inspections[receipt.attempt_index] = receipt.inspection
    return inspections


def _validate_attempt(attempt: AttemptEvidence) -> None:
    timestamp = attempt.retrieved_at
    if not isinstance(
        timestamp, datetime
    ) or timestamp.utcoffset() != timedelta(0):
        raise InvalidCaptureError("attempt retrieval timestamp must be UTC")
    if type(attempt.attempt_number) is not int or attempt.attempt_number < 1:
        raise InvalidCaptureError("attempt number must be positive")


def _validate_receipt(
    receipt: PageReceipt,
    attempts: tuple[AttemptEvidence, ...],
) -> None:
    index = receipt.attempt_index
    if type(index) is not int or not 0 <= index < len(attempts):
        raise InvalidCaptureError("receipt attempt index is out of bounds")
    response = attempts[index].response
    if type(receipt.inspection.requested_window_verified) is not bool:
        raise InvalidCaptureError("receipt requires a boolean window flag")
    if (
        response is None
        or not response.body_complete
        or not 200 <= response.status < 300
    ):
        raise InvalidCaptureError(
            "receipt lacks a complete successful response"
        )
