"""Pagination, retries, pacing and acquisition evidence regressions."""

from dataclasses import FrozenInstanceError, replace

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
from stock_radar.ingestion.contracts.errors import FailureCode
from stock_radar.ingestion.contracts.http_responses import HttpResponse
from stock_radar.ingestion.transport.http_transport import TransportError


BARS_URL = "https://api.massive.com/v2/aggs/ticker/AAPL/range/1/day/2026-01-01/2026-01-05"


def test_massive_follows_next_url_and_preserves_original_bytes() -> None:
    first = json_response(
        bars_payload(BARS_URL + "?cursor=opaque&apiKey=echoed-key")
    )
    second = HttpResponse(
        200,
        (("content-type", "application/json; charset=utf-8"),),
        b' {"status":"OK", "results":[]} \n',
    )
    transport = ScriptedTransport([first, second])
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request()
    )
    assert acquisition_result.complete and acquisition_result.page_count == 2
    assert acquisition_result.attempts[0].response is first
    assert acquisition_result.attempts[1].response.body == second.body
    assert transport.requests[1].page.url == BARS_URL + "?cursor=opaque"
    assert acquisition_result.pages[0].inspection.record_count == 1
    assert [page.attempt_index for page in acquisition_result.pages] == [0, 1]


@pytest.mark.parametrize(
    "continuation",
    [
        "https://evil.example/steal",
        BARS_URL.replace("https:", "http:"),
        BARS_URL.replace("api.massive.com", "api.massive.com@evil.example"),
        BARS_URL + "#fragment",
        "https://[broken",
        "",
        "../next",
        123,
    ],
)
def test_unsafe_continuations_fail_without_forwarding_credentials(
    continuation: object,
) -> None:
    payload = bars_payload()
    payload["next_url"] = continuation
    response = json_response(payload)
    transport = ScriptedTransport([response])
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request()
    )
    assert not acquisition_result.complete
    assert acquisition_result.error == FailureCode.PAGINATION_ERROR
    assert len(transport.requests) == 1
    assert acquisition_result.attempts[0].response is response


def test_pagination_cycle_fails_with_partial_evidence() -> None:
    continuation = BARS_URL + "?cursor=repeated"
    payload = {"status": "OK", "results": [], "next_url": continuation}
    transport = ScriptedTransport([json_response(payload)] * 2)
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request()
    )
    assert acquisition_result.error == FailureCode.PAGINATION_ERROR
    assert (
        not acquisition_result.complete and acquisition_result.page_count == 2
    )
    assert (
        acquisition_result.attempt_count == 2
        and len(acquisition_result.pending) == 1
    )


def test_page_budget_retains_pending_continuation() -> None:
    transport = ScriptedTransport(
        [json_response(bars_payload(BARS_URL + "?cursor=next"))]
    )
    policy = AcquisitionPolicy(max_pages=1)
    acquisition_result = Acquirer(transport, policy, FakeClock()).acquire(
        validated_request()
    )
    assert acquisition_result.error == FailureCode.PAGE_LIMIT
    assert (
        acquisition_result.page_count == acquisition_result.attempt_count == 1
    )
    assert acquisition_result.pending[0].url.endswith("cursor=next")


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422, 501, 301, 302])
def test_permanent_http_errors_fail_fast_and_retain_bytes(status: int) -> None:
    response = HttpResponse(
        status, (), b"provider error containing sensitive text"
    )
    transport = ScriptedTransport([response])
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request()
    )
    assert acquisition_result.error == FailureCode.HTTP_ERROR
    assert (
        acquisition_result.attempt_count == 1
        and acquisition_result.page_count == 0
    )
    assert acquisition_result.attempts[0].response.body == response.body
    assert "sensitive text" not in repr(acquisition_result)


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_transient_http_errors_retry_then_succeed(status: int) -> None:
    failure = json_response({"error": "transient"}, status)
    transport = ScriptedTransport([failure, json_response(bars_payload())])
    clock = FakeClock()
    acquisition_result = Acquirer(transport, clock=clock).acquire(
        validated_request(rate=600)
    )
    assert (
        acquisition_result.complete and acquisition_result.attempt_count == 2
    )
    assert [
        attempt.attempt_number for attempt in acquisition_result.attempts
    ] == [1, 2]
    assert acquisition_result.attempts[0].response is failure
    assert clock.elapsed == 1.0
    assert acquisition_result.pages[0].attempt_index == 1


def test_retry_exhaustion_preserves_every_response() -> None:
    failures = [json_response({}, 503) for _ in range(3)]
    transport = ScriptedTransport(failures.copy())
    clock = FakeClock()
    acquisition_result = Acquirer(transport, clock=clock).acquire(
        validated_request(rate=600)
    )
    assert acquisition_result.error == FailureCode.RETRIES_EXHAUSTED
    assert (
        acquisition_result.attempt_count == 3
        and not acquisition_result.complete
    )
    assert [
        attempt.response for attempt in acquisition_result.attempts
    ] == failures
    assert clock.sleeps == [1.0, 2.0]


def test_connection_failure_recovers_without_fabricated_response() -> None:
    transport = ScriptedTransport(
        [TransportError("test-only error"), json_response(bars_payload())]
    )
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request()
    )
    assert (
        acquisition_result.complete and acquisition_result.attempt_count == 2
    )
    assert acquisition_result.attempts[0].response is None


def test_single_attempt_does_not_retry_connection_failure() -> None:
    transport = ScriptedTransport([TransportError("test-only error")])
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request(attempts=1)
    )
    assert acquisition_result.error == FailureCode.RETRIES_EXHAUSTED
    assert acquisition_result.attempt_count == 1


@pytest.mark.parametrize(
    "header,expected",
    [
        ("5", 5.0),
        ("Mon, 05 Jan 2026 00:00:07 GMT", 7.0),
    ],
)
def test_retry_after_seconds_and_http_dates_are_honored(
    header: str, expected: float
) -> None:
    response = HttpResponse(429, (("Retry-After", header),), b"rate limited")
    transport = ScriptedTransport([response, json_response(bars_payload())])
    clock = FakeClock()
    acquisition_result = Acquirer(transport, clock=clock).acquire(
        validated_request(rate=600)
    )
    assert acquisition_result.complete
    assert clock.elapsed == expected


@pytest.mark.parametrize(
    "header,code",
    [
        ("61", FailureCode.RETRY_DELAY),
        ("invalid", FailureCode.MALFORMED_RESPONSE),
    ],
)
def test_retry_after_failure_never_retries_early(
    header: str, code: FailureCode
) -> None:
    response = HttpResponse(429, (("Retry-After", header),), b"rate limited")
    transport = ScriptedTransport([response])
    clock = FakeClock()
    acquisition_result = Acquirer(transport, clock=clock).acquire(
        validated_request()
    )
    assert (
        acquisition_result.error == code
        and acquisition_result.attempt_count == 1
    )
    assert clock.sleeps == []


def test_rate_limit_applies_across_acquisitions() -> None:
    transport = ScriptedTransport([json_response(bars_payload())] * 2)
    clock = FakeClock()
    acquirer = Acquirer(transport, clock=clock)
    assert acquirer.acquire(validated_request(rate=30)).complete
    assert acquirer.acquire(validated_request(rate=30)).complete
    assert clock.sleeps == [2.0]
    assert transport.timeouts == [30.0, 30.0]


@pytest.mark.parametrize(
    "body,headers,complete,code",
    [
        (
            b"bad",
            (("Content-Type", "text/html"),),
            True,
            FailureCode.MALFORMED_RESPONSE,
        ),
        (
            b"{",
            (("Content-Type", "application/json"),),
            True,
            FailureCode.MALFORMED_RESPONSE,
        ),
        (
            b"\xff",
            (("Content-Type", "application/json"),),
            True,
            FailureCode.MALFORMED_RESPONSE,
        ),
        (
            b"NaN",
            (("Content-Type", "application/json"),),
            True,
            FailureCode.MALFORMED_RESPONSE,
        ),
        (b"{}", (), True, FailureCode.MALFORMED_RESPONSE),
        (
            b"{",
            (("Content-Type", "application/json"),),
            False,
            FailureCode.INCOMPLETE,
        ),
    ],
)
def test_bad_envelopes_retain_bytes_without_retry(
    body: bytes,
    headers: tuple[tuple[str, str], ...],
    complete: bool,
    code: FailureCode,
) -> None:
    response = HttpResponse(200, headers, body, complete)
    transport = ScriptedTransport([response])
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request()
    )
    assert acquisition_result.error == code and not acquisition_result.complete
    assert acquisition_result.attempt_count == 1
    assert acquisition_result.attempts[0].response.body == body


def test_results_are_frozen() -> None:
    transport = ScriptedTransport([json_response(bars_payload())])
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request()
    )
    with pytest.raises(FrozenInstanceError):
        acquisition_result.error = FailureCode.INCOMPLETE


def test_later_page_failure_preserves_earlier_pages_and_all_attempts() -> None:
    first = json_response(bars_payload(BARS_URL + "?cursor=next"))
    second = HttpResponse(403, (), b"test-only denied")
    transport = ScriptedTransport([first, second])
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request()
    )
    assert (
        acquisition_result.error == FailureCode.HTTP_ERROR
        and not acquisition_result.complete
    )
    assert (
        acquisition_result.page_count == 1
        and acquisition_result.attempt_count == 2
    )
    assert acquisition_result.attempts[0].response is first
    assert acquisition_result.attempts[1].response is second
    assert acquisition_result.pending[0].url.endswith("cursor=next")


def test_retry_attempt_budget_resets_for_each_page() -> None:
    payload = {
        "status": "OK",
        "results": [],
        "next_url": BARS_URL + "?cursor=next",
    }
    responses = [
        json_response({}, 503),
        json_response(payload),
        json_response({}, 503),
        json_response({"results": []}),
    ]
    transport = ScriptedTransport(responses)
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request(attempts=2)
    )
    assert acquisition_result.complete
    assert acquisition_result.attempt_count == 4
    attempts = acquisition_result.attempts
    attempt_numbers = [attempt.attempt_number for attempt in attempts]
    assert attempt_numbers == [1, 2, 1, 2]


@pytest.mark.parametrize(
    "body", [b'{"results":[],"results":[]}', b"Infinity", b"[1]", b"null"]
)
def test_ambiguous_or_invalid_json_envelopes_fail_closed(body: bytes) -> None:
    response = HttpResponse(200, (("Content-Type", "application/json"),), body)
    transport = ScriptedTransport([response])
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request()
    )
    assert acquisition_result.error == FailureCode.MALFORMED_RESPONSE
    assert acquisition_result.attempts[0].response.body == body


def test_lower_rate_budget_is_applied_between_runs() -> None:
    transport = ScriptedTransport([json_response(bars_payload())] * 2)
    clock = FakeClock()
    acquirer = Acquirer(transport, clock=clock)
    assert acquirer.acquire(validated_request(rate=600)).complete
    assert acquirer.acquire(validated_request(rate=1)).complete
    assert clock.elapsed == 60


@pytest.mark.parametrize(
    "length,code",
    [("999", FailureCode.INCOMPLETE), ("bad", FailureCode.MALFORMED_RESPONSE)],
)
def test_content_length_must_match_received_bytes(
    length: str, code: FailureCode
) -> None:
    response = json_response(bars_payload())
    response = replace(
        response, headers=response.headers + (("Content-Length", length),)
    )
    transport = ScriptedTransport([response])
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request()
    )
    assert acquisition_result.error == code
    assert acquisition_result.attempts[0].response is response
