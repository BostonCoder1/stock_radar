"""Project operational metadata onto the fields safe to retain."""

from dataclasses import replace
from typing import Any, Iterator
import re
from urllib.parse import urlsplit

from stock_radar.ingestion.contracts.filing_record import (
    PRIMARY_FILING_DOCUMENT,
    is_sec_primary_document_url,
)
from stock_radar.ingestion.contracts.errors import PolicyError
from stock_radar.ingestion.contracts.http_requests import PageRequest
from stock_radar.ingestion.contracts.massive_reference import (
    TICKER_REFERENCE,
    validate_reference_page,
)
from stock_radar.ingestion.contracts.raw_capture import InvalidCaptureError

_DATE_OR_TIMESTAMP = r"(?:[0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{13})"
_ENDPOINTS = {
    "api.massive.com": re.compile(
        rf"/v2/aggs/ticker/(?P<identifier>[A-Z0-9][A-Z0-9.\-]{{0,31}})/range/1/day/"
        rf"{_DATE_OR_TIMESTAMP}/{_DATE_OR_TIMESTAMP}|/stocks/v1/(?:dividends|splits)"
    ),
    "financialmodelingprep.com": re.compile(
        r"/stable/(?:income-statement|balance-sheet-statement|"
        r"cash-flow-statement|key-metrics|ratios)"
    ),
    "data.sec.gov": re.compile(
        r"/(?:api/xbrl/companyfacts|submissions)/CIK"
        r"(?P<identifier>[0-9]{10})(?:-submissions-[0-9]{1,8})?\.json"
    ),
}
_MEDIA_TYPES = {"application/json", "text/html", "text/plain"}
_CONTENT_ENCODINGS = {"identity", "gzip", "deflate", "br"}
_DECIMAL = re.compile(r"[0-9]{1,18}")
_HTTP_DATE = re.compile(
    r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), [0-9]{2} "
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) [0-9]{4} "
    r"[0-9]{2}:[0-9]{2}:[0-9]{2} GMT"
)


def safe_page(page: PageRequest) -> PageRequest:
    """Retain approved routes and only the explicit reference date parameter."""
    if page.dataset == TICKER_REFERENCE:
        return _safe_reference(page)
    if page.dataset == PRIMARY_FILING_DOCUMENT:
        if page.original_url is not None or not is_sec_primary_document_url(
            page.url, page.identifier
        ):
            raise InvalidCaptureError(
                "invalid SEC Archives primary document endpoint"
            )
        return page
    return replace(
        page,
        url=_safe_url(page.url, page.identifier),
        original_url=(
            _safe_url(page.original_url, page.identifier)
            if page.original_url is not None
            else None
        ),
    )


def _safe_reference(page: PageRequest) -> PageRequest:
    try:
        validate_reference_page(page)
    except PolicyError:
        raise InvalidCaptureError(
            "invalid Massive dated reference endpoint"
        ) from None
    return page


def _safe_url(url: str, identifier: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        raise InvalidCaptureError("invalid page endpoint") from None
    route = _ENDPOINTS.get(parts.netloc)
    if parts.scheme != "https" or route is None:
        raise InvalidCaptureError("invalid page endpoint")
    origin = f"https://{parts.netloc}"
    path_match = route.fullmatch(parts.path)
    if path_match and path_match.groupdict().get("identifier") in (
        None,
        identifier,
    ):
        return origin + parts.path
    return origin


def safe_response_headers(
    headers: tuple[tuple[str, str], ...],
) -> tuple[tuple[str, str], ...]:
    """Only retain recognized header names and constrained values."""
    return tuple(
        (field, safe_value)
        for field, value in headers
        if (safe_value := _safe_header_value(field.lower(), value)) is not None
    )


def _safe_header_value(name: str, value: str) -> str | None:
    value = value.strip()
    if name == "content-type":
        media_type = value.partition(";")[0].strip().lower()
        return media_type if media_type in _MEDIA_TYPES else None
    if name == "content-encoding":
        encoding = value.lower()
        return encoding if encoding in _CONTENT_ENCODINGS else None
    if name in ("content-length", "retry-after") and _DECIMAL.fullmatch(value):
        return value
    if name == "retry-after" and _HTTP_DATE.fullmatch(value):
        return value
    return None


def iter_source_objects(value: object) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from iter_source_objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from iter_source_objects(child)
