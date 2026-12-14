"""Provider adapters connected to acquisition and completeness tracking."""

from dataclasses import replace
from datetime import date

import pytest
from acquisition_helpers import (
    FakeClock,
    ScriptedTransport,
    bars_payload,
    filing_columns,
    json_response,
    submissions_payload,
    validated_request,
)

from stock_radar.ingestion.acquisition.workflow import Acquirer
from stock_radar.ingestion.adapters.sec_edgar_adapter import SecEdgarAdapter
from stock_radar.ingestion.contracts.errors import FailureCode, PolicyError
from stock_radar.ingestion.contracts.ingestion_requests import ValidatedInput
from stock_radar.ingestion.contracts.provider_types import Provider, Scope


def test_fmp_retains_superset_dates_without_applying_historical_cutoff() -> (
    None
):
    payload = [{"symbol": "AAPL", "date": "2026-03-31", "revenue": 123}]
    transport = ScriptedTransport([json_response(payload)] * 10)
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request(Provider.FMP, Scope.FUNDAMENTALS)
    )
    assert acquisition_result.traversal_complete
    assert not acquisition_result.complete
    assert all(
        page.inspection.observed_end == date(2026, 3, 31)
        for page in acquisition_result.pages
    )
    assert all(
        page.inspection.record_count == 1 for page in acquisition_result.pages
    )


@pytest.mark.parametrize(
    "payload,code",
    [
        ({"Error Message": "invalid API key"}, FailureCode.MALFORMED_RESPONSE),
        (
            [{"symbol": "MSFT", "date": "2026-01-02"}],
            FailureCode.MALFORMED_RESPONSE,
        ),
        ([{"symbol": "AAPL"}], FailureCode.MALFORMED_RESPONSE),
        (
            [{"symbol": "AAPL", "date": "2026-01-02"}] * 1000,
            FailureCode.INCOMPLETE,
        ),
    ],
)
def test_fmp_errors_and_saturated_limits_fail_explicitly(
    payload: object, code: FailureCode
) -> None:
    response = json_response(payload)
    transport = ScriptedTransport([response])
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request(Provider.FMP, Scope.FUNDAMENTALS)
    )
    assert not acquisition_result.complete and acquisition_result.error == code
    assert (
        acquisition_result.attempt_count == 1
        and len(acquisition_result.pending) == 10
    )
    assert acquisition_result.attempts[0].response is response


@pytest.mark.parametrize(
    "payload,code",
    [
        (
            {"status": "NOT_AUTHORIZED", "results": []},
            FailureCode.MALFORMED_RESPONSE,
        ),
        ({"status": "OK"}, FailureCode.MALFORMED_RESPONSE),
        (
            {"status": "OK", "results": [], "resultsCount": 2},
            FailureCode.INCOMPLETE,
        ),
        ({"status": "OK", "results": "wrong"}, FailureCode.MALFORMED_RESPONSE),
        (
            {"status": "OK", "results": [{"t": "bad"}]},
            FailureCode.MALFORMED_RESPONSE,
        ),
        ({"status": "OK", "results": [{"t": 0}]}, FailureCode.INCOMPLETE),
        (
            {"status": "OK", "ticker": "MSFT", "results": []},
            FailureCode.MALFORMED_RESPONSE,
        ),
        (
            {"status": "OK", "results": [{"t": 1767312000000}] * 5000},
            FailureCode.INCOMPLETE,
        ),
    ],
)
def test_massive_envelope_integrity_and_window_coverage(
    payload: object, code: FailureCode
) -> None:
    response = json_response(payload)
    transport = ScriptedTransport([response])
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request()
    )
    assert acquisition_result.error == code and not acquisition_result.complete
    assert acquisition_result.attempts[0].response is response


def test_massive_explicit_zero_count_is_valid_empty_coverage() -> None:
    transport = ScriptedTransport(
        [json_response({"status": "OK", "resultsCount": 0})]
    )
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request()
    )
    assert (
        acquisition_result.complete
        and acquisition_result.pages[0].inspection.record_count == 0
    )
    assert acquisition_result.pages[0].inspection.observed_start is None


def history_descriptor() -> dict[str, object]:
    return {
        "name": "CIK0000320193-submissions-001.json",
        "filingCount": 1,
        "filingFrom": "2026-01-01",
        "filingTo": "2026-12-31",
    }


def test_sec_traverses_history_files_and_keeps_them_for_raw_capture() -> None:
    payload = submissions_payload()
    payload["filings"]["files"] = [history_descriptor()]
    transport = ScriptedTransport(
        [json_response(payload), json_response(filing_columns())]
    )
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request(Provider.SEC_EDGAR, Scope.FILINGS)
    )
    assert acquisition_result.traversal_complete
    assert acquisition_result.page_count == 2
    assert transport.requests[1].page.dataset == "submissions_history"
    assert transport.requests[1].page.url.endswith(
        "CIK0000320193-submissions-001.json"
    )
    assert acquisition_result.pages[1].inspection.record_count == 1


@pytest.mark.parametrize("count", [0, 2])
def test_sec_history_counts_detect_incomplete_responses(count: int) -> None:
    payload = submissions_payload()
    descriptor = history_descriptor()
    descriptor["filingCount"] = count
    payload["filings"]["files"] = [descriptor]
    transport = ScriptedTransport(
        [json_response(payload), json_response(filing_columns())]
    )
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request(Provider.SEC_EDGAR, Scope.FILINGS)
    )
    assert (
        acquisition_result.error == FailureCode.INCOMPLETE
        and not acquisition_result.complete
    )
    assert (
        acquisition_result.page_count == 1
        and acquisition_result.attempt_count == 2
    )


@pytest.mark.parametrize(
    "name",
    [
        "../secret.json",
        "https://evil.example",
        "CIK0000000001-submissions-001.json",
    ],
)
def test_sec_rejects_unsafe_or_wrong_company_history_names(name: str) -> None:
    payload = submissions_payload()
    descriptor = history_descriptor()
    descriptor["name"] = name
    payload["filings"]["files"] = [descriptor]
    transport = ScriptedTransport([json_response(payload)])
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request(Provider.SEC_EDGAR, Scope.FILINGS)
    )
    assert acquisition_result.error == FailureCode.PAGINATION_ERROR
    assert len(transport.requests) == 1


@pytest.mark.parametrize(
    "payload,scope,code",
    [
        (
            {"cik": 1, "facts": {}},
            Scope.FINANCIAL_FACTS,
            FailureCode.MALFORMED_RESPONSE,
        ),
        (
            {"cik": 320193},
            Scope.FINANCIAL_FACTS,
            FailureCode.MALFORMED_RESPONSE,
        ),
        (
            {"cik": 320193, "filings": {"recent": {}, "files": []}},
            Scope.FILINGS,
            FailureCode.MALFORMED_RESPONSE,
        ),
        (
            {
                "cik": 320193,
                "filings": {
                    "recent": {"accessionNumber": ["one"], "filingDate": []},
                    "files": [],
                },
            },
            Scope.FILINGS,
            FailureCode.INCOMPLETE,
        ),
    ],
)
def test_sec_malformed_envelopes_fail_closed(
    payload: object, scope: Scope, code: FailureCode
) -> None:
    transport = ScriptedTransport([json_response(payload)])
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request(Provider.SEC_EDGAR, scope)
    )
    assert acquisition_result.error == code and not acquisition_result.complete
    assert acquisition_result.attempt_count == 1


def test_sec_enforces_ten_requests_per_second_even_with_larger_budget() -> (
    None
):
    transport = ScriptedTransport([json_response(submissions_payload())] * 2)
    clock = FakeClock()
    acquirer = Acquirer(transport, clock=clock)
    validated_input = validated_request(
        Provider.SEC_EDGAR, Scope.FILINGS, rate=6000
    )
    assert acquirer.acquire(validated_input).traversal_complete
    assert acquirer.acquire(validated_input).traversal_complete
    assert clock.sleeps == [0.1]


def test_sec_symbol_resolution_requires_explicit_mapping_before_http() -> None:
    validated_input = validated_request(Provider.SEC_EDGAR, Scope.FILINGS)
    request = replace(validated_input.request, symbols=("AAPL",), ciks=())
    handoff = ValidatedInput(request, validated_input.config)
    transport = ScriptedTransport([])
    with pytest.raises(PolicyError, match="explicit CIK mapping"):
        Acquirer(transport, clock=FakeClock()).acquire(handoff)
    assert transport.requests == []
    adapter = SecEdgarAdapter({"AAPL": "0000320193"})
    assert adapter.plan(handoff)[0].identifier == "0000320193"


def test_massive_accepts_documented_advanced_start_path_continuation() -> None:
    base = "https://api.massive.com/v2/aggs/ticker/AAPL/range/1/day/"
    next_url = base + "1767398400000/2026-01-05?cursor=next"
    first = json_response(bars_payload(next_url))
    second_payload = bars_payload()
    second_payload["results"] = [{"t": 1767398400000}]
    transport = ScriptedTransport([first, json_response(second_payload)])
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request()
    )
    assert acquisition_result.complete and acquisition_result.page_count == 2
    assert transport.requests[1].page.url == next_url
    assert acquisition_result.pages[1].inspection.observed_start == date(
        2026, 1, 3
    )


@pytest.mark.parametrize(
    "start,end,ticker",
    [
        ("2025-12-01", "2026-01-05", "AAPL"),
        ("2026-01-06", "2026-01-05", "AAPL"),
        ("2026-01-03", "2026-01-06", "AAPL"),
        ("2026-01-03", "2026-01-05", "MSFT"),
    ],
)
def test_massive_continuation_cannot_change_symbol_or_expand_window(
    start: str,
    end: str,
    ticker: str,
) -> None:
    continuation = f"https://api.massive.com/v2/aggs/ticker/{ticker}/range/1/day/{start}/{end}?cursor=next"
    transport = ScriptedTransport([json_response(bars_payload(continuation))])
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request()
    )
    assert acquisition_result.error == FailureCode.PAGINATION_ERROR
    assert len(transport.requests) == 1


def test_massive_saturated_base_count_without_next_url_is_incomplete() -> None:
    payload = bars_payload()
    payload["queryCount"] = 5000
    transport = ScriptedTransport([json_response(payload)])
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request()
    )
    assert acquisition_result.error == FailureCode.INCOMPLETE
    assert (
        acquisition_result.page_count == 0
        and acquisition_result.attempt_count == 1
    )


def test_massive_rejects_duplicate_bar_dates_across_pages() -> None:
    continuation = "https://api.massive.com/v2/aggs/ticker/AAPL/range/1/day/2026-01-01/2026-01-05?cursor=next"
    transport = ScriptedTransport(
        [
            json_response(bars_payload(continuation)),
            json_response(bars_payload()),
        ]
    )
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request()
    )
    assert acquisition_result.error == FailureCode.PAGINATION_ERROR
    assert (
        acquisition_result.page_count == 1
        and acquisition_result.attempt_count == 2
    )


def test_massive_continuation_cannot_change_echoed_filters() -> None:
    continuation = "https://api.massive.com/v2/aggs/ticker/AAPL/range/1/day/2026-01-01/2026-01-05?cursor=next&adjusted=true"
    transport = ScriptedTransport([json_response(bars_payload(continuation))])
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request()
    )
    assert acquisition_result.error == FailureCode.PAGINATION_ERROR
    assert len(transport.requests) == 1


def test_sec_facts_tracks_record_counts_and_period_dates() -> None:
    observations = [
        {"end": "2025-12-31", "val": 123, "accn": "version-1"},
        {"end": "2026-03-31", "val": 456, "accn": "version-2"},
    ]
    concept = {"units": {"USD": observations}}
    payload = {"cik": 320193, "facts": {"us-gaap": {"Assets": concept}}}
    response = json_response(payload)
    transport = ScriptedTransport([response])
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_request(Provider.SEC_EDGAR, Scope.FINANCIAL_FACTS)
    )
    assert acquisition_result.traversal_complete
    inspection = acquisition_result.pages[0].inspection
    assert inspection.record_count == 2
    assert inspection.observed_start == date(2025, 12, 31)
    assert inspection.observed_end == date(2026, 3, 31)
    assert acquisition_result.attempts[0].response is response
