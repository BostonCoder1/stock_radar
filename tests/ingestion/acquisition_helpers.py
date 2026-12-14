"""Synthetic HTTP and clock fixtures shared by acquisition tests."""

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from stock_radar.ingestion.contracts.http_requests import HttpRequest
from stock_radar.ingestion.contracts.http_responses import HttpResponse
from stock_radar.ingestion.transport.http_transport import TransportError
from stock_radar.ingestion.contracts.ingestion_requests import (
    IngestionRequest,
    ValidatedInput,
)
from stock_radar.ingestion.contracts.provider_types import (
    Provider,
    Scope,
)
from stock_radar.ingestion.contracts.provider_config import ProviderConfig
from stock_radar.ingestion.policy.input_policy import validate_input


@dataclass
class FakeClock:
    elapsed: float = 0.0
    sleeps: list[float] = field(default_factory=list)

    def monotonic(self) -> float:
        return self.elapsed

    def now(self) -> datetime:
        return datetime(2026, 1, 5, tzinfo=timezone.utc) + timedelta(
            seconds=self.elapsed
        )

    def sleep(self, seconds: float) -> None:
        assert seconds >= 0
        self.sleeps.append(seconds)
        self.elapsed += seconds


@dataclass
class ScriptedTransport:
    responses: list[HttpResponse | TransportError]
    requests: list[HttpRequest] = field(default_factory=list)
    timeouts: list[float] = field(default_factory=list)

    def send(self, request: HttpRequest, timeout: float) -> HttpResponse:
        self.requests.append(request)
        self.timeouts.append(timeout)
        assert self.responses, "unexpected external request"
        response = self.responses.pop(0)
        if isinstance(response, TransportError):
            raise response
        return response


def json_response(payload: object, status: int = 200) -> HttpResponse:
    body = json.dumps(payload).encode()
    return HttpResponse(status, (("Content-Type", "application/json"),), body)


def validated_request(
    provider: Provider = Provider.MASSIVE,
    scope: Scope = Scope.MARKET_PRICES,
    attempts: int = 3,
    rate: int = 60,
) -> ValidatedInput:
    request = IngestionRequest(
        "run-2",
        "request-2",
        provider,
        scope,
        date(2026, 1, 1),
        date(2026, 1, 5),
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        symbols=() if provider == Provider.SEC_EDGAR else ("AAPL",),
        ciks=("320193",) if provider == Provider.SEC_EDGAR else (),
    )
    config = provider_config(provider, attempts, rate)
    return validate_input(request, {provider: config})


def provider_config(
    provider: Provider, attempts: int, rate: int
) -> ProviderConfig:
    """Build synthetic authentication appropriate for the selected provider."""
    return ProviderConfig(
        provider,
        rate,
        max_attempts=attempts,
        api_key=None if provider == Provider.SEC_EDGAR else "test-only-key",
        user_agent=(
            "StockRadar contact@example.org"
            if provider == Provider.SEC_EDGAR
            else None
        ),
    )


def bars_payload(next_url: str | None = None) -> dict[str, object]:
    payload: dict[str, object] = {
        "status": "OK",
        "resultsCount": 1,
        "results": [{"t": 1767312000000, "o": 1, "c": 2}],
    }
    if next_url is not None:
        payload["next_url"] = next_url
    return payload


def filing_columns() -> dict[str, list[str]]:
    return {
        "accessionNumber": ["0000320193-26-000001"],
        "filingDate": ["2026-01-02"],
    }


def submissions_payload() -> dict[str, object]:
    return {
        "cik": "0000320193",
        "filings": {"recent": filing_columns(), "files": []},
    }
