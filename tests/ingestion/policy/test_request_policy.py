"""Deterministic request policy tests using synthetic authentication only."""

from dataclasses import FrozenInstanceError
from datetime import date, datetime, timedelta, timezone

# Any is intentional: negative tests pass malformed values across contracts.
from typing import Any

import pytest

from stock_radar.ingestion.contracts.ingestion_requests import (
    IngestionRequest,
    ValidatedInput,
)
from stock_radar.ingestion.contracts.errors import PolicyError
from stock_radar.ingestion.contracts.filing_record import SecPrimaryDocument
from stock_radar.ingestion.contracts.massive_reference import (
    DatedTickerReference,
)
from stock_radar.ingestion.contracts.provider_types import (
    Provider,
    Scope,
)
from stock_radar.ingestion.contracts.provider_config import ProviderConfig
from stock_radar.ingestion.policy.provider_policy import allowed_scopes
from stock_radar.ingestion.policy.input_policy import validate_input


def make_request(**changes: Any) -> IngestionRequest:
    request_fields = dict(
        run_id="run-1",
        request_id="request-1",
        provider="massive",
        scope="market_prices",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 1, 2),
        symbols=("AAPL",),
        cutoff=datetime(2026, 1, 2, 23, tzinfo=timezone.utc),
    )
    if changes.get("scope") == Scope.PRIMARY_FILING_DOCUMENT:
        target = SecPrimaryDocument(
            "0000320193", "0000320193-26-000026", "report.htm"
        )
        request_fields.update(
            symbols=(), ciks=(target.cik,), primary_document=target
        )
    request_fields.update(changes)
    return IngestionRequest(**request_fields)


def _authorized_request(provider: Provider, scope: Scope) -> IngestionRequest:
    if scope is not Scope.TICKER_REFERENCE:
        return make_request(provider=provider, scope=scope)
    target = DatedTickerReference("AAPL", date(2026, 1, 1), "run-1")
    return make_request(
        provider=provider,
        scope=scope,
        request_id=target.request_id,
        end_date=target.requested_date,
        ticker_reference=target,
    )


@pytest.fixture
def api_key() -> str:
    return "test-only-credential"


@pytest.fixture
def massive_config(api_key: str) -> ProviderConfig:
    return ProviderConfig(Provider.MASSIVE, 60, api_key=api_key)


# Expectations are independent of the production scope matrix.
AUTHORIZED = {
    Provider.MASSIVE: {
        Scope.MARKET_PRICES,
        Scope.CORPORATE_ACTIONS,
        Scope.TICKER_REFERENCE,
    },
    Provider.FMP: {Scope.FUNDAMENTALS},
    Provider.SEC_EDGAR: {
        Scope.FILINGS,
        Scope.FINANCIAL_FACTS,
        Scope.PRIMARY_FILING_DOCUMENT,
    },
}


@pytest.mark.parametrize("provider", list(Provider))
@pytest.mark.parametrize("scope", list(Scope))
def test_source_scope_matrix(
    provider: Provider, scope: Scope, api_key: str
) -> None:
    if scope not in AUTHORIZED[provider]:
        with pytest.raises(PolicyError, match="scope is not authorized"):
            make_request(provider=provider, scope=scope)
        return
    authentication = (
        dict(user_agent="StockRadar contact@example.org")
        if provider == Provider.SEC_EDGAR
        else dict(api_key=api_key)
    )
    attempts = 1 if scope is Scope.TICKER_REFERENCE else 3
    config = ProviderConfig(
        provider, 60, max_attempts=attempts, **authentication
    )
    ingestion_request = _authorized_request(provider, scope)
    validated_input = validate_input(ingestion_request, {provider: config})
    assert validated_input.request is ingestion_request
    assert validated_input.config is config
    assert ingestion_request.provider is provider
    assert ingestion_request.scope is scope


@pytest.mark.parametrize(
    "provider",
    ["yahoo", "yfinance", "Yahoo Finance", "polygon", "other", "", None],
)
def test_unsupported_provider(provider: Any, api_key: str) -> None:
    with pytest.raises(PolicyError, match="unsupported provider"):
        make_request(provider=provider)
    with pytest.raises(PolicyError, match="unsupported provider"):
        ProviderConfig(provider, 60, api_key=api_key)


def test_canonical_identifiers_are_detached_from_input_lists() -> None:
    symbols = ["AAPL", "AAPL", "BRK.B"]
    ciks = ["320193", "0000320193"]
    ingestion_request = make_request(symbols=symbols, ciks=ciks)
    symbols.append("MSFT")
    ciks.clear()
    assert ingestion_request.symbols == ("AAPL", "BRK.B")
    assert ingestion_request.ciks == ("0000320193",)


@pytest.mark.parametrize("scope", [Scope.FILINGS, Scope.FINANCIAL_FACTS])
def test_sec_cik_only(scope: Scope) -> None:
    ingestion_request = make_request(
        provider="sec_edgar", scope=scope, symbols=(), ciks=("1",)
    )
    assert ingestion_request.ciks == ("0000000001",)
    assert ingestion_request.symbols == ()


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"symbols": (), "ciks": ()}, "symbols or CIKs"),
        ({"symbols": "AAPL"}, "list or tuple"),
        ({"symbols": ("aapl",)}, "invalid symbols"),
        ({"symbols": ("../AAPL",)}, "invalid symbols"),
        ({"symbols": ("A" * 33,)}, "invalid symbols"),
        ({"ciks": ("0",)}, "CIK must be positive"),
        ({"ciks": ("12345678901",)}, "invalid ciks"),
        ({"ciks": (123,)}, "invalid ciks"),
        ({"ciks": ("١",)}, "invalid ciks"),
        ({"run_id": ""}, "invalid run_id"),
        ({"run_id": "A" * 129}, "invalid run_id"),
        ({"request_id": "bad id"}, "invalid request_id"),
        ({"scope": "unknown"}, "unsupported scope"),
        ({"start_date": date(2026, 1, 3)}, "window is reversed"),
        ({"start_date": "2026-01-01"}, "window requires date"),
        ({"end_date": "2026-01-02"}, "window requires date"),
        ({"end_date": datetime(2026, 1, 2)}, "window requires date"),
        ({"cutoff": datetime(2026, 1, 2)}, "timezone-aware"),
        ({"cutoff": "2026-01-02"}, "timezone-aware"),
        ({"symbols": (), "ciks": ("1",)}, "require symbols"),
    ],
)
def test_invalid_request(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(PolicyError, match=message):
        make_request(**changes)


def test_identifier_upper_boundaries() -> None:
    ingestion_request = make_request(
        run_id="A" * 128,
        request_id="Z" * 128,
        symbols=("A" * 32,),
        ciks=("9999999999",),
    )
    assert len(ingestion_request.run_id) == 128
    assert len(ingestion_request.request_id) == 128
    assert ingestion_request.symbols == ("A" * 32,)
    assert ingestion_request.ciks == ("9999999999",)


@pytest.mark.parametrize("start, end", [(1, 1), (1, 2), (1, 3), (3, 4)])
def test_window_is_independent_of_cutoff(
    start: int, end: int, massive_config: ProviderConfig
) -> None:
    ingestion_request = make_request(
        start_date=date(2026, 1, start),
        end_date=date(2026, 1, end),
        cutoff=datetime(2026, 1, 3, 1, tzinfo=timezone(timedelta(hours=3))),
    )
    validated_input = validate_input(
        ingestion_request, {Provider.MASSIVE: massive_config}
    )
    assert validated_input.request.start_date == date(2026, 1, start)
    assert validated_input.request.end_date == date(2026, 1, end)
    expected_cutoff = datetime(2026, 1, 2, 22, tzinfo=timezone.utc)
    assert ingestion_request.cutoff == expected_cutoff
    assert ingestion_request.cutoff.tzinfo is timezone.utc


@pytest.mark.parametrize("provider", [Provider.MASSIVE, Provider.FMP])
def test_api_authentication(provider: Provider, api_key: str) -> None:
    config = ProviderConfig(provider, 1, api_key=api_key, max_attempts=1)
    assert config.api_key == api_key
    assert config.user_agent is None
    assert config.requests_per_minute == config.max_attempts == 1
    assert api_key not in repr(config)


@pytest.mark.parametrize("provider", [Provider.MASSIVE, Provider.FMP])
@pytest.mark.parametrize("key", [None, "", " ", 123])
def test_invalid_api_key(provider: Provider, key: Any) -> None:
    with pytest.raises(PolicyError, match="API key is required"):
        ProviderConfig(provider, 60, api_key=key)


@pytest.mark.parametrize("provider", [Provider.MASSIVE, Provider.FMP])
def test_api_provider_rejects_sec_auth(
    provider: Provider, api_key: str
) -> None:
    with pytest.raises(PolicyError, match="API key is required"):
        ProviderConfig(
            provider, 60, user_agent="StockRadar contact@example.org"
        )
    with pytest.raises(PolicyError, match="specific to SEC"):
        ProviderConfig(provider, 60, api_key=api_key, user_agent="StockRadar")


def test_sec_authentication_handoff() -> None:
    config = ProviderConfig(
        "sec_edgar", 60, user_agent="StockRadar contact@example.org"
    )
    ingestion_request = make_request(
        provider="sec_edgar", scope="filings", symbols=(), ciks=("1",)
    )
    assert config.api_key is None
    assert config.user_agent == "StockRadar contact@example.org"
    validated_input = validate_input(ingestion_request, {"sec_edgar": config})
    assert validated_input.config is config


@pytest.mark.parametrize("agent", [None, "", " ", 123])
def test_invalid_sec_user_agent(agent: Any) -> None:
    with pytest.raises(PolicyError, match="SEC user-agent is required"):
        ProviderConfig("sec_edgar", 60, user_agent=agent)


@pytest.mark.parametrize("key", ["test-only-credential", "", " ", 123])
def test_sec_rejects_api_key(key: Any) -> None:
    with pytest.raises(PolicyError, match="not an API key"):
        ProviderConfig(
            "sec_edgar",
            60,
            api_key=key,
            user_agent="StockRadar contact@example.org",
        )


@pytest.mark.parametrize("name", ["requests_per_minute", "max_attempts"])
@pytest.mark.parametrize("value", [0, -1, True, 1.5, "3", None])
def test_invalid_execution_budget(name: str, value: Any, api_key: str) -> None:
    configuration_fields = dict(
        provider="massive", requests_per_minute=60, api_key=api_key
    )
    configuration_fields[name] = value
    message = f"{name} must be a positive integer"
    with pytest.raises(PolicyError, match=message):
        ProviderConfig(**configuration_fields)


@pytest.mark.parametrize("kind", ["missing", "mismatch", "yahoo", "untyped"])
def test_configuration_selection_fails_closed(
    kind: str, massive_config: ProviderConfig, api_key: str
) -> None:
    configs = {
        "missing": {},
        "mismatch": {"massive": ProviderConfig("fmp", 60, api_key=api_key)},
        "yahoo": {"massive": massive_config, "yahoo": massive_config},
        "untyped": {"massive": None},
    }
    with pytest.raises(PolicyError):
        validate_input(make_request(), configs[kind])


@pytest.mark.parametrize("configs", [None, [], "massive"])
def test_configuration_requires_mapping(configs: Any) -> None:
    with pytest.raises(PolicyError, match="must be a mapping"):
        validate_input(make_request(), configs)


def test_untyped_request_rejected(massive_config: ProviderConfig) -> None:
    with pytest.raises(PolicyError, match="typed request is required"):
        validate_input({}, {"massive": massive_config})


@pytest.mark.parametrize("invalid_field", ["request", "config", "provider"])
def test_handoff_validation(
    invalid_field: str, massive_config: ProviderConfig, api_key: str
) -> None:
    ingestion_request = {} if invalid_field == "request" else make_request()
    config = None if invalid_field == "config" else massive_config
    if invalid_field == "provider":
        config = ProviderConfig("fmp", 60, api_key=api_key)
    with pytest.raises(PolicyError):
        ValidatedInput(ingestion_request, config)


@pytest.mark.parametrize("contract", ["request", "config", "handoff"])
def test_contracts_are_frozen(
    contract: str, massive_config: ProviderConfig
) -> None:
    ingestion_request = make_request()
    models = {
        "request": ingestion_request,
        "config": massive_config,
        "handoff": ValidatedInput(ingestion_request, massive_config),
    }
    fields = {
        "request": "run_id",
        "config": "max_attempts",
        "handoff": "request",
    }
    with pytest.raises(FrozenInstanceError):
        setattr(models[contract], fields[contract], None)


@pytest.mark.parametrize("provider", list(Provider))
def test_allowed_scopes_matches_authorized_matrix(provider: Provider) -> None:
    scopes = allowed_scopes(provider)
    assert scopes == AUTHORIZED[provider]
    assert isinstance(scopes, frozenset)


@pytest.mark.parametrize("provider", ["yahoo", "polygon", "other", None])
def test_allowed_scopes_rejects_unauthorized_provider(provider: Any) -> None:
    with pytest.raises(PolicyError, match="unsupported provider"):
        allowed_scopes(provider)


@pytest.mark.parametrize(
    "cutoff",
    [
        datetime.min.replace(tzinfo=timezone(timedelta(hours=1))),
        datetime.max.replace(tzinfo=timezone(timedelta(hours=-1))),
    ],
)
def test_cutoff_rejects_utc_overflow(cutoff: datetime) -> None:
    with pytest.raises(PolicyError, match="UTC datetime range"):
        make_request(cutoff=cutoff)


@pytest.mark.parametrize(
    "cutoff",
    [
        datetime.min.replace(tzinfo=timezone.utc),
        datetime.max.replace(tzinfo=timezone.utc),
    ],
)
def test_cutoff_accepts_representable_utc_limits(cutoff: datetime) -> None:
    assert make_request(cutoff=cutoff).cutoff == cutoff


@pytest.mark.parametrize("provider", list(Provider))
@pytest.mark.parametrize("control", ["\r", "\n", "\x00", "\t", "\x7f"])
def test_authentication_rejects_control_characters(
    provider: Provider,
    control: str,
) -> None:
    credential = f"test-only{control}credential"
    authentication = (
        {"user_agent": credential}
        if provider == Provider.SEC_EDGAR
        else {"api_key": credential}
    )
    with pytest.raises(PolicyError, match="control characters") as failure:
        ProviderConfig(provider, 60, **authentication)
    assert credential not in str(failure.value)


def test_sec_identification_is_redacted_from_handoff_repr() -> None:
    user_agent = "StockRadar contact@example.org"
    config = ProviderConfig(Provider.SEC_EDGAR, 60, user_agent=user_agent)
    ingestion_request = make_request(provider="sec_edgar", scope="filings")
    handoff = validate_input(ingestion_request, {Provider.SEC_EDGAR: config})
    assert user_agent not in repr(config)
    assert user_agent not in repr(handoff)
    assert handoff.config.user_agent == user_agent
