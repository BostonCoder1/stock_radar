"""FMP stable historical statements, metrics and ratios; no invented cursor API."""

from stock_radar.ingestion.contracts.errors import (
    AcquisitionError,
    FailureCode,
    PolicyError,
)
from stock_radar.ingestion.contracts.http_requests import (
    HttpRequest,
    PageRequest,
)
from stock_radar.ingestion.contracts.http_responses import HttpResponse
from stock_radar.ingestion.contracts.acquisition_results import PageInspection
from stock_radar.ingestion.transport.request_urls import build_endpoint_url
from stock_radar.ingestion.acquisition.response_validation import (
    decode_json_response,
    parse_record_date,
    require_record_objects,
)
from stock_radar.ingestion.contracts.provider_types import Provider
from stock_radar.ingestion.contracts.provider_config import ProviderConfig
from stock_radar.ingestion.contracts.ingestion_requests import ValidatedInput

HOST = "financialmodelingprep.com"
RECORD_LIMIT = 1000
DATASETS = (
    "income-statement",
    "balance-sheet-statement",
    "cash-flow-statement",
    "key-metrics",
    "ratios",
)


class FmpAdapter:
    """Acquire annual and quarterly fundamentals with explicit limit checks."""

    max_requests_per_minute: int | None = None
    provider = Provider.FMP

    def plan(self, validated_input: ValidatedInput) -> tuple[PageRequest, ...]:
        return tuple(
            _build_fundamentals_page(symbol, dataset, period)
            for symbol in validated_input.request.symbols
            for dataset in DATASETS
            for period in ("annual", "quarter")
        )

    def authenticate(
        self, page: PageRequest, config: ProviderConfig
    ) -> HttpRequest:
        if config.provider != self.provider or config.api_key is None:
            raise PolicyError(
                "adapter requires matching provider authentication"
            )
        return HttpRequest(page, secret_query=(("apikey", config.api_key),))

    def inspect(
        self,
        page: PageRequest,
        response: HttpResponse,
        validated_input: ValidatedInput,
        previous: PageInspection | None = None,
    ) -> PageInspection:
        records = require_record_objects(decode_json_response(response))
        if any(record.get("symbol") != page.identifier for record in records):
            raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)
        dates = tuple(
            parse_record_date(record.get("date")) for record in records
        )
        if len(records) >= RECORD_LIMIT:
            raise AcquisitionError(FailureCode.INCOMPLETE)
        return PageInspection(
            (),
            len(records),
            min(dates, default=None),
            max(dates, default=None),
            requested_window_verified=False,
        )


def _build_fundamentals_page(
    symbol: str, dataset: str, period: str
) -> PageRequest:
    query = (
        ("symbol", symbol),
        ("period", period),
        ("limit", str(RECORD_LIMIT)),
    )
    return PageRequest(
        f"{dataset}:{period}",
        symbol,
        build_endpoint_url(HOST, f"/stable/{dataset}", query),
    )
