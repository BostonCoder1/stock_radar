"""Negative and boundary validation for acquisition-specific contracts."""

import pytest

from stock_radar.ingestion.contracts.acquisition_policy import (
    AcquisitionPolicy,
)
from stock_radar.ingestion.contracts.http_responses import HttpResponse


@pytest.mark.parametrize("max_pages", [0, -1, True, 1.5, "1"])
def test_acquisition_policy_rejects_invalid_page_budget(
    max_pages: object,
) -> None:
    with pytest.raises(ValueError, match="positive integer"):
        AcquisitionPolicy(max_pages=max_pages)


@pytest.mark.parametrize(
    "field",
    ["timeout_seconds", "initial_backoff_seconds", "max_retry_delay_seconds"],
)
@pytest.mark.parametrize(
    "value", [0, -1, True, "1", float("nan"), float("inf")]
)
def test_acquisition_policy_rejects_invalid_time_budgets(
    field: str, value: object
) -> None:
    with pytest.raises(ValueError, match="positive and finite"):
        AcquisitionPolicy(**{field: value})


def test_acquisition_policy_rejects_backoff_exceeding_delay_budget() -> None:
    with pytest.raises(ValueError, match="exceeds"):
        AcquisitionPolicy(initial_backoff_seconds=2, max_retry_delay_seconds=1)


@pytest.mark.parametrize("status", [True, 99, 600, "200"])
def test_http_response_validates_status(status: object) -> None:
    with pytest.raises(ValueError, match="HTTP status"):
        HttpResponse(status, (), b"{}")


@pytest.mark.parametrize(
    "headers", [[], (("key", 1),), (("one",),), ("invalid",)]
)
def test_http_response_headers_are_immutable_string_pairs(
    headers: object,
) -> None:
    with pytest.raises(ValueError, match="immutable string pairs"):
        HttpResponse(200, headers, b"{}")


@pytest.mark.parametrize(
    "body,complete", [(bytearray(b"{}"), True), ("{}", True), (b"{}", 1)]
)
def test_http_response_rejects_mutable_or_untyped_body(
    body: object, complete: object
) -> None:
    with pytest.raises(ValueError, match="bytes and a completion flag"):
        HttpResponse(200, (), body, complete)
