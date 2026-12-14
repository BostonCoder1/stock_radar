"""Immutable SEC submissions records and source lineage."""

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from stock_radar.ingestion.contracts.financial_fact import is_issuer_cik
from stock_radar.ingestion.contracts.provider_types import Provider

PRIMARY_FILING_DOCUMENT = "filing_document"
SUBMISSIONS = "submissions"
SUBMISSIONS_HISTORY = "submissions_history"
FILING_RECORD_SCHEMA_VERSION = 1

ACCEPTANCE_PATTERN = (
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?"
    r"(?P<offset>Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?"
)


def is_filing_accession(value: object) -> bool:
    return isinstance(value, str) and bool(
        re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", value)
    )


def is_filing_form(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(re.fullmatch(r"[A-Z0-9][A-Z0-9 /-]*", value))
        and value == value.strip()
    )


def is_primary_document(value: object) -> bool:
    if not isinstance(value, str):
        return False
    return all(
        re.fullmatch(r"[A-Za-z0-9_.~ -]+", segment)
        and segment == segment.strip()
        and segment not in {".", ".."}
        for segment in value.split("/")
    )


def filing_document_url(cik: str, accession: str, document: str) -> str:
    if not (
        is_issuer_cik(cik)
        and is_filing_accession(accession)
        and is_primary_document(document)
    ):
        raise ValueError("invalid SEC archive document identity")
    # Spaces are the only allowed path characters that require encoding.
    path = document.replace(" ", "%20")
    return (
        f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
        f"{accession.replace('-', '')}/{path}"
    )


@dataclass(frozen=True, order=True)
class SecPrimaryDocument:
    cik: str
    accession: str
    primary_document: str

    def __post_init__(self) -> None:
        if (
            not is_primary_document(self.primary_document)
            or "/" in self.primary_document
        ):
            raise ValueError("invalid SEC primary document filename")
        filing_document_url(self.cik, self.accession, self.primary_document)

    @property
    def url(self) -> str:
        return filing_document_url(
            self.cik, self.accession, self.primary_document
        )


def is_sec_primary_document_url(url: str, cik: str) -> bool:
    match = re.fullmatch(
        r"https://www\.sec\.gov/Archives/edgar/data/[0-9]+/([0-9]{10})([0-9]{2})([0-9]{6})/([^/]+)",
        url,
    )
    if match is None:
        return False
    try:
        target = SecPrimaryDocument(
            cik, "-".join(match.groups()[:3]), match[4].replace("%20", " ")
        )
    except ValueError:
        return False
    return target.url == url


def parse_filing_acceptance(
    value: object,
) -> tuple[datetime | None, str | None]:
    """Return a UTC instant or the original unresolved acceptance evidence."""
    if value is None or value == "":
        return None, None
    if isinstance(value, str):
        try:
            return _parse_acceptance_text(value)
        except (ValueError, OverflowError):
            pass
    raise ValueError("invalid filing acceptance timestamp")


def _parse_acceptance_text(value: str) -> tuple[datetime | None, str | None]:
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        date.fromisoformat(value)
        return None, value
    if re.fullmatch(r"[0-9]{14}", value):
        datetime.strptime(value, "%Y%m%d%H%M%S")
        return None, value
    match = re.fullmatch(ACCEPTANCE_PATTERN, value)
    if match is None or match["offset"] == "-00:00":
        raise ValueError("invalid filing acceptance timestamp")
    parsed = datetime.fromisoformat(value)
    if match["offset"] is None:
        return None, value
    return parsed.astimezone(timezone.utc), None


def _is_utc(value: object) -> bool:
    return isinstance(value, datetime) and value.utcoffset() == timedelta(0)


@dataclass(frozen=True, slots=True)
class FilingRecordLineage:
    provider: Provider
    run_id: str
    request_id: str
    raw_payload_id: str
    ingested_at: datetime
    dataset: str
    row_index: int

    def __post_init__(self) -> None:
        if self.provider is not Provider.SEC_EDGAR or self.dataset not in (
            SUBMISSIONS,
            SUBMISSIONS_HISTORY,
        ):
            raise ValueError("SEC submissions lineage required")
        if not all(
            isinstance(value, str) and value.strip()
            for value in (self.run_id, self.request_id, self.raw_payload_id)
        ):
            raise ValueError("filing lineage requires identifiers")
        if not _is_utc(self.ingested_at):
            raise ValueError("filing lineage requires UTC retrieval time")
        if type(self.row_index) is not int or self.row_index < 0:
            raise ValueError("filing lineage requires a nonnegative row index")


@dataclass(frozen=True, slots=True)
class FilingRecord:
    issuer_cik: str
    accession_number: str
    form_type: str
    filing_date: date
    report_date: date | None
    accepted_at: datetime | None
    acceptance_evidence: str | None
    primary_document: str | None
    document_url: str | None
    source_record_key: str
    source_revision_fingerprint: str
    schema_version: int
    lineage: FilingRecordLineage
    available_at: None = field(default=None, init=False)

    def __post_init__(self) -> None:
        _validate_metadata(self)
        _validate_document(self)
        if not isinstance(self.lineage, FilingRecordLineage):
            raise TypeError("filing lineage required")
        if type(self.schema_version) is not int or (
            self.schema_version != FILING_RECORD_SCHEMA_VERSION
        ):
            raise ValueError("unsupported filing schema version")
        if not all(
            isinstance(value, str) and re.fullmatch(r"v1:[0-9a-f]{64}", value)
            for value in (
                self.source_record_key,
                self.source_revision_fingerprint,
            )
        ):
            raise ValueError("invalid filing source identity")


def _validate_metadata(record: FilingRecord) -> None:
    if not (
        is_issuer_cik(record.issuer_cik)
        and is_filing_accession(record.accession_number)
        and is_filing_form(record.form_type)
    ):
        raise ValueError("invalid SEC filing identity")
    if type(record.filing_date) is not date or (
        record.report_date is not None and type(record.report_date) is not date
    ):
        raise ValueError("invalid filing calendar date")
    if record.accepted_at is not None and not _is_utc(record.accepted_at):
        raise ValueError("acceptance instant must be UTC")
    _validate_unresolved_acceptance(record)


def _validate_unresolved_acceptance(record: FilingRecord) -> None:
    if record.acceptance_evidence is None:
        return
    try:
        _, unresolved = parse_filing_acceptance(record.acceptance_evidence)
    except ValueError:
        raise ValueError("invalid unresolved acceptance evidence") from None
    if record.accepted_at is not None or unresolved is None:
        raise ValueError("invalid unresolved acceptance evidence")


def _validate_document(record: FilingRecord) -> None:
    expected = (
        filing_document_url(
            record.issuer_cik, record.accession_number, record.primary_document
        )
        if record.primary_document is not None
        else None
    )
    if record.document_url != expected:
        raise ValueError("filing document URL differs from source identity")
