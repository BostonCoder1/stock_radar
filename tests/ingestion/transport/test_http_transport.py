"""Exercise urllib behavior with a mocked opener and no live API access."""

from email.message import Message
from http.client import IncompleteRead
from io import BytesIO
from unittest.mock import Mock
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.response import addinfourl

import pytest

from stock_radar.ingestion.contracts.http_requests import (
    HttpRequest,
    PageRequest,
)
from stock_radar.ingestion.transport.http_transport import (
    TransportError,
    UrllibTransport,
    _RejectRedirects,
)


@pytest.fixture
def opener(monkeypatch: pytest.MonkeyPatch) -> Mock:
    mock_opener = Mock()
    monkeypatch.setattr(
        "stock_radar.ingestion.transport.http_transport.build_opener",
        Mock(return_value=mock_opener),
    )
    return mock_opener


def http_response(body: bytes = b'{"results": []}') -> addinfourl:
    headers = Message()
    headers["Content-Type"] = "application/json"
    headers["Content-Length"] = str(len(body))
    return addinfourl(
        BytesIO(body), headers, "https://api.massive.com/example", 200
    )


def test_live_transport_is_disabled_by_default(opener: Mock) -> None:
    request = HttpRequest(
        PageRequest("test", "AAPL", "https://api.massive.com/example")
    )
    with pytest.raises(PermissionError, match="explicit approval"):
        UrllibTransport().send(request, 10)
    opener.open.assert_not_called()


def test_mocked_live_transport_encodes_secret_query_and_preserves_bytes(
    opener: Mock,
) -> None:
    response = http_response(b' {"results": []} \n')
    opener.open.return_value = response
    page = PageRequest(
        "income-statement",
        "AAPL",
        "https://financialmodelingprep.com/stable/income-statement?symbol=AAPL",
    )
    request = HttpRequest(page, secret_query=(("apikey", "test-only&key"),))
    evidence = UrllibTransport(allow_live=True).send(request, 12)
    wire_request = opener.open.call_args.args[0]
    assert evidence.body == b' {"results": []} \n'
    assert evidence.status == 200 and evidence.body_complete
    assert parse_qs(urlsplit(wire_request.full_url).query)["apikey"] == [
        "test-only&key"
    ]
    assert wire_request.get_header("Accept-encoding") == "identity"
    assert opener.open.call_args.kwargs["timeout"] == 12
    assert response.closed


@pytest.mark.parametrize("status", [302, 403, 429, 503])
def test_http_errors_are_returned_as_evidence_not_discarded(
    opener: Mock, status: int
) -> None:
    headers = Message()
    headers["Content-Type"] = "application/json"
    body = BytesIO(b'{"error":"test-only error"}')
    opener.open.side_effect = HTTPError(
        "https://api.massive.com/example", status, "error", headers, body
    )
    request = HttpRequest(
        PageRequest("test", "AAPL", "https://api.massive.com/example")
    )
    response = UrllibTransport(allow_live=True).send(request, 10)
    assert response.status == status
    assert response.body == b'{"error":"test-only error"}'
    assert body.closed


def test_truncated_http_response_preserves_partial_entity_bytes(
    opener: Mock,
) -> None:
    response = http_response()
    response.read = Mock(side_effect=IncompleteRead(b'{"partial":', 10))
    opener.open.return_value = response
    request = HttpRequest(
        PageRequest("test", "AAPL", "https://api.massive.com/example")
    )
    evidence = UrllibTransport(allow_live=True).send(request, 10)
    assert evidence.body == b'{"partial":'
    assert not evidence.body_complete
    assert response.closed


@pytest.mark.parametrize(
    "error", [URLError("test-only-secret"), TimeoutError("test-only-secret")]
)
def test_connection_errors_are_sanitized(opener: Mock, error: OSError) -> None:
    opener.open.side_effect = error
    request = HttpRequest(
        PageRequest("test", "AAPL", "https://api.massive.com/example")
    )
    with pytest.raises(
        TransportError, match="HTTP connection failed"
    ) as failure:
        UrllibTransport(allow_live=True).send(request, 10)
    assert "test-only-secret" not in str(failure.value)
    assert failure.value.__suppress_context__


def test_response_read_errors_are_sanitized_and_closed(opener: Mock) -> None:
    response = http_response()
    response.read = Mock(side_effect=OSError("test-only-secret"))
    opener.open.return_value = response
    request = HttpRequest(
        PageRequest("test", "AAPL", "https://api.massive.com/example")
    )
    evidence = UrllibTransport(allow_live=True).send(request, 10)
    assert evidence.status == 200 and not evidence.body_complete
    assert evidence.body == b""
    assert "test-only-secret" not in repr(evidence)
    assert response.closed


def test_redirect_handler_never_forwards_requests() -> None:
    handler = _RejectRedirects()
    assert (
        handler.redirect_request(
            Mock(), Mock(), 302, "redirect", {}, "https://evil.example"
        )
        is None
    )
