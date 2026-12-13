"""Direct provider authentication, planning and configuration contracts."""

from urllib.parse import parse_qs, urlsplit

import pytest
from acquisition_helpers import validated_request

from stock_radar.ingestion.adapters.fmp_adapter import FmpAdapter
from stock_radar.ingestion.adapters.massive_adapter import MassiveAdapter
from stock_radar.ingestion.adapters.sec_edgar_adapter import SecEdgarAdapter
from stock_radar.ingestion.contracts.errors import PolicyError
from stock_radar.ingestion.contracts.provider_adapters import Adapter
from stock_radar.ingestion.contracts.provider_types import Provider, Scope


@pytest.mark.parametrize(
    "provider,scope,adapter",
    [
        (Provider.MASSIVE, Scope.MARKET_PRICES, MassiveAdapter()),
        (Provider.FMP, Scope.FUNDAMENTALS, FmpAdapter()),
        (Provider.SEC_EDGAR, Scope.FILINGS, SecEdgarAdapter()),
    ],
)
def test_authentication_is_provider_specific_and_redacted(
    provider: Provider,
    scope: Scope,
    adapter: Adapter,
) -> None:
    validated_input = validated_request(provider, scope)
    page = adapter.plan(validated_input)[0]
    wire_request = adapter.authenticate(page, validated_input.config)
    if provider == Provider.MASSIVE:
        assert wire_request.headers == (
            ("Authorization", "Bearer test-only-key"),
        )
    elif provider == Provider.FMP:
        assert wire_request.secret_query == (("apikey", "test-only-key"),)
    else:
        assert wire_request.headers == (
            ("User-Agent", "StockRadar contact@example.org"),
        )
    assert "test-only-key" not in repr(wire_request)
    assert "contact@example.org" not in repr(wire_request)
    assert "apikey" not in page.url.lower()


def test_fmp_plans_statements_and_metrics_for_both_reporting_frequencies() -> (
    None
):
    pages = FmpAdapter().plan(
        validated_request(Provider.FMP, Scope.FUNDAMENTALS)
    )
    assert len(pages) == 10
    assert {page.dataset for page in pages} == {
        f"{dataset}:{period}"
        for dataset in (
            "income-statement",
            "balance-sheet-statement",
            "cash-flow-statement",
            "key-metrics",
            "ratios",
        )
        for period in ("annual", "quarter")
    }
    assert all(
        parse_qs(urlsplit(page.url).query)["limit"] == ["1000"]
        for page in pages
    )


def test_massive_corporate_action_plan_uses_requested_dates() -> None:
    validated_input = validated_request(
        Provider.MASSIVE, Scope.CORPORATE_ACTIONS
    )
    pages = MassiveAdapter().plan(validated_input)
    assert [page.dataset for page in pages] == ["dividends", "splits"]
    for page, field in zip(pages, ("ex_dividend_date", "execution_date")):
        query = parse_qs(urlsplit(page.url).query)
        assert query[f"{field}.gte"] == ["2026-01-01"]
        assert query[f"{field}.lte"] == ["2026-01-05"]
        assert query["ticker"] == ["AAPL"]


@pytest.mark.parametrize("cik", ["1", "0000000000", "invalid", 320193])
def test_sec_rejects_invalid_configured_cik_mapping(cik: object) -> None:
    with pytest.raises(PolicyError, match="ten-digit CIKs"):
        SecEdgarAdapter({"AAPL": cik})


@pytest.mark.parametrize(
    "adapter,provider,scope",
    [
        (MassiveAdapter(), Provider.FMP, Scope.FUNDAMENTALS),
        (FmpAdapter(), Provider.SEC_EDGAR, Scope.FILINGS),
        (SecEdgarAdapter(), Provider.MASSIVE, Scope.MARKET_PRICES),
    ],
)
def test_adapters_reject_mismatched_authentication(
    adapter: Adapter,
    provider: Provider,
    scope: Scope,
) -> None:
    handoff = validated_request(provider, scope)
    page = MassiveAdapter().plan(validated_request())[0]
    with pytest.raises(PolicyError, match="matching provider"):
        adapter.authenticate(page, handoff.config)
