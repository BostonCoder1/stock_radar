"""Validate HTTP JSON envelopes and inspect source coverage field types."""

import json
from datetime import date
from typing import TypeAlias, cast

from stock_radar.ingestion.contracts.errors import (
    AcquisitionError,
    FailureCode,
)
from stock_radar.ingestion.contracts.http_responses import HttpResponse

JsonValue: TypeAlias = (
    "None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]"
)


def decode_json_response(response: HttpResponse) -> JsonValue:
    """Reject incomplete or non-JSON envelopes without changing raw bytes."""
    validate_response_envelope(response, "application/json")
    try:
        return cast(
            JsonValue,
            json.loads(
                response.body,
                parse_constant=_reject_nonstandard_constant,
                object_pairs_hook=_unique_json_object,
            ),
        )
    except (ValueError, UnicodeError, RecursionError):
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE) from None


def _reject_nonstandard_constant(value: str) -> None:
    """JSON NaN and Infinity are not valid provider envelopes."""
    raise ValueError("nonstandard JSON constant")


def require_json_object(value: JsonValue) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)
    return value


def require_record_objects(value: JsonValue) -> list[dict[str, JsonValue]]:
    if not isinstance(value, list) or any(
        not isinstance(row, dict) for row in value
    ):
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)
    return cast(list[dict[str, JsonValue]], value)


def parse_record_date(value: JsonValue) -> date:
    """Read a date for coverage checks, without transforming source records."""
    if not isinstance(value, str):
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE) from None


def _validate_content_length(response: HttpResponse) -> None:
    """Reject malformed lengths and received-body truncation."""
    value = response.header("content-length")
    if value is None:
        return
    if not value.isascii() or not value.isdecimal() or len(value) > 20:
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)
    if int(value) != len(response.body):
        raise AcquisitionError(FailureCode.INCOMPLETE)


def _unique_json_object(
    pairs: list[tuple[str, JsonValue]]
) -> dict[str, JsonValue]:
    """Duplicate envelope fields are ambiguous and must not overwrite evidence."""
    json_object: dict[str, JsonValue] = {}
    for key, value in pairs:
        if key in json_object:
            raise ValueError("duplicate JSON field")
        json_object[key] = value
    return json_object


def validate_response_envelope(
    response: HttpResponse, media_type: str
) -> None:
    """Validate framing and media type separately from JSON syntax."""
    content_type = (
        (response.header("content-type") or "").split(";")[0].strip()
    )
    if not response.body_complete:
        raise AcquisitionError(FailureCode.INCOMPLETE)
    if content_type.lower() != media_type:
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)
    if (
        response.header("content-encoding") or "identity"
    ).lower() != "identity":
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)
    _validate_content_length(response)
