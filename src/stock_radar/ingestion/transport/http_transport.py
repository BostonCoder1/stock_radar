"""Injectable HTTP boundary with an explicit opt-in live implementation."""

from http.client import HTTPResponse, IncompleteRead
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import (
    HTTPRedirectHandler,
    Request,
    build_opener as build_opener,
)

from stock_radar.ingestion.contracts.http_requests import HttpRequest
from stock_radar.ingestion.contracts.http_responses import HttpResponse


class TransportError(OSError):
    """Retryable connection failure with no received HTTP response."""


class Transport(Protocol):
    """Mockable HTTP transport; implementations must not expose credentials."""

    def send(self, request: HttpRequest, timeout: float) -> HttpResponse:
        """Return original bytes or raise a sanitized TransportError."""
        ...


class _RejectRedirects(HTTPRedirectHandler):
    """Prevent cross-origin redirects from forwarding provider credentials."""

    def redirect_request(
        self,
        request: Request,
        response: object,
        code: int,
        message: str,
        headers: object,
        new_url: str,
    ) -> None:
        return None


class UrllibTransport:
    """Live transport stays disabled until the caller explicitly enables it."""

    def __init__(self, *, allow_live: bool = False) -> None:
        self._allow_live = allow_live is True
        self._opener = build_opener(_RejectRedirects())

    def send(self, request: HttpRequest, timeout: float) -> HttpResponse:
        if not self._allow_live:
            raise PermissionError("live API access requires explicit approval")
        wire_request = _build_wire_request(request)
        try:
            response = self._opener.open(wire_request, timeout=timeout)
        except HTTPError as failure:
            return _read_http_response(failure)
        except (URLError, OSError, ValueError):
            raise TransportError("HTTP connection failed") from None
        return _read_http_response(response)


def _build_wire_request(request: HttpRequest) -> Request:
    """Attach secret query fields only at the final HTTP boundary."""
    url = request.page.url
    if request.secret_query:
        separator = "&" if "?" in url else "?"
        url += separator + urlencode(request.secret_query)
    headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
    headers.update(request.headers)
    return Request(url, headers=headers, method="GET")


def _read_http_response(response: HTTPResponse | HTTPError) -> HttpResponse:
    """Retain known status, headers and exposed bytes even if reading fails."""
    with response:
        headers = tuple(response.headers.items())
        status = response.getcode()
        if status is None:
            raise TransportError("HTTP response has no status")
        try:
            body = response.read()
        except IncompleteRead as failure:
            return HttpResponse(status, headers, failure.partial, False)
        except (OSError, ValueError):
            return HttpResponse(status, headers, b"", False)
        return HttpResponse(status, headers, body)
