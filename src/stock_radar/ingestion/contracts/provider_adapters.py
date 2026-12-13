"""Typed interface for independent provider adapters."""

from typing import Protocol
from stock_radar.ingestion.contracts.provider_types import Provider
from stock_radar.ingestion.contracts.provider_config import ProviderConfig
from stock_radar.ingestion.contracts.ingestion_requests import ValidatedInput
from stock_radar.ingestion.contracts.http_requests import (
    PageRequest,
    HttpRequest,
)
from stock_radar.ingestion.contracts.http_responses import HttpResponse
from stock_radar.ingestion.contracts.acquisition_results import PageInspection


class Adapter(Protocol):
    """Provider-specific planning, authentication and envelope interpretation."""

    max_requests_per_minute: int | None
    provider: Provider

    def plan(
        self, validated_input: ValidatedInput
    ) -> tuple[PageRequest, ...]: ...

    def authenticate(
        self, page: PageRequest, config: ProviderConfig
    ) -> HttpRequest: ...

    def inspect(
        self,
        page: PageRequest,
        response: HttpResponse,
        validated_input: ValidatedInput,
        previous: PageInspection | None = None,
    ) -> PageInspection: ...
