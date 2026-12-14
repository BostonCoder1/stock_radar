"""Check complete acquisition chains before immutable capture."""

from dataclasses import replace
from pathlib import Path

import pytest
from acquisition_helpers import (
    FakeClock,
    ScriptedTransport,
    bars_payload,
    json_response,
    validated_request,
)

from stock_radar.ingestion.acquisition.workflow import Acquirer
from stock_radar.ingestion.contracts.acquisition_policy import (
    AcquisitionPolicy,
)
from stock_radar.ingestion.contracts.acquisition_results import (
    AcquisitionResult,
)
from stock_radar.ingestion.contracts.raw_capture import (
    InvalidCaptureError,
    RawBatchUnavailableError,
    RawIntegrityError,
)
from stock_radar.ingestion.raw_capture.records import (
    encode_attempt,
    encode_payload,
    encode_run,
)
from stock_radar.ingestion.raw_capture.sqlite_store import SqliteRawStore
from stock_radar.ingestion.raw_capture.workflow import capture_raw


NEXT_URL = (
    "https://api.massive.com/v2/aggs/ticker/AAPL/range/1/day/"
    "2026-01-01/2026-01-05?cursor=synthetic-opaque"
)


@pytest.fixture
def paginated_result() -> AcquisitionResult:
    later_page = {
        "status": "OK",
        "resultsCount": 1,
        "results": [{"t": 1767398400000, "o": 1, "c": 2}],
    }
    responses = [
        json_response(bars_payload(NEXT_URL)),
        json_response({}, status=503),
        json_response(later_page),
    ]
    acquirer = Acquirer(ScriptedTransport(responses), clock=FakeClock())
    result = acquirer.acquire(validated_request())
    assert result.complete and result.page_count == 2
    return result


def test_complete_paginated_capture_with_retry_survives_reopen(
    tmp_path: Path,
    paginated_result: AcquisitionResult,
) -> None:
    path = tmp_path / "capture.sqlite"
    receipt = capture_raw(paginated_result, SqliteRawStore(path))
    store = SqliteRawStore(path)
    batch = store.load_complete_batch(receipt.run_id, receipt.request_id)
    assert capture_raw(paginated_result, store) == receipt
    assert receipt.attempt_count == 3
    first, later = batch.payloads
    assert (
        first.reference.attempt_ordinal,
        later.reference.attempt_ordinal,
    ) == (1, 3)
    assert first.reference.page.url == later.reference.page.url
    assert "synthetic-opaque" not in later.reference.page.url
    assert first.response == paginated_result.attempts[0].response
    assert later.response == paginated_result.attempts[2].response


def test_missing_continuation_is_rejected_but_failed_run_is_auditable(
    tmp_path: Path,
) -> None:
    response = json_response(bars_payload(NEXT_URL))
    acquirer = Acquirer(
        ScriptedTransport([response]),
        policy=AcquisitionPolicy(max_pages=1),
        clock=FakeClock(),
    )
    failed = acquirer.acquire(validated_request())
    assert failed.pending and failed.error is not None
    inconsistent = replace(failed, pending=(), error=None)
    assert inconsistent.complete
    store = SqliteRawStore(tmp_path / "capture.sqlite")
    with pytest.raises(InvalidCaptureError, match="no validated receipt"):
        capture_raw(inconsistent, store)
    with pytest.raises(RawBatchUnavailableError):
        store.load_complete_batch(
            failed.request.run_id, failed.request.request_id
        )
    receipt = capture_raw(failed, store)
    assert receipt.page_count == len(receipt.raw_payload_ids) == 1
    assert receipt.error_code == failed.error.value


@pytest.mark.parametrize(
    "change",
    ["url", "identity", "duplicate", "cycle", "cycle_with_new_metadata"],
)
def test_rejects_invalid_continuation_links(
    tmp_path: Path,
    paginated_result: AcquisitionResult,
    change: str,
) -> None:
    first, later = paginated_result.pages
    (continuation,) = first.inspection.continuations
    continuations = {
        "url": (replace(continuation, url=NEXT_URL + "-other"),),
        "identity": (replace(continuation, dataset="unrelated"),),
        "duplicate": (continuation, continuation),
        "cycle": (paginated_result.attempts[0].page,),
        "cycle_with_new_metadata": (
            replace(paginated_result.attempts[0].page, expected_count=1),
        ),
    }[change]
    inspection = replace(first.inspection, continuations=continuations)
    result = replace(
        paginated_result, pages=(replace(first, inspection=inspection), later)
    )
    store = SqliteRawStore(tmp_path / "capture.sqlite")
    with pytest.raises(InvalidCaptureError) as failure:
        capture_raw(result, store)
    assert "continuation" in str(failure.value)
    assert "synthetic-opaque" not in str(failure.value)


@pytest.mark.parametrize("change", ["receipts", "attempts", "unvalidated"])
def test_rejects_inconsistent_complete_attempt_order(
    tmp_path: Path,
    paginated_result: AcquisitionResult,
    change: str,
) -> None:
    first, retry, last = paginated_result.attempts
    changes = {
        "receipts": replace(
            paginated_result, pages=paginated_result.pages[::-1]
        ),
        "attempts": replace(
            paginated_result,
            attempts=(first, retry, replace(last, attempt_number=1)),
        ),
        "unvalidated": replace(
            paginated_result, attempts=(first, retry, last, retry)
        ),
    }
    store = SqliteRawStore(tmp_path / "capture.sqlite")
    with pytest.raises(InvalidCaptureError):
        capture_raw(changes[change], store)


def test_legacy_paginated_capture_without_links_is_blocked(
    tmp_path: Path,
    paginated_result: AcquisitionResult,
) -> None:
    store = SqliteRawStore(tmp_path / "capture.sqlite")
    run = encode_run(paginated_result)
    inspections = {
        receipt.attempt_index: receipt.inspection
        for receipt in paginated_result.pages
    }
    attempts = tuple(
        encode_attempt(run, index + 1, attempt, inspections.get(index), ())
        for index, attempt in enumerate(paginated_result.attempts)
    )
    payloads = tuple(
        payload
        for index, attempt in enumerate(paginated_result.attempts)
        if (payload := encode_payload(run, index + 1, attempt)) is not None
    )
    receipt = store.commit_capture(run, attempts, payloads)
    with pytest.raises(RawIntegrityError, match="linkage is unverified"):
        store.load_complete_batch(receipt.run_id, receipt.request_id)


def test_reordered_query_cannot_revisit_the_initial_endpoint(
    tmp_path: Path,
    paginated_result: AcquisitionResult,
) -> None:
    initial = paginated_result.attempts[0].page
    endpoint, _, query = initial.url.partition("?")
    reversed_query = "&".join(reversed(query.split("&")))
    cycle = replace(initial, url=f"{endpoint}?{reversed_query}")
    assert cycle.url != initial.url
    receipt, later = paginated_result.pages
    inspection = replace(receipt.inspection, continuations=(cycle,))
    pages = (replace(receipt, inspection=inspection), later)
    store = SqliteRawStore(tmp_path / "capture.sqlite")
    with pytest.raises(InvalidCaptureError, match="duplicate or cyclic"):
        capture_raw(replace(paginated_result, pages=pages), store)
