"""Test SEC submissions mapping with synthetic fixture batches."""

import json
from dataclasses import replace
from datetime import date, datetime, timezone
from hashlib import sha256

import pytest
from acquisition_helpers import validated_request

from stock_radar.ingestion.contracts.filing_record_results import (
    FilingRecordIssueCode,
    FilingRecordMappingIssue,
    FilingRecordNormalizationResult,
)
from stock_radar.ingestion.contracts.http_requests import PageRequest
from stock_radar.ingestion.contracts.http_responses import HttpResponse
from stock_radar.ingestion.contracts.normalization_results import (
    InvalidNormalizationBatchError,
)
from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.contracts.raw_capture import (
    CommittedRawBatch,
    CommittedRawPayload,
    RawPayloadRef,
    RawRunReceipt,
    RawRunStatus,
)
from stock_radar.ingestion.normalization.sec.filing_records import (
    normalize_sec_filing_records_fixture,
)

CIK = "0000320193"
ACCESSION = "0000123456-25-000001"
NOW = datetime(2026, 1, 5, tzinfo=timezone.utc)
BASE = "https://data.sec.gov/submissions/"
NAME = f"CIK{CIK}-submissions-001.json"
ROOT = PageRequest("submissions", CIK, BASE + f"CIK{CIK}.json")
ARCHIVE = PageRequest(
    "submissions_history",
    CIK,
    BASE + NAME,
    1,
    filing_from=date(2025, 1, 1),
    filing_to=date(2025, 12, 31),
)
DESCRIPTOR = {
    "name": NAME,
    "filingCount": 1,
    "filingFrom": "2025-01-01",
    "filingTo": "2025-12-31",
}
REQUEST = validated_request(Provider.SEC_EDGAR, Scope.FILINGS).request


def _columns(**fields: object) -> dict[str, list[object]]:
    return {
        "accessionNumber": [ACCESSION],
        "form": ["10-K"],
        "filingDate": ["2025-11-01"],
        **{name: [value] for name, value in fields.items()},
    }


def _root(
    columns: dict[str, list[object]], *files: object, cik: object = 320193
) -> dict[str, object]:
    return {"cik": cik, "filings": {"recent": columns, "files": list(files)}}


def _payload(
    page: PageRequest, source: object, ordinal: int
) -> CommittedRawPayload:
    body = source if isinstance(source, bytes) else json.dumps(source).encode()
    ref = RawPayloadRef(
        f"payload-{ordinal}",
        sha256(body).hexdigest(),
        len(body),
        REQUEST.provider,
        REQUEST.run_id,
        REQUEST.request_id,
        ordinal,
        page,
        NOW,
    )
    return CommittedRawPayload(ref, HttpResponse(200, (), body))


def _batch(*pages: tuple[PageRequest, object]) -> CommittedRawBatch:
    payloads = tuple(
        _payload(page, source, index)
        for index, (page, source) in enumerate(pages, start=1)
    )
    receipt = RawRunReceipt(
        REQUEST.run_id,
        REQUEST.request_id,
        REQUEST.provider,
        "fixture",
        len(pages),
        len(pages),
        RawRunStatus.COMPLETE,
        NOW,
        True,
        True,
        None,
        (),
        tuple(payload.reference.raw_payload_id for payload in payloads),
    )
    return CommittedRawBatch(REQUEST, receipt, payloads)


def _normalize(
    *pages: tuple[PageRequest, object]
) -> FilingRecordNormalizationResult:
    return normalize_sec_filing_records_fixture(_batch(*pages))


@pytest.fixture
def recent_and_historical() -> FilingRecordNormalizationResult:
    recent = _columns(
        reportDate="2025-09-27", acceptanceDateTime="2025-11-01T23:00:00-04:00"
    )
    older = dict(reversed(list(recent.items())))
    older["acceptanceDateTime"] = ["2025-11-02T03:00:00Z"]
    return _normalize((ROOT, _root(recent, DESCRIPTOR)), (ARCHIVE, older))


def test_recent_and_historical_rows_share_content(
    recent_and_historical: FilingRecordNormalizationResult,
) -> None:
    result = recent_and_historical
    assert result.issues == ()
    first, second = result.records
    assert first.issuer_cik == CIK and first.accession_number == ACCESSION
    assert first.filing_date == date(2025, 11, 1) < REQUEST.start_date
    assert first.report_date == date(2025, 9, 27)
    assert first.accepted_at == datetime(2025, 11, 2, 3, tzinfo=timezone.utc)
    assert first.source_record_key == second.source_record_key
    assert (
        first.source_revision_fingerprint == second.source_revision_fingerprint
    )
    assert first.available_at is second.available_at is None


def test_recent_and_historical_rows_keep_distinct_lineage(
    recent_and_historical: FilingRecordNormalizationResult,
) -> None:
    first, second = recent_and_historical.records
    assert (first.lineage.dataset, second.lineage.dataset) == (
        ROOT.dataset,
        ARCHIVE.dataset,
    )
    assert (first.lineage.raw_payload_id, second.lineage.raw_payload_id) == (
        "payload-1",
        "payload-2",
    )
    assert first.lineage.row_index == second.lineage.row_index == 0
    assert first.lineage.ingested_at == second.lineage.ingested_at == NOW


@pytest.mark.parametrize(
    "cik", [None, False, 0, "0000000000", "３２０１９３", "320194"]
)
def test_root_cik_requires_positive_ascii_identity(cik: object) -> None:
    result = _normalize((ROOT, _root(_columns(), cik=cik)))
    assert result.records == ()
    assert result.issues == (
        FilingRecordMappingIssue(
            FilingRecordIssueCode.ISSUER_CIK_MISMATCH,
            "payload-1",
            field_name="cik",
        ),
    )


@pytest.mark.parametrize(
    "descriptor", [None, {**DESCRIPTOR, "filingCount": 2}]
)
def test_archive_requires_matching_root_descriptor(descriptor: object) -> None:
    files = () if descriptor is None else (descriptor,)
    result = _normalize(
        (ROOT, _root(_columns(), *files)), (ARCHIVE, _columns())
    )
    assert len(result.records) == 1
    assert result.issues == (
        FilingRecordMappingIssue(
            FilingRecordIssueCode.UNVERIFIED_HISTORY_DESCRIPTOR,
            "payload-2",
            field_name="files",
        ),
    )


@pytest.mark.parametrize(
    ("descriptors", "code"),
    [
        (
            (DESCRIPTOR, {**DESCRIPTOR, "extra": "SECRET"}),
            FilingRecordIssueCode.UNVERIFIED_HISTORY_DESCRIPTOR,
        ),
        (("SECRET",), FilingRecordIssueCode.MALFORMED_PAYLOAD),
        (
            ({**DESCRIPTOR, "name": "SECRET.json"},),
            FilingRecordIssueCode.UNVERIFIED_HISTORY_DESCRIPTOR,
        ),
        (
            ({**DESCRIPTOR, "filingCount": "1", "extra": "SECRET"},),
            FilingRecordIssueCode.UNVERIFIED_HISTORY_DESCRIPTOR,
        ),
    ],
    ids=["duplicate", "non-object", "invalid-filename", "string-count"],
)
def test_invalid_archive_descriptors_produce_sanitized_page_issues(
    descriptors: tuple[object, ...], code: FilingRecordIssueCode
) -> None:
    result = _normalize(
        (ROOT, _root(_columns(), *descriptors)), (ARCHIVE, _columns())
    )
    assert result.records == ()
    assert result.issues == (
        FilingRecordMappingIssue(code, "payload-1", field_name="files"),
        FilingRecordMappingIssue(
            FilingRecordIssueCode.UNVERIFIED_HISTORY_DESCRIPTOR,
            "payload-2",
            field_name="files",
        ),
    )
    assert "SECRET" not in repr(result.issues)


def test_archive_rejects_mismatched_envelope_cik() -> None:
    result = _normalize(
        (ROOT, _root(_columns(), DESCRIPTOR)),
        (ARCHIVE, {**_columns(), "cik": "1"}),
    )
    assert len(result.records) == 1
    assert result.issues[0].code is FilingRecordIssueCode.ISSUER_CIK_MISMATCH
    assert result.issues[0].raw_payload_id == "payload-2"


def test_archive_filename_alone_does_not_establish_issuer() -> None:
    result = _normalize((ARCHIVE, _columns()))
    assert result.records == ()
    assert (
        result.issues[0].code
        is FilingRecordIssueCode.UNVERIFIED_HISTORY_DESCRIPTOR
    )


@pytest.mark.parametrize(
    "value",
    [
        "2025-11-01",
        "2025-11-01T16:30:00",
        "20251101163000",
    ],
)
def test_unresolved_acceptance_is_preserved(value: str) -> None:
    result = _normalize((ROOT, _root(_columns(acceptanceDateTime=value))))
    assert result.issues == ()
    (record,) = result.records
    assert record.accepted_at is record.available_at is None
    assert record.acceptance_evidence == value


VALID_FIELDS = {
    "acceptanceDateTime": "2025-11-01",
    "primaryDocument": "ok.htm",
    "reportDate": "",
    "accessionNumber": ACCESSION,
    "filingDate": "2025-11-01",
    "form": "10-K",
}


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("accessionNumber", "000012345625000001"),
        ("accessionNumber", "００００１２３４５６-25-000001"),
        ("accessionNumber", None),
        ("filingDate", "2025-02-29"),
        ("filingDate", "20251101"),
        ("reportDate", "2025-13-01"),
        ("form", ""),
        ("acceptanceDateTime", "SECRET-invalid-date"),
        ("acceptanceDateTime", "2025-11-01T16:30:00-00:00"),
        ("acceptanceDateTime", "2025-11-01T10:00:00+02:99"),
        ("acceptanceDateTime", "2025-11-01T10:00:00+24:00"),
        ("acceptanceDateTime", "2025-02-29T10:00:00Z"),
        ("acceptanceDateTime", False),
        ("primaryDocument", "../private.htm"),
        ("primaryDocument", "/document.htm"),
        ("primaryDocument", "x/%2e%2e/doc.htm"),
        ("primaryDocument", r"x\doc.htm"),
        ("primaryDocument", "x//doc.htm"),
        ("primaryDocument", "doc.htm?token=SECRET"),
        ("primaryDocument", "https://example.org/doc.htm"),
        pytest.param("primaryDocument", "doc.htm#SECRET", id="fragment"),
        pytest.param("primaryDocument", "資料-SECRET.htm", id="unicode"),
        pytest.param("primaryDocument", "doc\x00SECRET.htm", id="control"),
    ],
)
def test_invalid_row_preserves_valid_neighbors(
    name: str, value: object
) -> None:
    good = _columns(**{name: VALID_FIELDS[name]})
    rows = {key: items * 3 for key, items in good.items()}
    rows[name][1] = value
    result = _normalize((ROOT, _root(rows)))
    assert [
        (record.lineage.raw_payload_id, record.lineage.row_index)
        for record in result.records
    ] == [("payload-1", 0), ("payload-1", 2)]
    assert result.issues == (
        FilingRecordMappingIssue(
            FilingRecordIssueCode.INVALID_FIELD, "payload-1", 1, name
        ),
    )
    assert "SECRET" not in repr(result.issues)


def test_safe_nested_document_url_and_absent_optional_metadata() -> None:
    result = _normalize(
        (ROOT, _root(_columns(primaryDocument="xslF345X03/main doc.xml")))
    )
    (record,) = result.records
    assert record.document_url == (
        "https://www.sec.gov/Archives/edgar/data/320193/"
        "000012345625000001/xslF345X03/main%20doc.xml"
    )
    assert record.primary_document == "xslF345X03/main doc.xml"
    (missing,) = _normalize(
        (ROOT, _root(_columns(primaryDocument="", reportDate="")))
    ).records
    assert missing.report_date is missing.accepted_at is None
    assert missing.primary_document is missing.document_url is None


@pytest.fixture
def revised_submissions() -> FilingRecordNormalizationResult:
    amendment = "0000123456-25-000002"
    rows = {
        "accessionNumber": [ACCESSION, ACCESSION, ACCESSION, amendment],
        "filingDate": ["2025-11-01"] * 4,
        "form": ["10-K"] * 3 + ["10-K/A"],
        "acceptanceDateTime": [
            "2025-11-01",
            "2025-11-01",
            "2025-11-01T09:00:00",
            None,
        ],
    }
    return _normalize((ROOT, _root(rows)))


def test_duplicate_accessions_retain_revisions_and_amendments(
    revised_submissions: FilingRecordNormalizationResult,
) -> None:
    first, repeat, corrected, amended = revised_submissions.records
    assert (
        first.source_record_key
        == repeat.source_record_key
        == corrected.source_record_key
    )
    assert (
        first.source_revision_fingerprint == repeat.source_revision_fingerprint
    )
    assert (
        first.source_revision_fingerprint
        != corrected.source_revision_fingerprint
    )
    assert (
        amended.form_type == "10-K/A"
        and amended.source_record_key != first.source_record_key
    )
    assert [
        row.lineage.row_index for row in (first, repeat, corrected, amended)
    ] == list(range(4))


def test_empty_submissions_contains_no_observations_or_issues() -> None:
    result = _normalize((ROOT, _root({key: [] for key in _columns()})))
    assert result.records == result.issues == ()


@pytest.mark.parametrize(
    "columns",
    [
        {**_columns(), "form": []},
        {**_columns(), "reportDate": None},
        {**_columns(), "unexpected": ["extra", "item"]},
    ],
)
def test_unaligned_columns_reject_whole_page(
    columns: dict[str, list[object]]
) -> None:
    result = _normalize((ROOT, _root(columns)))
    assert result.records == ()
    assert result.issues[0].code is FilingRecordIssueCode.MISALIGNED_COLUMNS
    assert result.issues[0].row_index is None


@pytest.mark.parametrize(
    "body", [b"{", b"[]", b'{"cik":0,"cik":320193}', b"\xff"]
)
def test_malformed_or_ambiguous_json_rejects_whole_page(body: bytes) -> None:
    result = _normalize((ROOT, body))
    assert result.records == ()
    assert result.issues == (
        FilingRecordMappingIssue(
            FilingRecordIssueCode.MALFORMED_PAYLOAD,
            "payload-1",
            field_name="body",
        ),
    )


@pytest.mark.parametrize("cik", ["0000000000", "００００３２０１９３"])
def test_invalid_committed_page_cik_fails_admission(cik: str) -> None:
    with pytest.raises(InvalidNormalizationBatchError):
        _normalize((replace(ROOT, identifier=cik), _root(_columns())))


def _change_capture_identity(original: CommittedRawBatch) -> CommittedRawBatch:
    request = replace(REQUEST, run_id="other-run", request_id="other-request")
    payload = original.payloads[0]
    ref = replace(
        payload.reference,
        raw_payload_id="other-payload",
        run_id=request.run_id,
        request_id=request.request_id,
        retrieved_at=NOW.replace(day=6),
    )
    receipt = replace(
        original.receipt,
        run_id=request.run_id,
        request_id=request.request_id,
        raw_payload_ids=("other-payload",),
    )
    return CommittedRawBatch(
        request, receipt, (replace(payload, reference=ref),)
    )


def test_fingerprint_ignores_capture_identity_and_retrieval_time() -> None:
    original = _batch((ROOT, _root(_columns())))
    other = _change_capture_identity(original)
    (first,) = normalize_sec_filing_records_fixture(original).records
    (second,) = normalize_sec_filing_records_fixture(other).records
    assert first.lineage != second.lineage
    assert first.source_record_key == second.source_record_key
    assert (
        first.source_revision_fingerprint == second.source_revision_fingerprint
    )


@pytest.mark.parametrize(
    "changed",
    [
        {"form": "10-K/A"},
        {"filingDate": "2025-11-02"},
        {"reportDate": "2025-09-27"},
        {"primaryDocument": "amended.htm"},
        {"acceptanceDateTime": "2025-11-01T17:00:00Z"},
    ],
)
def test_content_corrections_change_only_revision_identity(
    changed: dict[str, str]
) -> None:
    (first,) = _normalize((ROOT, _root(_columns()))).records
    (second,) = _normalize((ROOT, _root(_columns(**changed)))).records
    assert first.source_record_key == second.source_record_key
    assert (
        first.source_revision_fingerprint != second.source_revision_fingerprint
    )


_OVERSIZED_INTEGER = b"9" * 5000
_INTEGER_PLACEHOLDER = "integer-token-placeholder"


def _with_oversized_integer(source: object) -> bytes:
    return (
        json.dumps(source)
        .encode()
        .replace(b'"integer-token-placeholder"', _OVERSIZED_INTEGER)
    )


def test_oversized_integer_in_filing_row_preserves_neighbors() -> None:
    columns = {name: values * 3 for name, values in _columns().items()}
    columns["form"][1] = _INTEGER_PLACEHOLDER
    body = _with_oversized_integer(_root(columns))
    result = _normalize((ROOT, body))
    assert [record.lineage.row_index for record in result.records] == [0, 2]
    assert all(
        record.lineage.raw_payload_id == "payload-1"
        for record in result.records
    )
    assert result.issues == (
        FilingRecordMappingIssue(
            FilingRecordIssueCode.INVALID_FIELD, "payload-1", 1, "form"
        ),
    )


@pytest.mark.parametrize(
    ("source", "code", "field"),
    [
        (
            _root(_columns(), cik=_INTEGER_PLACEHOLDER),
            FilingRecordIssueCode.ISSUER_CIK_MISMATCH,
            "cik",
        ),
        (
            _root(
                _columns(), {**DESCRIPTOR, "filingCount": _INTEGER_PLACEHOLDER}
            ),
            FilingRecordIssueCode.UNVERIFIED_HISTORY_DESCRIPTOR,
            "files",
        ),
    ],
)
def test_oversized_integer_in_page_metadata_returns_sanitized_issue(
    source: object, code: FilingRecordIssueCode, field: str
) -> None:
    result = _normalize((ROOT, _with_oversized_integer(source)))
    assert result.records == ()
    assert result.issues == (
        FilingRecordMappingIssue(code, "payload-1", field_name=field),
    )


@pytest.mark.parametrize("filing_date", ["2024-11-01", "2026-01-01"])
def test_archive_rejects_rows_outside_descriptor(filing_date: str) -> None:
    result = _normalize(
        (ROOT, _root(_columns(), DESCRIPTOR)),
        (ARCHIVE, _columns(filingDate=filing_date)),
    )
    assert [row.lineage.raw_payload_id for row in result.records] == [
        "payload-1"
    ]
    assert result.issues == (
        FilingRecordMappingIssue(
            FilingRecordIssueCode.INVALID_FIELD, "payload-2", 0, "filingDate"
        ),
    )


def test_archive_bounds_are_inclusive_and_preserve_valid_neighbors() -> None:
    columns = {name: values * 3 for name, values in _columns().items()}
    columns["filingDate"] = ["2025-01-01", "2024-11-01", "2025-12-31"]
    result = _normalize(
        (ROOT, _root(_columns(), {**DESCRIPTOR, "filingCount": 3})),
        (replace(ARCHIVE, expected_count=3), columns),
    )
    first, last = result.records[1:]
    assert first.filing_date == ARCHIVE.filing_from
    assert last.filing_date == ARCHIVE.filing_to
    assert last.filing_date < REQUEST.start_date
    assert [first.lineage.row_index, last.lineage.row_index] == [0, 2]
    assert result.issues == (
        FilingRecordMappingIssue(
            FilingRecordIssueCode.INVALID_FIELD, "payload-2", 1, "filingDate"
        ),
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("filingFrom", None),
        ("filingTo", "2025-02-30"),
        ("filingFrom", "2026-01-01"),
    ],
)
def test_invalid_archive_bounds_fail_at_page_boundary(
    field: str, value: str | None
) -> None:
    descriptor = dict(DESCRIPTOR)
    if value is None:
        del descriptor[field]
    else:
        descriptor[field] = value
    result = _normalize(
        (ROOT, _root(_columns(), descriptor)), (ARCHIVE, _columns())
    )
    assert result.records == ()
    assert result.issues == tuple(
        FilingRecordMappingIssue(
            FilingRecordIssueCode.UNVERIFIED_HISTORY_DESCRIPTOR,
            payload_id,
            field_name="files",
        )
        for payload_id in ("payload-1", "payload-2")
    )
