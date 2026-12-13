"""Verify archived SEC evidence without altering acquisition receipts."""

from dataclasses import dataclass
from datetime import date
from pathlib import Path

from stock_radar.ingestion.adapters.sec_edgar_adapter import (
    inspect_submissions_history,
    inspect_submissions_root,
)
from stock_radar.ingestion.contracts.financial_fact import is_issuer_cik
from stock_radar.ingestion.contracts.http_requests import PageRequest
from stock_radar.ingestion.contracts.provider_types import Scope
from stock_radar.ingestion.contracts.raw_capture import (
    CommittedRawPayload,
    RawRunReceipt,
)
from stock_radar.ingestion.raw_capture.sqlite_store import (
    read_sec_inventory_archive,
)


@dataclass(frozen=True)
class SecAdmissionSelection:
    """An exact archived row plus its separately approved filing window."""

    cik: str
    start: date
    end: date
    root_payload_id: str
    source_payload_id: str
    accession: str
    row_index: int
    fact_branch: tuple[str, str, str] | None = None

    def __post_init__(self) -> None:
        if (
            not is_issuer_cik(self.cik)
            or type(self.start) is not date
            or type(self.end) is not date
            or self.start > self.end
            or type(self.row_index) is not int
            or self.row_index < 0
        ):
            raise ValueError("invalid SEC admission selection")


@dataclass(frozen=True)
class ArchivedSecSource:
    archive: Path
    payload: CommittedRawPayload
    receipt: RawRunReceipt


@dataclass(frozen=True)
class VerifiedSecEvidence:
    filing_sources: tuple[ArchivedSecSource, ...]
    selected_source: ArchivedSecSource


def _index_sources(
    archives: tuple[Path, ...], cik: str
) -> dict[str, ArchivedSecSource]:
    indexed: dict[str, ArchivedSecSource] = {}
    for archive in sorted({path.resolve() for path in archives}):
        for entry in read_sec_inventory_archive(archive):
            request = entry.run.request
            if request.ciks != (cik,) or request.symbols:
                continue
            for payload in entry.inspected_pages:
                _index_payload(
                    indexed,
                    ArchivedSecSource(archive, payload, entry.run.receipt),
                    request.scope,
                    cik,
                )
    return indexed


def _index_payload(
    indexed: dict[str, ArchivedSecSource],
    source: ArchivedSecSource,
    scope: Scope,
    cik: str,
) -> None:
    ref = source.payload.reference
    expected_scope = {
        "submissions": Scope.FILINGS,
        "submissions_history": Scope.FILINGS,
        "companyfacts": Scope.FINANCIAL_FACTS,
    }.get(ref.page.dataset)
    if expected_scope is None:
        return
    if scope is not expected_scope or ref.page.identifier != cik:
        raise ValueError("archived SEC page issuer or scope differs")
    if indexed.setdefault(ref.raw_payload_id, source) != source:
        raise ValueError("ambiguous archived SEC payload identity")


def _validate_receipt(receipt: RawRunReceipt) -> None:
    if (receipt.status.value, receipt.error_code) not in (
        ("complete", None),
        ("failed", "page_limit"),
        ("incomplete", "window_unverified"),
    ):
        raise ValueError("SEC evidence has an unsupported acquisition outcome")


def _select_source(
    indexed: dict[str, ArchivedSecSource], payload_id: str, dataset: str | None
) -> ArchivedSecSource:
    source = indexed.get(payload_id)
    if source is None or (
        dataset and source.payload.reference.page.dataset != dataset
    ):
        raise ValueError("required archived SEC payload unavailable")
    _validate_receipt(source.receipt)
    return source


def _matching_history(
    indexed: dict[str, ArchivedSecSource], descriptor: PageRequest
) -> ArchivedSecSource:
    matches = tuple(
        item
        for item in indexed.values()
        if item.payload.reference.page.url == descriptor.url
    )
    if len(matches) != 1 or matches[0].payload.reference.page != descriptor:
        raise ValueError("required SEC history page missing or conflicting")
    _validate_receipt(matches[0].receipt)
    inspect_submissions_history(descriptor, matches[0].payload.response)
    return matches[0]


def _required_history(
    descriptors: tuple[PageRequest, ...], start: date, end: date
) -> tuple[PageRequest, ...]:
    if len({page.url for page in descriptors}) != len(descriptors):
        raise ValueError("duplicate SEC history descriptor")
    required = []
    for page in descriptors:
        if page.filing_from is None or page.filing_to is None:
            raise ValueError("SEC history bounds unavailable")
        if page.filing_from <= end and page.filing_to >= start:
            required.append(page)
    return tuple(required)


def _filing_sources(
    indexed: dict[str, ArchivedSecSource], selection: SecAdmissionSelection
) -> tuple[ArchivedSecSource, ...]:
    root = _select_source(indexed, selection.root_payload_id, "submissions")
    page = root.payload.reference.page
    if page.url != f"https://data.sec.gov/submissions/CIK{selection.cik}.json":
        raise ValueError("unapproved SEC root source")
    inspection = inspect_submissions_root(page, root.payload.response)
    required = _required_history(
        inspection.continuations, selection.start, selection.end
    )
    if (
        inspection.observed_end is None
        or inspection.observed_end < selection.end
    ):
        raise ValueError("SEC root does not establish window end")
    starts = (
        inspection.observed_start,
        *(item.filing_from for item in required),
    )
    if not any(day is not None and day <= selection.start for day in starts):
        raise ValueError("SEC evidence does not establish window start")
    return (root, *(_matching_history(indexed, page) for page in required))


def verify_archived_sec_evidence(
    selection: SecAdmissionSelection, archives: tuple[Path, ...]
) -> VerifiedSecEvidence:
    """Resolve exact inspected bytes and independently verify the filing window."""
    indexed = _index_sources(archives, selection.cik)
    filing_sources = _filing_sources(indexed, selection)
    if selection.fact_branch is None:
        source = _select_source(indexed, selection.source_payload_id, None)
        if source not in filing_sources:
            raise ValueError("filing source outside verified inventory")
    else:
        source = _select_source(
            indexed, selection.source_payload_id, "companyfacts"
        )
        if source.payload.reference.page.url != (
            f"https://data.sec.gov/api/xbrl/companyfacts/CIK{selection.cik}.json"
        ):
            raise ValueError("unapproved Company Facts source")
    return VerifiedSecEvidence(filing_sources, source)
