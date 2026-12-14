"""SEC submissions history and company facts, using explicit CIK identities."""

import re
from stock_radar.ingestion.contracts.filing_record import (
    PRIMARY_FILING_DOCUMENT,
)
from collections.abc import Iterator, Mapping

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
    validate_response_envelope,
    decode_json_response,
    parse_record_date,
    require_json_object,
    require_record_objects,
)
from stock_radar.ingestion.contracts.provider_types import (
    Provider,
    Scope,
)
from stock_radar.ingestion.contracts.provider_config import ProviderConfig
from stock_radar.ingestion.contracts.ingestion_requests import ValidatedInput

HOST = "data.sec.gov"


class SecEdgarAdapter:
    """Resolve symbols only through an explicit caller-supplied source mapping."""

    max_requests_per_minute: int | None = 600
    provider = Provider.SEC_EDGAR

    def __init__(self, symbol_ciks: Mapping[str, str] | None = None) -> None:
        self._symbol_ciks = dict(symbol_ciks or {})
        if any(
            not isinstance(cik, str)
            or not re.fullmatch(r"[0-9]{10}", cik)
            or int(cik) == 0
            for cik in self._symbol_ciks.values()
        ):
            raise PolicyError(
                "SEC symbol mapping requires positive ten-digit CIKs"
            )

    def plan(self, validated_input: ValidatedInput) -> tuple[PageRequest, ...]:
        request = validated_input.request
        if request.primary_document is not None:
            return (_plan_primary_document(validated_input),)
        if any(symbol not in self._symbol_ciks for symbol in request.symbols):
            raise PolicyError("SEC symbols require an explicit CIK mapping")
        ciks = tuple(
            dict.fromkeys(
                request.ciks
                + tuple(
                    self._symbol_ciks[symbol] for symbol in request.symbols
                )
            )
        )
        return tuple(_build_company_page(cik, request.scope) for cik in ciks)

    def authenticate(
        self, page: PageRequest, config: ProviderConfig
    ) -> HttpRequest:
        if config.provider != self.provider or config.user_agent is None:
            raise PolicyError(
                "adapter requires matching provider authentication"
            )
        return HttpRequest(page, (("User-Agent", config.user_agent),))

    def inspect(
        self,
        page: PageRequest,
        response: HttpResponse,
        validated_input: ValidatedInput,
        previous: PageInspection | None = None,
    ) -> PageInspection:
        if validated_input.request.primary_document is not None:
            return self._inspect_document(page, response, validated_input)
        if page.dataset == "submissions_history":
            return inspect_submissions_history(page, response)
        if page.dataset == "companyfacts":
            envelope = require_json_object(decode_json_response(response))
            return _inspect_facts(envelope, page)
        return inspect_submissions_root(page, response)

    def _inspect_document(
        self,
        page: PageRequest,
        response: HttpResponse,
        validated_input: ValidatedInput,
    ) -> PageInspection:
        if (page,) != self.plan(validated_input):
            raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)
        validate_response_envelope(response, "text/html")
        if response.status != 200 or not response.body.strip():
            raise AcquisitionError(FailureCode.INCOMPLETE)
        return PageInspection((), 1)


def _plan_primary_document(validated_input: ValidatedInput) -> PageRequest:
    document = validated_input.request.primary_document
    if document is None or validated_input.config.max_attempts != 1:
        raise PolicyError(
            "primary document retrieval requires a target and one attempt"
        )
    return PageRequest(PRIMARY_FILING_DOCUMENT, document.cik, document.url)


def _build_company_page(cik: str, scope: Scope) -> PageRequest:
    if scope == Scope.FILINGS:
        return PageRequest(
            "submissions",
            cik,
            build_endpoint_url(HOST, f"/submissions/CIK{cik}.json"),
        )
    path = f"/api/xbrl/companyfacts/CIK{cik}.json"
    return PageRequest("companyfacts", cik, build_endpoint_url(HOST, path))


def inspect_submissions_root(
    page: PageRequest, response: HttpResponse
) -> PageInspection:
    envelope = require_json_object(decode_json_response(response))
    _validate_response_cik(envelope, page.identifier)
    filings = require_json_object(envelope.get("filings"))
    continuations = _build_history_pages(filings.get("files"), page.identifier)
    return _inspect_filings(
        require_json_object(filings.get("recent")), continuations
    )


def inspect_submissions_history(
    page: PageRequest, response: HttpResponse
) -> PageInspection:
    envelope = require_json_object(decode_json_response(response))
    inspection = _inspect_filings(envelope, ())
    _validate_history_descriptor(page, inspection)
    return inspection


def _validate_response_cik(envelope: dict[str, JsonValue], cik: str) -> None:
    value = envelope.get("cik")
    if type(value) not in (str, int) or str(value).zfill(10) != cik:
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)


def _inspect_facts(
    envelope: dict[str, JsonValue], page: PageRequest
) -> PageInspection:
    _validate_response_cik(envelope, page.identifier)
    facts = require_json_object(envelope.get("facts"))
    dates = tuple(
        parse_record_date(row.get("end"))
        for row in _iter_fact_observations(facts)
    )
    return PageInspection(
        (),
        len(dates),
        min(dates, default=None),
        max(dates, default=None),
        requested_window_verified=False,
    )


def _build_history_pages(
    value: JsonValue, cik: str
) -> tuple[PageRequest, ...]:
    files = require_record_objects(value)
    return tuple(_build_history_page(record, cik) for record in files)


def _build_history_page(record: dict[str, JsonValue], cik: str) -> PageRequest:
    name = record.get("name")
    if not isinstance(name, str) or not re.fullmatch(
        rf"CIK{cik}-submissions-[0-9]+\.json", name
    ):
        raise AcquisitionError(FailureCode.PAGINATION_ERROR)
    filing_from = parse_record_date(record.get("filingFrom"))
    filing_to = parse_record_date(record.get("filingTo"))
    if filing_from > filing_to:
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)
    return PageRequest(
        "submissions_history",
        cik,
        build_endpoint_url(HOST, f"/submissions/{name}"),
        _require_filing_count(record.get("filingCount")),
        filing_from=filing_from,
        filing_to=filing_to,
    )


def _inspect_filings(
    columns: dict[str, JsonValue],
    continuations: tuple[PageRequest, ...],
) -> PageInspection:
    accessions = columns.get("accessionNumber")
    filing_dates = columns.get("filingDate")
    if not isinstance(accessions, list) or not isinstance(filing_dates, list):
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)
    if any(
        not isinstance(column, list) or len(column) != len(accessions)
        for column in columns.values()
    ):
        raise AcquisitionError(FailureCode.INCOMPLETE)
    dates = tuple(parse_record_date(value) for value in filing_dates)
    return PageInspection(
        continuations,
        len(accessions),
        min(dates, default=None),
        max(dates, default=None),
        requested_window_verified=False,
    )


def _require_filing_count(value: JsonValue) -> int:
    """Require the provider's declared history count for completeness checks."""
    if type(value) is not int or value < 0:
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)
    return value


def _iter_fact_observations(
    facts: dict[str, JsonValue]
) -> Iterator[dict[str, JsonValue]]:
    """Traverse provider arrays only to measure coverage; preserve raw facts."""
    for namespace in facts.values():
        for concept in require_json_object(namespace).values():
            units = require_json_object(
                require_json_object(concept).get("units")
            )
            for rows in units.values():
                yield from require_record_objects(rows)


def _validate_history_descriptor(
    page: PageRequest, inspection: PageInspection
) -> None:
    """Check declared count and containment, without assuming continuous dates."""
    if inspection.record_count != page.expected_count:
        raise AcquisitionError(FailureCode.INCOMPLETE)
    if (
        page.filing_from is None
        or page.filing_to is None
        or (
            inspection.observed_start is not None
            and inspection.observed_start < page.filing_from
        )
        or (
            inspection.observed_end is not None
            and inspection.observed_end > page.filing_to
        )
    ):
        raise AcquisitionError(FailureCode.MALFORMED_RESPONSE)
