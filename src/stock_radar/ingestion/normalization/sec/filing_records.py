"""Normalize verified SEC submissions pages without assigning PIT status."""

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
from sys import maxsize

from stock_radar.ingestion.contracts.filing_record import (
    FILING_RECORD_SCHEMA_VERSION,
    SUBMISSIONS,
    SUBMISSIONS_HISTORY,
    FilingRecord,
    FilingRecordLineage,
    filing_document_url,
    is_filing_accession,
    is_filing_form,
    is_primary_document,
    parse_filing_acceptance,
)
from stock_radar.ingestion.contracts.filing_record_results import (
    FilingRecordIssueCode,
    FilingRecordMappingIssue,
    FilingRecordNormalizationResult,
)
from stock_radar.ingestion.contracts.financial_fact import is_issuer_cik
from stock_radar.ingestion.contracts.http_requests import PageRequest
from stock_radar.ingestion.contracts.normalization_results import (
    InvalidNormalizationBatchError,
)
from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.contracts.raw_capture import (
    CommittedRawBatch,
    CommittedRawPayload,
    RawRunStatus,
)
from stock_radar.ingestion.raw_capture.sqlite_store import SqliteRawStore

SUBMISSIONS_URL = "https://data.sec.gov/submissions/"
DATE_PATTERN = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
REQUIRED_COLUMNS = ("accessionNumber", "filingDate", "form")
OPTIONAL_COLUMNS = ("reportDate", "acceptanceDateTime", "primaryDocument")


@dataclass(frozen=True, slots=True)
class _JsonInteger:
    token: str


@dataclass(frozen=True, slots=True)
class _FilingFields:
    accession: str
    form: str
    filed: date
    reported: date | None
    accepted: datetime | None
    acceptance_evidence: str | None
    document: str | None


class _MappingError(ValueError):
    def __init__(self, code: FilingRecordIssueCode, field_name: str) -> None:
        super().__init__(code.value)
        self.code = code
        self.field_name = field_name


def normalize_sec_filing_records(
    store: SqliteRawStore, run_id: str, request_id: str
) -> FilingRecordNormalizationResult:
    """Normalize only after the durable SQLite handoff verifies capture."""
    if type(store) is not SqliteRawStore:
        raise TypeError("production normalization requires a SqliteRawStore")
    return _normalize_batch(
        SqliteRawStore.load_complete_batch(store, run_id, request_id)
    )


def normalize_sec_filing_records_fixture(
    batch: CommittedRawBatch,
) -> FilingRecordNormalizationResult:
    """Map synthetic fixtures without establishing durable provenance."""
    return _normalize_batch(batch)


def _normalize_batch(
    batch: CommittedRawBatch,
) -> FilingRecordNormalizationResult:
    _validate_batch(batch)
    records: list[FilingRecord] = []
    issues: list[FilingRecordMappingIssue] = []
    history: set[PageRequest] = set()
    for payload in batch.payloads:
        for outcome in _map_page(payload, history):
            if isinstance(outcome, FilingRecord):
                records.append(outcome)
            else:
                issues.append(outcome)
    return FilingRecordNormalizationResult(tuple(records), tuple(issues))


def _validate_batch(batch: CommittedRawBatch) -> None:
    if not isinstance(batch, CommittedRawBatch) or not _is_complete(batch):
        raise InvalidNormalizationBatchError(
            "complete SEC filings capture required"
        )
    last_ordinal = 0
    seen_ids: set[str] = set()
    seen_pages: set[tuple[str, str, str]] = set()
    for payload in batch.payloads:
        _validate_payload(batch, payload, last_ordinal)
        ref = payload.reference
        page_identity = (ref.page.dataset, ref.page.identifier, ref.page.url)
        if ref.raw_payload_id in seen_ids or page_identity in seen_pages:
            raise InvalidNormalizationBatchError("repeated submissions page")
        seen_ids.add(ref.raw_payload_id)
        seen_pages.add(page_identity)
        last_ordinal = ref.attempt_ordinal


def _is_complete(batch: CommittedRawBatch) -> bool:
    request, receipt = batch.request, batch.receipt
    return (
        request.provider is receipt.source is Provider.SEC_EDGAR
        and request.scope is Scope.FILINGS
        and (request.run_id, request.request_id)
        == (receipt.run_id, receipt.request_id)
        and receipt.status is RawRunStatus.COMPLETE
        and receipt.traversal_complete is True
        and receipt.requested_window_verified is True
        and receipt.error_code is None
        and not receipt.pending
        and isinstance(batch.payloads, tuple)
        and 0
        < len(batch.payloads)
        == receipt.page_count
        <= receipt.attempt_count
    )


def _validate_payload(
    batch: CommittedRawBatch, payload: CommittedRawPayload, last_ordinal: int
) -> None:
    ref = payload.reference
    request = batch.request
    if (
        (ref.source, ref.run_id, ref.request_id)
        != (request.provider, request.run_id, request.request_id)
        or ref.raw_payload_id not in batch.receipt.raw_payload_ids
        or not last_ordinal
        < ref.attempt_ordinal
        <= batch.receipt.attempt_count
        or not is_issuer_cik(ref.page.identifier)
        or ref.page.dataset not in (SUBMISSIONS, SUBMISSIONS_HISTORY)
    ):
        raise InvalidNormalizationBatchError(
            "invalid submissions payload lineage"
        )
    if not request.symbols and ref.page.identifier not in request.ciks:
        raise InvalidNormalizationBatchError(
            "payload issuer was not requested"
        )
    _verify_response(payload)


def _verify_response(payload: CommittedRawPayload) -> None:
    ref, response = payload.reference, payload.response
    if (
        not response.body_complete
        or not 200 <= response.status < 300
        or ref.byte_count != len(response.body)
        or ref.sha256 != sha256(response.body).hexdigest()
    ):
        raise InvalidNormalizationBatchError(
            "invalid submissions response evidence"
        )


def _map_page(
    payload: CommittedRawPayload,
    history: set[PageRequest],
    accession: str | None = None,
) -> Iterator[FilingRecord | FilingRecordMappingIssue]:
    ref = payload.reference
    try:
        envelope = _decode(payload.response.body)
        if ref.page.dataset == SUBMISSIONS:
            columns, descriptors = _root_page(envelope, ref.page)
            history.update(descriptors)
        else:
            columns = _history_page(envelope, ref.page, history)
    except _MappingError as error:
        yield FilingRecordMappingIssue(
            error.code, ref.raw_payload_id, field_name=error.field_name
        )
        return
    yield from _map_filing_rows(columns, payload, accession)


def _map_filing_rows(
    columns: dict[str, list[object]],
    payload: CommittedRawPayload,
    accession: str | None,
) -> Iterator[FilingRecord | FilingRecordMappingIssue]:
    for index, value in enumerate(columns["accessionNumber"]):
        if accession is None or accession == value:
            yield _map_row(columns, index, payload)


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(value: str) -> object:
    raise ValueError("invalid JSON constant")


def _decode(body: bytes) -> dict[str, object]:
    try:
        value = json.loads(
            body.decode("utf-8"),
            object_pairs_hook=_unique_fields,
            parse_int=_JsonInteger,
            parse_constant=_reject_constant,
        )
    except (ValueError, RecursionError):
        raise _MappingError(
            FilingRecordIssueCode.MALFORMED_PAYLOAD, "body"
        ) from None
    return _object(value, "body")


def _object(value: object, field: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise _MappingError(FilingRecordIssueCode.MALFORMED_PAYLOAD, field)
    return value


def _bounded_integer(value: object, maximum: int) -> int | None:
    if not isinstance(value, _JsonInteger):
        return None
    if len(value.token.removeprefix("-")) > len(str(maximum)):
        return None
    number = int(value.token)
    return number if 0 <= number <= maximum else None


def _require_cik(value: object, expected: str) -> None:
    if isinstance(value, _JsonInteger):
        number = _bounded_integer(value, 9_999_999_999)
        value = str(number) if number else None
    if not (
        isinstance(value, str)
        and re.fullmatch(r"[0-9]{1,10}", value)
        and value.zfill(10) == expected
    ):
        raise _MappingError(FilingRecordIssueCode.ISSUER_CIK_MISMATCH, "cik")


def _root_page(
    envelope: dict[str, object], page: PageRequest
) -> tuple[dict[str, list[object]], tuple[PageRequest, ...]]:
    _require_cik(envelope.get("cik"), page.identifier)
    if page.url != SUBMISSIONS_URL + f"CIK{page.identifier}.json":
        raise _MappingError(FilingRecordIssueCode.ISSUER_CIK_MISMATCH, "cik")
    filings = _object(envelope.get("filings"), "filings")
    recent = _object(filings.get("recent"), "recent")
    return _aligned_columns(recent), _descriptors(
        filings.get("files"), page.identifier
    )


def _descriptors(value: object, cik: str) -> tuple[PageRequest, ...]:
    if not isinstance(value, list):
        raise _MappingError(
            FilingRecordIssueCode.UNVERIFIED_HISTORY_DESCRIPTOR, "files"
        )
    descriptors = tuple(_descriptor(item, cik) for item in value)
    if len({descriptor.url for descriptor in descriptors}) != len(descriptors):
        raise _MappingError(
            FilingRecordIssueCode.UNVERIFIED_HISTORY_DESCRIPTOR, "files"
        )
    return descriptors


def _descriptor(value: object, cik: str) -> PageRequest:
    descriptor = _object(value, "files")
    name = descriptor.get("name")
    count = _bounded_integer(descriptor.get("filingCount"), maxsize)
    if (
        not isinstance(name, str)
        or not re.fullmatch(rf"CIK{cik}-submissions-[0-9]+\.json", name)
        or count is None
    ):
        raise _MappingError(
            FilingRecordIssueCode.UNVERIFIED_HISTORY_DESCRIPTOR, "files"
        )
    first, last = _descriptor_dates(descriptor)
    return PageRequest(
        SUBMISSIONS_HISTORY,
        cik,
        SUBMISSIONS_URL + name,
        count,
        filing_from=first,
        filing_to=last,
    )


def _descriptor_dates(value: dict[str, object]) -> tuple[date, date]:
    first = _calendar_date(value.get("filingFrom"))
    last = _calendar_date(value.get("filingTo"))
    if first is None or last is None or first > last:
        raise _MappingError(
            FilingRecordIssueCode.UNVERIFIED_HISTORY_DESCRIPTOR, "files"
        )
    return first, last


def _history_page(
    envelope: dict[str, object], page: PageRequest, history: set[PageRequest]
) -> dict[str, list[object]]:
    if "cik" in envelope:
        _require_cik(envelope["cik"], page.identifier)
    if page not in history:
        raise _MappingError(
            FilingRecordIssueCode.UNVERIFIED_HISTORY_DESCRIPTOR, "files"
        )
    columns = _aligned_columns(
        {key: value for key, value in envelope.items() if key != "cik"}
    )
    if len(columns["accessionNumber"]) != page.expected_count:
        raise _MappingError(
            FilingRecordIssueCode.UNVERIFIED_HISTORY_DESCRIPTOR, "files"
        )
    return columns


def _aligned_columns(values: dict[str, object]) -> dict[str, list[object]]:
    accessions = values.get("accessionNumber")
    if not isinstance(accessions, list):
        raise _MappingError(
            FilingRecordIssueCode.MISALIGNED_COLUMNS, "accessionNumber"
        )
    columns: dict[str, list[object]] = {}
    for name in (*REQUIRED_COLUMNS, *OPTIONAL_COLUMNS):
        if name not in values and name in OPTIONAL_COLUMNS:
            continue
        column = values.get(name)
        if not isinstance(column, list) or len(column) != len(accessions):
            raise _MappingError(FilingRecordIssueCode.MISALIGNED_COLUMNS, name)
        columns[name] = column
    _validate_extra_columns(values, len(accessions))
    return columns


def _validate_extra_columns(values: dict[str, object], row_count: int) -> None:
    if any(
        not isinstance(column, list) or len(column) != row_count
        for column in values.values()
    ):
        raise _MappingError(
            FilingRecordIssueCode.MISALIGNED_COLUMNS, "columns"
        )


def _map_row(
    columns: dict[str, list[object]], index: int, payload: CommittedRawPayload
) -> FilingRecord | FilingRecordMappingIssue:
    ref = payload.reference
    try:
        fields = _parse_row(
            {name: values[index] for name, values in columns.items()}, ref.page
        )
    except _MappingError as error:
        return FilingRecordMappingIssue(
            error.code, ref.raw_payload_id, index, error.field_name
        )
    lineage = FilingRecordLineage(
        ref.source,
        ref.run_id,
        ref.request_id,
        ref.raw_payload_id,
        ref.retrieved_at,
        ref.page.dataset,
        index,
    )
    return _build_record(ref.page.identifier, fields, lineage)


def _invalid_field(name: str) -> _MappingError:
    return _MappingError(FilingRecordIssueCode.INVALID_FIELD, name)


def _calendar_date(value: object) -> date | None:
    if not isinstance(value, str) or not re.fullmatch(DATE_PATTERN, value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _parse_row(row: dict[str, object], page: PageRequest) -> _FilingFields:
    accession, form = row["accessionNumber"], row["form"]
    if not isinstance(accession, str) or not is_filing_accession(accession):
        raise _invalid_field("accessionNumber")
    if not isinstance(form, str) or not is_filing_form(form):
        raise _invalid_field("form")
    filed = _filing_date(row["filingDate"], page)
    accepted, evidence = _acceptance(row.get("acceptanceDateTime"))
    return _FilingFields(
        accession,
        form,
        filed,
        _report_date(row.get("reportDate")),
        accepted,
        evidence,
        _document(row.get("primaryDocument")),
    )


def _filing_date(value: object, page: PageRequest) -> date:
    filed = _calendar_date(value)
    if filed is None:
        raise _invalid_field("filingDate")
    if page.dataset == SUBMISSIONS_HISTORY:
        # Page admission already matched these bounds to the root descriptor.
        first, last = page.filing_from, page.filing_to
        if first is None or last is None or not first <= filed <= last:
            raise _invalid_field("filingDate")
    return filed


def _report_date(value: object) -> date | None:
    if value is None or value == "":
        return None
    parsed = _calendar_date(value)
    if parsed is None:
        raise _invalid_field("reportDate")
    return parsed


def _acceptance(value: object) -> tuple[datetime | None, str | None]:
    try:
        return parse_filing_acceptance(value)
    except ValueError:
        raise _invalid_field("acceptanceDateTime") from None


def _document(value: object) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not is_primary_document(value):
        raise _invalid_field("primaryDocument")
    return value


def _build_record(
    cik: str, fields: _FilingFields, lineage: FilingRecordLineage
) -> FilingRecord:
    key = _digest(("sec/submissions/record/v1", cik, fields.accession))
    return FilingRecord(
        issuer_cik=cik,
        accession_number=fields.accession,
        form_type=fields.form,
        filing_date=fields.filed,
        report_date=fields.reported,
        accepted_at=fields.accepted,
        acceptance_evidence=fields.acceptance_evidence,
        primary_document=fields.document,
        document_url=(
            filing_document_url(cik, fields.accession, fields.document)
            if fields.document is not None
            else None
        ),
        source_record_key=key,
        source_revision_fingerprint=_fingerprint(key, fields),
        schema_version=FILING_RECORD_SCHEMA_VERSION,
        lineage=lineage,
    )


def _fingerprint(key: str, fields: _FilingFields) -> str:
    return _digest(
        (
            "sec/submissions/revision/v1",
            key,
            fields.form,
            fields.filed.isoformat(),
            (
                fields.reported.isoformat()
                if fields.reported is not None
                else None
            ),
            (
                fields.accepted.isoformat()
                if fields.accepted is not None
                else fields.acceptance_evidence
            ),
            fields.document,
        )
    )


def _digest(parts: tuple[str | None, ...]) -> str:
    return (
        "v1:"
        + sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()
    )
