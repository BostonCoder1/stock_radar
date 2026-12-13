"""Massive daily bars and corporate actions, with next_url traversal."""

from datetime import date, datetime, timezone
import re
from urllib.parse import parse_qsl, quote, urlsplit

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
    JsonValue,
    decode_json_response,
    parse_record_date,
    require_json_object,
    require_record_objects,
)
from stock_radar.ingestion.contracts.financial_fact import is_issuer_cik
from stock_radar.ingestion.contracts.massive_reference import (
    DatedTickerReference,
    TICKER_REFERENCE,
    parse_reference_date,
    validate_reference_page,
)
from stock_radar.ingestion.contracts.provider_types import (
    Provider,
    Scope,
)
from stock_radar.ingestion.contracts.provider_config import ProviderConfig
from stock_radar.ingestion.contracts.ingestion_requests import ValidatedInput

HOST = "api.massive.com"


class MassiveAdapter:
    """Keep Massive paths, credentials and pagination within this adapter."""

    max_requests_per_minute: int | None = None
    provider = Provider.MASSIVE

    def plan(self, validated_input: ValidatedInput) -> tuple[PageRequest, ...]:
        request = validated_input.request
        if request.ticker_reference is not None:
            return (request.ticker_reference.page,)
        return tuple(
            page
            for symbol in request.symbols
            for page in _plan_symbol_pages(symbol, validated_input)
        )

    def authenticate(
        self, page: PageRequest, config: ProviderConfig
    ) -> HttpRequest:
        if config.provider != self.provider or config.api_key is None:
            raise PolicyError(
                "adapter requires matching provider authentication"
            )
        if page.dataset == TICKER_REFERENCE:
            validate_reference_page(page)
        return HttpRequest(
            page, (("Authorization", f"Bearer {config.api_key}"),)
        )

    def inspect(
        self,
        page: PageRequest,
        response: HttpResponse,
        validated_input: ValidatedInput,
        previous: PageInspection | None = None,
    ) -> PageInspection:
        target = validated_input.request.ticker_reference
        if target is not None:
            return _inspect_reference(page, response, target)
        envelope = require_json_object(decode_json_response(response))
        _validate_response_status(envelope)
        records = _read_result_records(envelope)
        continuations = _build_continuation_pages(envelope, page)
        _validate_saturation(envelope, len(records), continuations)
        dates = _collect_observed_dates(page.dataset, records)
        _validate_date_coverage(dates, validated_input)
        _validate_page_order(page, dates, previous)
        _validate_source_identity(page, envelope, records)
        return PageInspection(
            continuations,
            len(records),
            min(dates, default=None),
            max(dates, default=None),
        )


def _inspect_reference(
    page: PageRequest, response: HttpResponse, target: DatedTickerReference
) -> PageInspection:
    if page != target.page or response.status != 200:
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)
    envelope = require_json_object(decode_json_response(response))
    _validate_response_status(envelope)
    result = require_json_object(envelope.get("results"))
    if (
        result.get("ticker") != target.symbol
        or envelope.get("next_url") is not None
    ):
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)
    _verify_reference_dates(envelope, result, target.requested_date)
    _verify_reference_attributes(result, target)
    return PageInspection((), 1, target.requested_date, target.requested_date)


def _verify_reference_dates(
    envelope: dict[str, JsonValue],
    result: dict[str, JsonValue],
    requested: date,
) -> None:
    try:
        for source in (envelope, result):
            for field in ("date", "as_of"):
                if (
                    field in source
                    and parse_reference_date(source[field]) != requested
                ):
                    raise PolicyError("reference date differs")
        if result.get("list_date") is not None:
            parse_reference_date(result["list_date"])
    except PolicyError:
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE) from None


def _verify_reference_code(
    value: JsonValue, pattern: str, expected: str | None = None
) -> None:
    if value is None and expected is None:
        return
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)
    if expected is not None and value.upper() != expected:
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)


def _verify_reference_attributes(
    result: dict[str, JsonValue], target: DatedTickerReference
) -> None:
    _verify_reference_code(
        result.get("primary_exchange"), r"[A-Z0-9]{4}", target.expected_mic
    )
    _verify_reference_code(
        result.get("currency_name"), r"[A-Za-z]{3}", target.expected_currency
    )
    security_type = result.get("type")
    expected_type = target.expected_security_type
    if target.symbol == "SPY" and security_type is not None:
        expected_type = "ETF"
    _verify_reference_code(
        security_type, r"[A-Z][A-Z0-9_]{0,15}", expected_type
    )
    for field in ("share_class_figi", "composite_figi"):
        _verify_reference_code(result.get(field), r"[A-Z0-9]{11}[0-9]")
    _verify_reference_listing(result, target.expected_cik)


def _verify_reference_listing(
    result: dict[str, JsonValue], expected_cik: str | None
) -> None:
    cik = result.get("cik")
    if (cik is not None and not is_issuer_cik(cik)) or (
        expected_cik is not None and cik != expected_cik
    ):
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)
    if "active" in result and type(result["active"]) is not bool:
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)
    if result.get("market") not in (None, "stocks") or result.get(
        "locale"
    ) not in (
        None,
        "us",
    ):
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)


def _plan_symbol_pages(
    symbol: str, validated_input: ValidatedInput
) -> tuple[PageRequest, ...]:
    request = validated_input.request
    start, end = request.start_date.isoformat(), request.end_date.isoformat()
    if request.scope == Scope.MARKET_PRICES:
        path = f"/v2/aggs/ticker/{quote(symbol, safe='')}/range/1/day/{start}/{end}"
        query = (("adjusted", "false"), ("sort", "asc"), ("limit", "5000"))
        return (
            PageRequest(
                "daily_bars", symbol, build_endpoint_url(HOST, path, query)
            ),
        )
    return tuple(
        _build_action_page(symbol, dataset, field, start, end)
        for dataset, field in (
            ("dividends", "ex_dividend_date"),
            ("splits", "execution_date"),
        )
    )


def _build_action_page(
    symbol: str, dataset: str, field: str, start: str, end: str
) -> PageRequest:
    query = (
        ("ticker", symbol),
        (f"{field}.gte", start),
        (f"{field}.lte", end),
        ("limit", "5000"),
        ("sort", f"{field}.asc"),
    )
    return PageRequest(
        dataset,
        symbol,
        build_endpoint_url(HOST, f"/stocks/v1/{dataset}", query),
    )


def _validate_response_status(envelope: dict[str, JsonValue]) -> None:
    if envelope.get("status") not in (None, "OK", "DELAYED"):
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)
    if "error" in envelope or "message" in envelope:
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)


def _read_result_records(
    envelope: dict[str, JsonValue]
) -> list[dict[str, JsonValue]]:
    if "results" not in envelope:
        if (
            type(envelope.get("resultsCount")) is int
            and envelope.get("resultsCount") == 0
            and envelope.get("status") == "OK"
        ):
            return []
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)
    records = require_record_objects(envelope["results"])
    if "resultsCount" in envelope and (
        type(envelope["resultsCount"]) is not int
        or envelope["resultsCount"] != len(records)
    ):
        raise AcquisitionError(FailureCode.INCOMPLETE)
    return records


def _build_continuation_pages(
    envelope: dict[str, JsonValue], page: PageRequest
) -> tuple[PageRequest, ...]:
    continuation = envelope.get("next_url")
    if continuation is None:
        return ()
    url = sanitize_continuation_url(continuation, page)
    _validate_continuation_path(url, page)
    return (
        PageRequest(
            page.dataset,
            page.identifier,
            url,
            original_url=page.original_url or page.url,
        ),
    )


def _collect_observed_dates(
    dataset: str, records: list[dict[str, JsonValue]]
) -> tuple[date, ...]:
    if dataset != "daily_bars":
        field = (
            "ex_dividend_date" if dataset == "dividends" else "execution_date"
        )
        return tuple(
            parse_record_date(record.get(field)) for record in records
        )
    return tuple(_parse_bar_date(record.get("t")) for record in records)


def _parse_bar_date(value: JsonValue) -> date:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)
    try:
        return datetime.fromtimestamp(value / 1000, timezone.utc).date()
    except (OverflowError, OSError, ValueError):
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE) from None


def _validate_date_coverage(
    dates: tuple[date, ...], validated_input: ValidatedInput
) -> None:
    """Date-filtered endpoints must return ordered, in-window observations."""
    request = validated_input.request
    if tuple(sorted(dates)) != dates or any(
        value < request.start_date or value > request.end_date
        for value in dates
    ):
        raise AcquisitionError(FailureCode.INCOMPLETE)


def _validate_source_identity(
    page: PageRequest,
    envelope: dict[str, JsonValue],
    records: list[dict[str, JsonValue]],
) -> None:
    if envelope.get("ticker", page.identifier) != page.identifier:
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)
    if any(
        record.get("ticker", page.identifier) != page.identifier
        for record in records
    ):
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)


def _validate_page_order(
    page: PageRequest,
    dates: tuple[date, ...],
    previous: PageInspection | None,
) -> None:
    """Ascending pages cannot move backward or repeat a daily bar date."""
    if previous is None or previous.observed_end is None or not dates:
        return
    if dates[0] < previous.observed_end or (
        page.dataset == "daily_bars" and dates[0] == previous.observed_end
    ):
        raise AcquisitionError(FailureCode.PAGINATION_ERROR)


def _validate_saturation(
    envelope: dict[str, JsonValue],
    count: int,
    continuations: tuple[PageRequest, ...],
) -> None:
    """A saturated base-aggregate query also requires a continuation."""
    query_count = envelope.get("queryCount", count)
    if type(query_count) is not int or query_count < 0:
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)
    if max(count, query_count) >= 5000 and not continuations:
        raise AcquisitionError(FailureCode.INCOMPLETE)


def _validate_continuation_path(url: str, page: PageRequest) -> None:
    """Massive may advance the aggregate start bound inside next_url paths."""
    current, candidate = urlsplit(page.url).path, urlsplit(url).path
    if current == candidate:
        return
    if page.dataset != "daily_bars":
        raise AcquisitionError(FailureCode.PAGINATION_ERROR)
    current_segments = current.split("/")
    continuation_segments = candidate.split("/")
    if (
        len(continuation_segments) != 10
        or continuation_segments[:8] != current_segments[:8]
        or continuation_segments[9] != current_segments[9]
    ):
        raise AcquisitionError(FailureCode.PAGINATION_ERROR)
    current_start_date, continuation_start_date, end_date = (
        _parse_path_bound_date(current_segments[8]),
        _parse_path_bound_date(continuation_segments[8]),
        _parse_path_bound_date(continuation_segments[9]),
    )
    if not current_start_date <= continuation_start_date <= end_date:
        raise AcquisitionError(FailureCode.PAGINATION_ERROR)


def _parse_path_bound_date(value: str) -> date:
    if value.isascii() and value.isdecimal() and len(value) <= 16:
        return _parse_bar_date(int(value))
    return parse_record_date(value)


def sanitize_continuation_url(value: JsonValue, page: PageRequest) -> str:
    """Require the same HTTPS origin and strip echoed Massive API keys."""
    if (
        not isinstance(value, str)
        or not value
        or any(ord(character) < 33 for character in value)
    ):
        raise AcquisitionError(FailureCode.PAGINATION_ERROR)
    try:
        _validate_continuation_origin(value, page.url)
        candidate = urlsplit(value)
        _validate_continuation_filters(value, page.original_url or page.url)
        query = sorted(
            (key, item)
            for key, item in parse_qsl(candidate.query, keep_blank_values=True)
            if key.lower() != "apikey"
        )
    except ValueError:
        raise AcquisitionError(FailureCode.PAGINATION_ERROR) from None
    return build_endpoint_url(candidate.netloc, candidate.path, tuple(query))


def _validate_continuation_origin(value: str, current_url: str) -> None:
    current, candidate = urlsplit(current_url), urlsplit(value)
    if (
        candidate.scheme != "https"
        or candidate.netloc != current.netloc
        or candidate.fragment
        or candidate.username is not None
    ):
        raise AcquisitionError(FailureCode.PAGINATION_ERROR)


def _validate_continuation_filters(value: str, original_url: str) -> None:
    """An echoed filter cannot change the requested acquisition scope."""
    original = _read_unique_query(original_url)
    candidate = _read_unique_query(value)
    if any(
        candidate[key] != item
        for key, item in original.items()
        if key in candidate and key != "cursor"
    ):
        raise AcquisitionError(FailureCode.PAGINATION_ERROR)


def _read_unique_query(url: str) -> dict[str, str]:
    """Reject ambiguous repeated parameters instead of discarding values."""
    parameters: dict[str, str] = {}
    for key, value in parse_qsl(urlsplit(url).query, keep_blank_values=True):
        if key in parameters and parameters[key] != value:
            raise AcquisitionError(FailureCode.PAGINATION_ERROR)
        parameters[key] = value
    return parameters
