"""Exercise the authorized Massive dated reference route with scripted HTTP."""

from dataclasses import replace
from datetime import date, datetime, timezone
from hashlib import sha256
from pathlib import Path

import pytest
from acquisition_helpers import (
    FakeClock,
    ScriptedTransport,
    json_response,
    provider_config,
)

from stock_radar.ingestion.acquisition.workflow import Acquirer
from stock_radar.ingestion.adapters.massive_adapter import MassiveAdapter
from stock_radar.ingestion.contracts.acquisition_policy import (
    AcquisitionPolicy,
)
from stock_radar.ingestion.contracts.acquisition_results import (
    AcquisitionResult,
)
from stock_radar.ingestion.contracts.errors import FailureCode, PolicyError
from stock_radar.ingestion.contracts.ingestion_requests import (
    IngestionRequest,
    ValidatedInput,
)
from stock_radar.ingestion.contracts.massive_reference import (
    DatedTickerReference,
    parse_reference_date,
)
from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.contracts.raw_capture import InvalidCaptureError
from stock_radar.ingestion.policy.input_policy import validate_input
from stock_radar.ingestion.raw_capture.metadata import safe_page
from stock_radar.ingestion.raw_capture.sqlite_store import (
    SqliteRawStore,
    read_raw_archive,
)
from stock_radar.ingestion.raw_capture.workflow import capture_raw

FIRST = date(2025, 12, 1)
LAST = date(2026, 12, 9)
APPROVAL = "cohort-reference"
CREDENTIAL = "fixture-private-token"
AAPL = DatedTickerReference("AAPL", FIRST, APPROVAL)


def _request(target: DatedTickerReference) -> IngestionRequest:
    return IngestionRequest(
        target.authorization_id,
        target.request_id,
        Provider.MASSIVE,
        Scope.TICKER_REFERENCE,
        target.requested_date,
        target.requested_date,
        datetime(2026, 12, 11, tzinfo=timezone.utc),
        symbols=(target.symbol,),
        ticker_reference=target,
    )


def _validated(target: DatedTickerReference) -> ValidatedInput:
    config = replace(
        provider_config(Provider.MASSIVE, 1, 5), api_key=CREDENTIAL
    )
    return validate_input(_request(target), {Provider.MASSIVE: config})


def _target(symbol: str, day: date) -> DatedTickerReference:
    return DatedTickerReference(symbol, day, APPROVAL)


def _response(
    target: DatedTickerReference, **changes: object
) -> dict[str, object]:
    result = {
        "ticker": target.symbol,
        "type": "ETF" if target.symbol == "SPY" else "CS",
    }
    return {"status": "OK", "results": result | changes}


@pytest.mark.parametrize(
    "day", ["2026-02-30", "20261209", "2026-12-9", "2026-W01-1"]
)
def test_rejects_noncanonical_or_invalid_reference_dates(day: str) -> None:
    with pytest.raises(PolicyError):
        parse_reference_date(day)


@pytest.mark.parametrize("symbol", ["IBM", "aapl", "../AAPL"])
def test_rejects_tickers_outside_approved_cohort(symbol: str) -> None:
    with pytest.raises(PolicyError, match="approved cohort"):
        _target(symbol, FIRST)


@pytest.mark.parametrize(
    "changes",
    [
        {"run_id": "unapproved-run"},
        {"request_id": "different-target"},
        {"symbols": ("AMZN",)},
        {"symbols": ("AAPL", "AAPL")},
        {"end_date": LAST},
        {"ciks": ("0000320193",)},
    ],
)
def test_request_must_match_explicit_reference_authorization(
    changes: dict[str, object]
) -> None:
    with pytest.raises(PolicyError, match="approved target"):
        replace(_request(AAPL), **changes)


def test_reference_retry_budget_must_be_one() -> None:
    with pytest.raises(PolicyError, match="exactly one attempt"):
        validate_input(
            _request(AAPL),
            {Provider.MASSIVE: provider_config(Provider.MASSIVE, 2, 5)},
        )


@pytest.mark.parametrize(
    "url",
    [
        "http://api.massive.com/v3/reference/tickers/AAPL?date=2025-12-01",
        "https://other.example/v3/reference/tickers/AAPL?date=2025-12-01",
        "https://api.massive.com/v3/reference/tickers/AMZN?date=2025-12-01",
        "https://api.massive.com/v3/reference/tickers/AAPL/?date=2025-12-01",
        "https://api.massive.com/v3/reference/tickers/AAPL?date=2025-12-01&apiKey=fixture-private-token",
        "https://api.massive.com/v3/reference/tickers/AAPL?date=2025-12-01&date=2025-12-01",
        "https://api.massive.com/v3/reference/tickers/AAPL?date=2025-12-01#fragment",
    ],
)
def test_reference_endpoint_rejected_before_authentication_or_storage(
    url: str,
) -> None:
    page = replace(AAPL.page, url=url)
    with pytest.raises(PolicyError) as auth:
        MassiveAdapter().authenticate(page, _validated(AAPL).config)
    with pytest.raises(InvalidCaptureError) as raw:
        safe_page(page)
    assert CREDENTIAL not in str(auth.value) + str(raw.value)


@pytest.mark.parametrize(
    "fields",
    [
        {"ticker": "AMZN"},
        {"date": "2026-12-09"},
        {"primary_exchange": "NYSE American"},
        {"currency_name": "dollars"},
        {"share_class_figi": "invalid"},
        {"composite_figi": "invalid"},
        {"cik": "123"},
        {"active": "true"},
        {"list_date": "2025-02-30"},
        {"market": "crypto"},
        {"type": "invalid type"},
    ],
)
def test_reference_response_mismatches_fail_without_retry(
    fields: dict[str, object]
) -> None:
    transport = ScriptedTransport([json_response(_response(AAPL, **fields))])
    result = Acquirer(transport, clock=FakeClock()).acquire(_validated(AAPL))
    assert result.error is FailureCode.MALFORMED_RESPONSE
    assert result.attempt_count == len(transport.requests) == 1
    assert result.page_count == 0


def test_reference_rejects_continuation_and_non_etf_spy() -> None:
    spy = _target("SPY", FIRST)
    redirect = _response(AAPL) | {
        "next_url": "https://api.massive.com/v3/reference/tickers/AMZN"
    }
    transport = ScriptedTransport(
        [json_response(redirect), json_response(_response(spy, type="CS"))]
    )
    acquirer = Acquirer(transport, clock=FakeClock())
    for target in (AAPL, spy):
        assert (
            acquirer.acquire(_validated(target)).error
            is FailureCode.MALFORMED_RESPONSE
        )
    assert [item.page for item in transport.requests] == [AAPL.page, spy.page]


@pytest.mark.parametrize("include_cik", [True, False])
def test_response_context_requires_expected_cik(include_cik: bool) -> None:
    target = replace(
        AAPL,
        expected_mic="XNAS",
        expected_currency="USD",
        expected_security_type="CS",
        expected_cik="0000320193",
    )
    fields = {"primary_exchange": "XNAS", "currency_name": "usd"}
    if include_cik:
        fields["cik"] = "0000320193"
    response = json_response(_response(target, **fields))
    batch = Acquirer(ScriptedTransport([response])).acquire(_validated(target))
    assert batch.complete is include_cik
    if not include_cik:
        assert batch.error is FailureCode.MALFORMED_RESPONSE


def _cohort() -> tuple[DatedTickerReference, ...]:
    dates = (FIRST, LAST)
    common = (
        "AAPL",
        "AMZN",
        "CAT",
        "COST",
        "JPM",
        "MSFT",
        "NEE",
        "PG",
        "UNH",
        "SPY",
    )
    extra = (FIRST, date(2026, 6, 30), date(2026, 7, 1), LAST)
    return (
        *(_target(symbol, day) for symbol in common for day in dates),
        *(_target("XOM", day) for day in extra),
    )


def _capture_reference(
    store: SqliteRawStore, acquirer: Acquirer, target: DatedTickerReference
) -> AcquisitionResult:
    result = acquirer.acquire(_validated(target))
    receipt = capture_raw(result, store)
    assert result.complete and receipt.attempt_count == receipt.page_count == 1
    return result


def test_mock_cohort_exact_requests_budget_and_immutable_storage(
    tmp_path: Path,
) -> None:
    targets = _cohort()
    responses = [json_response(_response(target)) for target in targets]
    transport = ScriptedTransport(responses.copy())
    acquirer = Acquirer(transport, AcquisitionPolicy(max_pages=1), FakeClock())
    path = tmp_path / "mock-raw.sqlite"
    store = SqliteRawStore(path)
    for target in targets:
        _capture_reference(store, acquirer, target)
    with pytest.raises(PolicyError, match="exhausted or repeated"):
        acquirer.acquire(_validated(_target("AAPL", date(2026, 12, 8))))
    assert len(transport.requests) == 24
    assert len({item.page.url for item in transport.requests}) == 24
    for target, request, response in zip(
        targets, transport.requests, responses
    ):
        _check_reference_readback(
            store, target, request.page.url, response.body
        )
    assert len(read_raw_archive(path)) == 24
    assert CREDENTIAL.encode() not in path.read_bytes()


def _check_reference_readback(
    store: SqliteRawStore,
    target: DatedTickerReference,
    sent_url: str,
    original: bytes,
) -> None:
    expected = f"https://api.massive.com/v3/reference/tickers/{target.symbol}?date={target.requested_date}"
    batch = store.load_complete_batch(
        target.authorization_id, target.request_id
    )
    (payload,) = batch.payloads
    assert batch.request.ticker_reference == target
    assert sent_url == payload.reference.page.url == expected
    assert payload.response.body == original
    assert payload.reference.sha256 == sha256(original).hexdigest()
    assert payload.reference.byte_count == len(original)


def test_duplicate_scope_stops_before_second_attempt() -> None:
    transport = ScriptedTransport([json_response(_response(AAPL))])
    acquirer = Acquirer(transport)
    assert acquirer.acquire(_validated(AAPL)).complete
    with pytest.raises(PolicyError, match="exhausted or repeated"):
        acquirer.acquire(_validated(AAPL))
    assert len(transport.requests) == 1
