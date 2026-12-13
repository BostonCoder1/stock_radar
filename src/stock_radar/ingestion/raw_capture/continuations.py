"""Verify the acquisition traversal using unsanitized in-memory page identities."""

from collections import deque
import json
from urllib.parse import parse_qsl, urlencode, urlsplit

from stock_radar.ingestion.contracts.acquisition_results import (
    AcquisitionResult,
)
from stock_radar.ingestion.contracts.http_requests import PageRequest
from stock_radar.ingestion.contracts.raw_capture import (
    InvalidCaptureError,
    RawIntegrityError,
)
from stock_radar.ingestion.raw_capture.records import AttemptRow


def verify_complete_traversal(
    result: AcquisitionResult,
) -> dict[int, tuple[int, ...]]:
    """Map declaring attempt indexes to validated continuation ordinals."""
    expected: deque[tuple[int, PageRequest]] = deque()
    scheduled: set[str] = set()
    links: dict[int, list[int]] = {}
    first_attempt = 0
    for receipt in result.pages:
        index = receipt.attempt_index
        page = result.attempts[index].page
        _resolve_page(index, page, expected, scheduled, links)
        _verify_page_attempts(result, first_attempt, index)
        first_attempt = index + 1
        for continuation in reversed(receipt.inspection.continuations):
            if continuation.identifier != page.identifier:
                raise InvalidCaptureError(
                    "continuation source identity differs"
                )
            _schedule(continuation, scheduled)
            expected.appendleft((index, continuation))
    return _finish_traversal(result, expected, first_attempt, links)


def _resolve_page(
    index: int,
    page: PageRequest,
    expected: deque[tuple[int, PageRequest]],
    scheduled: set[str],
    links: dict[int, list[int]],
) -> None:
    if not expected:
        _schedule(page, scheduled)
        return
    parent, continuation = expected.popleft()
    if page != continuation:
        raise InvalidCaptureError(
            "continuation page identity or order differs"
        )
    links.setdefault(parent, []).append(index + 1)


def _schedule(page: PageRequest, scheduled: set[str]) -> None:
    try:
        parts = urlsplit(page.url)
        query = urlencode(
            sorted(parse_qsl(parts.query, keep_blank_values=True))
        )
    except ValueError:
        raise InvalidCaptureError("invalid continuation endpoint") from None
    url = parts._replace(query=query).geturl()
    if url in scheduled:
        raise InvalidCaptureError("duplicate or cyclic page continuation")
    scheduled.add(url)


def _verify_page_attempts(
    result: AcquisitionResult,
    start: int,
    end: int,
) -> None:
    page = result.attempts[end].page
    for number, attempt in enumerate(result.attempts[start : end + 1], 1):
        if attempt.page != page or attempt.attempt_number != number:
            raise InvalidCaptureError("page attempt identity or order differs")
        response = attempt.response
        if start + number - 1 < end and response is not None:
            if 200 <= response.status < 300:
                raise InvalidCaptureError(
                    "successful response precedes page receipt"
                )


def _finish_traversal(
    result: AcquisitionResult,
    expected: deque[tuple[int, PageRequest]],
    first_attempt: int,
    links: dict[int, list[int]],
) -> dict[int, tuple[int, ...]]:
    if expected:
        raise InvalidCaptureError(
            "declared continuation has no validated receipt"
        )
    if not result.pages or first_attempt != len(result.attempts):
        raise InvalidCaptureError(
            "complete acquisition has unvalidated attempts"
        )
    return {parent: tuple(children) for parent, children in links.items()}


def verify_stored_continuations(attempts: tuple[AttemptRow, ...]) -> None:
    """Verify recorded continuation links without reconstructing removed URLs."""
    expected: deque[tuple[int, object]] = deque()
    for attempt in attempts:
        if expected:
            ordinal, page = expected.popleft()
            if (attempt.ordinal, json.loads(attempt.page_json)) != (
                ordinal,
                page,
            ):
                raise RawIntegrityError("stored continuation receipt differs")
        expected.extendleft(reversed(_stored_links(attempt)))
    if expected:
        raise RawIntegrityError("stored continuation receipt is missing")


def _stored_links(attempt: AttemptRow) -> tuple[tuple[int, object], ...]:
    if attempt.inspection_json is None:
        return ()
    inspection = json.loads(attempt.inspection_json)
    pages = inspection["continuations"]
    ordinals = inspection.get("continuation_attempt_ordinals", [])
    if len(pages) != len(ordinals):
        raise RawIntegrityError("stored continuation linkage is unverified")
    if any(
        type(value) is not int or value <= attempt.ordinal
        for value in ordinals
    ):
        raise RawIntegrityError("invalid stored continuation order")
    return tuple(zip(ordinals, pages))
