"""Validate raw-capture contracts at the acquisition boundary."""

from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import sqlite3

import pytest
from acquisition_helpers import validated_request

from stock_radar.ingestion.contracts.acquisition_results import (
    AcquisitionResult,
    AttemptEvidence,
    PageInspection,
    PageReceipt,
)
from stock_radar.ingestion.contracts.errors import FailureCode
from stock_radar.ingestion.contracts.http_requests import PageRequest
from stock_radar.ingestion.contracts.http_responses import HttpResponse
from stock_radar.ingestion.contracts.raw_capture import InvalidCaptureError
from stock_radar.ingestion.raw_capture.sqlite_store import SqliteRawStore
from stock_radar.ingestion.raw_capture.workflow import capture_raw
from stock_radar.ingestion.raw_capture.metadata import safe_page
from stock_radar.ingestion.raw_capture.records import (
    encode_payload,
    encode_run,
)

SYNTHETIC_SECRET = "SYNTHETIC-CREDENTIAL-FOR-RAW-TEST"
SAFE_HEADERS = (("Content-Type", "application/json"), ("Retry-After", "12"))
MASSIVE_URL = (
    "https://api.massive.com/v2/aggs/ticker/AAPL/range/1/day/"
    "2026-01-01/2026-01-05"
)


@pytest.fixture
def acquisition_result() -> AcquisitionResult:
    page = PageRequest("daily_bars", "AAPL", MASSIVE_URL)
    timestamp = datetime(2026, 1, 5, tzinfo=timezone.utc)
    response = HttpResponse(
        200, (("Content-Type", "application/json"),), b"{}"
    )
    attempt = AttemptEvidence(page, 1, timestamp, response)
    receipt = PageReceipt(0, PageInspection((), 0))
    return AcquisitionResult(
        validated_request().request,
        (attempt,),
        (receipt,),
        (),
        None,
    )


@pytest.mark.parametrize("index", [-1, 1, True])
def test_rejects_invalid_receipt_links(
    acquisition_result: AcquisitionResult,
    tmp_path: Path,
    index: int,
) -> None:
    store = SqliteRawStore(tmp_path / "raw.sqlite")
    receipt = replace(acquisition_result.pages[0], attempt_index=index)
    result = replace(acquisition_result, pages=(receipt,))
    with pytest.raises(InvalidCaptureError, match="index"):
        capture_raw(result, store)


@pytest.mark.parametrize(
    "response", [None, HttpResponse(200, (), b"{", False)]
)
def test_validated_receipt_requires_complete_http_response(
    acquisition_result: AcquisitionResult,
    tmp_path: Path,
    response: HttpResponse | None,
) -> None:
    store = SqliteRawStore(tmp_path / "raw.sqlite")
    attempt = replace(acquisition_result.attempts[0], response=response)
    with pytest.raises(
        InvalidCaptureError, match="complete successful response"
    ):
        capture_raw(replace(acquisition_result, attempts=(attempt,)), store)


def test_rejects_naive_retrieval_timestamp(
    acquisition_result: AcquisitionResult,
    tmp_path: Path,
) -> None:
    store = SqliteRawStore(tmp_path / "raw.sqlite")
    attempt = acquisition_result.attempts[0]
    attempt = replace(
        attempt, retrieved_at=attempt.retrieved_at.replace(tzinfo=None)
    )
    with pytest.raises(InvalidCaptureError, match="UTC"):
        capture_raw(replace(acquisition_result, attempts=(attempt,)), store)


def test_rejects_url_userinfo_without_echoing_it(
    acquisition_result: AcquisitionResult,
    tmp_path: Path,
) -> None:
    store = SqliteRawStore(tmp_path / "raw.sqlite")
    attempt = acquisition_result.attempts[0]
    page = replace(
        attempt.page, url=f"https://{SYNTHETIC_SECRET}@api.massive.com/"
    )
    result = replace(
        acquisition_result, attempts=(replace(attempt, page=page),)
    )
    with pytest.raises(InvalidCaptureError) as failure:
        capture_raw(result, store)
    assert SYNTHETIC_SECRET not in str(failure.value)


def _pages_with_secrets(result: AcquisitionResult) -> AcquisitionResult:
    page = replace(
        result.attempts[0].page,
        url=f"{MASSIVE_URL}?cursor={SYNTHETIC_SECRET}&client_secret={SYNTHETIC_SECRET}",
        original_url=f"{MASSIVE_URL}?API%5FKEY={SYNTHETIC_SECRET}",
    )
    attempt = replace(result.attempts[0], page=page)
    inspection = replace(result.pages[0].inspection, continuations=(page,))
    return replace(
        result,
        attempts=(attempt,),
        pages=(PageReceipt(0, inspection),),
        pending=(page,),
        error=FailureCode.PAGE_LIMIT,
    )


def test_strips_query_values_from_every_persisted_page_location(
    acquisition_result: AcquisitionResult,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    path = tmp_path / "raw.sqlite"
    receipt = capture_raw(
        _pages_with_secrets(acquisition_result), SqliteRawStore(path)
    )
    (pending_page,) = receipt.pending
    assert pending_page.url == pending_page.original_url == MASSIVE_URL
    with closing(sqlite3.connect(path)) as connection:
        (pending,) = connection.execute(
            "SELECT pending_json FROM raw_ingestion_runs"
        ).fetchone()
        page, inspection = connection.execute(
            "SELECT page_json, inspection_json FROM raw_attempts"
        ).fetchone()
    for metadata in (pending, page, inspection, repr(receipt), caplog.text):
        assert SYNTHETIC_SECRET not in metadata
    assert all(
        MASSIVE_URL in metadata for metadata in (pending, page, inspection)
    )


@pytest.fixture
def echoed_secret_response() -> HttpResponse:
    return HttpResponse(
        200,
        (
            ("AUTHORIZATION", SYNTHETIC_SECRET),
            ("Set-Cookie", SYNTHETIC_SECRET),
            ("Location", f"{MASSIVE_URL}?token={SYNTHETIC_SECRET}"),
            ("Content-Type", f"application/json; token={SYNTHETIC_SECRET}"),
            ("Content-Encoding", SYNTHETIC_SECRET),
            ("Retry-After", "12"),
        ),
        b'{"provider_echo":"' + SYNTHETIC_SECRET.encode() + b'"}',
    )


def test_failed_capture_persists_only_allowlisted_headers(
    acquisition_result: AcquisitionResult,
    tmp_path: Path,
    echoed_secret_response: HttpResponse,
) -> None:
    path = tmp_path / "raw.sqlite"
    response = replace(echoed_secret_response, status=503, body_complete=False)
    attempt = replace(acquisition_result.attempts[0], response=response)
    result = replace(
        acquisition_result,
        attempts=(attempt,),
        pages=(),
        error=FailureCode.RETRIES_EXHAUSTED,
    )
    capture_raw(result, SqliteRawStore(path))
    with closing(sqlite3.connect(path)) as connection:
        headers, body = connection.execute(
            "SELECT headers_json, body FROM raw_payloads"
        ).fetchone()
    assert (
        headers == '[["Content-Type","application/json"],["Retry-After","12"]]'
    )
    assert body == response.body


def test_restricts_response_header_metadata_and_preserves_body(
    acquisition_result: AcquisitionResult,
    tmp_path: Path,
    echoed_secret_response: HttpResponse,
) -> None:
    attempt = replace(
        acquisition_result.attempts[0], response=echoed_secret_response
    )
    result = replace(acquisition_result, attempts=(attempt,))
    store = SqliteRawStore(tmp_path / "raw.sqlite")
    receipt = capture_raw(result, store)
    batch = store.load_complete_batch(receipt.run_id, receipt.request_id)
    (payload,) = batch.payloads
    assert payload.response.headers == SAFE_HEADERS
    assert payload.response.body == echoed_secret_response.body
    digest = sha256(echoed_secret_response.body).hexdigest()
    assert payload.reference.sha256 == digest
    for representation in (
        repr(batch),
        repr(receipt),
        repr(encode_payload(encode_run(result), 1, attempt)),
    ):
        assert SYNTHETIC_SECRET not in representation


@pytest.mark.parametrize(
    ("endpoint", "identifier"),
    [
        (MASSIVE_URL, "AAPL"),
        ("https://api.massive.com/stocks/v1/dividends", "AAPL"),
        ("https://financialmodelingprep.com/stable/income-statement", "AAPL"),
        (
            "https://data.sec.gov/submissions/CIK0000320193-submissions-001.json",
            "0000320193",
        ),
        (
            "https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json",
            "0000320193",
        ),
    ],
)
def test_retains_known_provider_route_without_query_or_fragment(
    endpoint: str,
    identifier: str,
) -> None:
    url = f"{endpoint}?unknown={SYNTHETIC_SECRET}#{SYNTHETIC_SECRET}"
    assert safe_page(PageRequest("test", identifier, url)).url == endpoint


def test_unrecognized_provider_path_is_omitted() -> None:
    origin = "https://api.massive.com"
    page = PageRequest("daily_bars", "AAPL", f"{origin}/{SYNTHETIC_SECRET}")
    assert safe_page(page).url == origin
