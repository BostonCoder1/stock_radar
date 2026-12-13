"""Regressions for the four confirmed Component 2 audit findings."""

from datetime import date
from email.message import Message
from io import BytesIO
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.response import addinfourl

import pytest

from acquisition_helpers import (
    FakeClock,
    ScriptedTransport,
    filing_columns,
    json_response,
    submissions_payload,
    validated_request,
)
from stock_radar.ingestion.acquisition.workflow import Acquirer
from stock_radar.ingestion.adapters.massive_adapter import MassiveAdapter
from stock_radar.ingestion.contracts.errors import FailureCode
from stock_radar.ingestion.contracts.acquisition_results import (
    AcquisitionResult,
)
from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.transport.http_transport import UrllibTransport


@pytest.mark.parametrize(
    "filter_query",
    ["adjusted=true", "sort=desc", "limit=1", "adjusted=false&adjusted=true"],
)
def test_massive_rejects_original_filter_changes_after_cursor_only_page(
    filter_query: str,
) -> None:
    initial = MassiveAdapter().plan(validated_request())[0]
    base_url = initial.url.split("?")[0]
    responses = [
        json_response({"results": [], "next_url": base_url + "?cursor=one"}),
        json_response({"results": [], "next_url": base_url + "?cursor=two"}),
        json_response(
            {"results": [], "next_url": base_url + "?" + filter_query}
        ),
    ]
    transport = ScriptedTransport(responses.copy())
    result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request()
    )
    assert result.error == FailureCode.PAGINATION_ERROR
    assert result.page_count == 2 and result.attempt_count == 3
    assert result.attempts[2].response is responses[2]
    assert transport.requests[2].page.original_url == initial.url


def test_massive_accepts_three_cursor_only_pages() -> None:
    initial = MassiveAdapter().plan(validated_request())[0]
    base_url = initial.url.split("?")[0]
    responses = [
        json_response({"results": [], "next_url": base_url + "?cursor=one"}),
        json_response({"results": [], "next_url": base_url + "?cursor=two"}),
        json_response({"results": []}),
    ]
    transport = ScriptedTransport(responses.copy())
    result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request()
    )
    assert result.complete and result.page_count == 3
    assert transport.requests[2].page.original_url == initial.url
    assert transport.requests[2].page.url == base_url + "?cursor=two"
    assert tuple(attempt.response for attempt in result.attempts) == tuple(
        responses
    )


@pytest.mark.parametrize(
    "conflict", ["ticker=MSFT", "ex_dividend_date.gte=2026-01-02"]
)
def test_massive_action_filters_survive_cursor_only_continuations(
    conflict: str,
) -> None:
    request = validated_request(Provider.MASSIVE, Scope.CORPORATE_ACTIONS)
    initial = MassiveAdapter().plan(request)[0]
    base_url = initial.url.split("?")[0]
    responses = [
        json_response({"results": [], "next_url": base_url + "?cursor=one"}),
        json_response({"results": [], "next_url": base_url + "?cursor=two"}),
        json_response({"results": [], "next_url": base_url + "?" + conflict}),
    ]
    result = Acquirer(ScriptedTransport(responses), clock=FakeClock()).acquire(
        request
    )
    assert result.error == FailureCode.PAGINATION_ERROR
    assert result.page_count == 2 and result.attempt_count == 3


def unreadable_http_error(status: int) -> HTTPError:
    """Build a known HTTP response whose entity cannot be read."""
    headers = Message()
    headers["Content-Type"] = "application/json"
    headers["Retry-After"] = "2"
    response = HTTPError(
        "https://api.massive.com/test", status, "error", headers, BytesIO()
    )
    response.read = Mock(side_effect=OSError("test-only-secret"))
    return response


@pytest.fixture
def mocked_opener(monkeypatch: pytest.MonkeyPatch) -> Mock:
    opener = Mock()
    monkeypatch.setattr(
        "stock_radar.ingestion.transport.http_transport.build_opener",
        Mock(return_value=opener),
    )
    return opener


@pytest.mark.parametrize("status", [403, 500, 503])
def test_unreadable_http_error_preserves_status_and_retry_classification(
    mocked_opener: Mock, status: int
) -> None:
    failure = unreadable_http_error(status)
    mocked_opener.open.side_effect = [failure, unreadable_http_error(status)]
    result = Acquirer(
        UrllibTransport(allow_live=True), clock=FakeClock()
    ).acquire(validated_request(attempts=2))
    assert result.error == (
        FailureCode.HTTP_ERROR
        if status == 403
        else FailureCode.RETRIES_EXHAUSTED
    )
    assert result.attempt_count == (1 if status == 403 else 2)
    assert all(
        attempt.response.status == status for attempt in result.attempts
    )
    assert all(
        not attempt.response.body_complete for attempt in result.attempts
    )
    assert result.attempts[0].response.header("Retry-After") == "2"
    assert not result.complete and failure.closed


@pytest.mark.parametrize("filing_date", ["2025-12-31", "2027-01-01"])
def test_sec_rejects_history_dates_outside_descriptor(
    filing_date: str,
) -> None:
    result = acquire_sec_history(filing_date)
    assert result.error == FailureCode.MALFORMED_RESPONSE
    assert result.page_count == 1 and result.attempt_count == 2
    assert result.pending[0].filing_from == date(2026, 1, 1)
    assert result.pending[0].filing_to == date(2026, 12, 31)
    assert filing_date.encode() in result.attempts[1].response.body


def acquire_sec_history(filing_date: str) -> AcquisitionResult:
    """Acquire recent and history responses against a retained descriptor."""
    payload = submissions_payload()
    payload["filings"]["files"] = [
        {
            "name": "CIK0000320193-submissions-001.json",
            "filingCount": 1,
            "filingFrom": "2026-01-01",
            "filingTo": "2026-12-31",
        }
    ]
    history = filing_columns()
    history["filingDate"] = [filing_date]
    transport = ScriptedTransport(
        [json_response(payload), json_response(history)]
    )
    return Acquirer(transport, clock=FakeClock()).acquire(
        validated_request(Provider.SEC_EDGAR, Scope.FILINGS)
    )


@pytest.mark.parametrize(
    "filing_date", ["2026-01-01", "2026-06-15", "2026-12-31"]
)
def test_sec_history_bounds_allow_endpoints_and_sparse_dates(
    filing_date: str,
) -> None:
    result = acquire_sec_history(filing_date)
    assert result.traversal_complete and result.page_count == 2
    assert not result.complete and not result.requested_window_verified
    assert all(
        not page.inspection.requested_window_verified for page in result.pages
    )
    assert result.attempts[1].page.filing_from == date(2026, 1, 1)
    assert result.attempts[1].page.filing_to == date(2026, 12, 31)


@pytest.mark.parametrize("scope", [Scope.FILINGS, Scope.FINANCIAL_FACTS])
@pytest.mark.parametrize("dates", [[], ["2026-01-01", "2026-01-05"]])
def test_sec_observed_dates_do_not_verify_requested_window(
    scope: Scope, dates: list[str]
) -> None:
    if scope == Scope.FILINGS:
        payload = submissions_payload()
        payload["filings"]["recent"] = {
            "accessionNumber": [str(index) for index in range(len(dates))],
            "filingDate": dates,
        }
    else:
        concept = {"units": {"USD": [{"end": value} for value in dates]}}
        payload = {"cik": 320193, "facts": {"us-gaap": {"Assets": concept}}}
    response = json_response(payload)
    transport = ScriptedTransport([response])
    result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request(Provider.SEC_EDGAR, scope)
    )
    assert result.traversal_complete and result.error is None
    assert not result.complete and not result.requested_window_verified
    assert result.pages[0].inspection.record_count == len(dates)
    assert result.attempts[0].response is response


@pytest.mark.parametrize(
    "dates",
    [
        [],
        ["2026-03-31"],
        ["2026-01-02"],
        ["2024-12-31", "2026-03-31"],
        ["2026-01-01", "2026-01-05"],
        ["2026-01-02", "2026-01-02"],
    ],
)
def test_fmp_sparse_periods_and_revisions_do_not_prove_window_coverage(
    dates: list[str],
) -> None:
    payload = [
        {"symbol": "AAPL", "date": value, "revision": index}
        for index, value in enumerate(dates)
    ]
    response = json_response(payload)
    transport = ScriptedTransport([response] * 10)
    result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request(Provider.FMP, Scope.FUNDAMENTALS)
    )
    assert result.traversal_complete and result.error is None
    assert not result.complete and not result.requested_window_verified
    assert result.pending == () and result.page_count == 10
    assert all(
        page.inspection.record_count == len(dates) for page in result.pages
    )
    assert all(attempt.response is response for attempt in result.attempts)


def successful_wire_response() -> addinfourl:
    """Build a readable synthetic HTTP success for retry recovery."""
    headers = Message()
    headers["Content-Type"] = "application/json"
    return addinfourl(
        BytesIO(b'{"results": []}'),
        headers,
        "https://api.massive.com/test",
        200,
    )


def test_unreadable_retryable_response_recovers_without_losing_evidence(
    mocked_opener: Mock,
) -> None:
    mocked_opener.open.side_effect = [
        unreadable_http_error(503),
        successful_wire_response(),
    ]
    clock = FakeClock()
    result = Acquirer(UrllibTransport(allow_live=True), clock=clock).acquire(
        validated_request(attempts=2)
    )
    assert result.complete and result.attempt_count == 2
    assert result.attempts[0].response.status == 503
    assert not result.attempts[0].response.body_complete
    assert result.attempts[1].response.body == b'{"results": []}'
    assert clock.sleeps == [2.0]


def test_unreadable_success_is_incomplete_and_never_fabricated(
    mocked_opener: Mock,
) -> None:
    response = successful_wire_response()
    response.read = Mock(side_effect=OSError("test-only-secret"))
    mocked_opener.open.return_value = response
    result = Acquirer(
        UrllibTransport(allow_live=True), clock=FakeClock()
    ).acquire(validated_request())
    assert result.error == FailureCode.INCOMPLETE
    assert result.attempt_count == 1 and not result.complete
    assert result.attempts[0].response.status == 200
    assert result.attempts[0].response.body == b""
    assert not result.attempts[0].response.body_complete
