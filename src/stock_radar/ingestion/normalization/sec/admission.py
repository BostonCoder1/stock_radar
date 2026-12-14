"""Normalize exact rows admitted by the SEC archived-evidence policy."""

from collections.abc import Iterator
from dataclasses import asdict, dataclass, replace
from datetime import date
from hashlib import sha256
import json
from pathlib import Path

from stock_radar.ingestion.contracts.filing_record import FilingRecord
from stock_radar.ingestion.contracts.financial_fact import FinancialFact
from stock_radar.ingestion.contracts.http_requests import PageRequest
from stock_radar.ingestion.normalization.sec.filing_records import _map_page
from stock_radar.ingestion.normalization.sec.financial_facts import (
    _map_payload,
)
from stock_radar.ingestion.raw_capture.sec_admission import (
    ArchivedSecSource,
    SecAdmissionSelection,
    VerifiedSecEvidence,
    verify_archived_sec_evidence,
)

SEC_ADMISSION_VERSION = "sec-archived-admission-v1"


@dataclass(frozen=True)
class SecAdmissionProof:
    selection: SecAdmissionSelection
    fingerprint: str
    evidence_json: str


@dataclass(frozen=True)
class SecAdmittedRow:
    record: FilingRecord | FinancialFact
    filing: FilingRecord
    proof: SecAdmissionProof
    source_archive: Path


def _json(value: object) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _fingerprint(evidence_json: str) -> str:
    return sha256(evidence_json.encode("ascii")).hexdigest()


def _selection_data(selection: SecAdmissionSelection) -> dict[str, object]:
    return {
        **asdict(selection),
        "start": selection.start.isoformat(),
        "end": selection.end.isoformat(),
    }


def _record_identity(record: FilingRecord | FinancialFact) -> list[str]:
    return [record.source_record_key, record.source_revision_fingerprint]


def _evidence_data(source: ArchivedSecSource) -> dict[str, object]:
    ref, receipt = source.payload.reference, source.receipt
    return {
        "archive_capture": _fingerprint(
            _json((ref.run_id, ref.request_id, receipt.request_hash))
        ),
        "payload_id": ref.raw_payload_id,
        "sha256": ref.sha256,
        "bytes": ref.byte_count,
        "request_hash": receipt.request_hash,
        "run_id": ref.run_id,
        "request_id": ref.request_id,
        "attempt": ref.attempt_ordinal,
        "retrieved_at": ref.retrieved_at.isoformat(),
        "url": ref.page.url,
        "status": receipt.status.value,
        "error": receipt.error_code,
    }


def _proof(
    selection: SecAdmissionSelection,
    evidence: VerifiedSecEvidence,
    record: FilingRecord | FinancialFact,
    filing: FilingRecord,
) -> SecAdmissionProof:
    record_type = (
        "financial_fact" if selection.fact_branch else "filing_record"
    )
    filing_sources = list(map(_evidence_data, evidence.filing_sources))
    trace = _json(
        {
            "version": SEC_ADMISSION_VERSION,
            "outcome": "verified",
            "record_type": record_type,
            "selection": _selection_data(selection),
            "source": _evidence_data(evidence.selected_source),
            "filing_inventory": filing_sources,
            "revision": _record_identity(record),
            "filing_revision": _record_identity(filing),
            "filing_payload_id": filing.lineage.raw_payload_id,
            "filing_row": filing.lineage.row_index,
        }
    )
    return SecAdmissionProof(selection, _fingerprint(trace), trace)


def _filing_matches(
    selection: SecAdmissionSelection, evidence: VerifiedSecEvidence
) -> tuple[FilingRecord, ...]:
    descriptors: set[PageRequest] = set()
    matches = []
    for source in evidence.filing_sources:
        for outcome in _map_page(
            source.payload, descriptors, selection.accession
        ):
            if isinstance(outcome, FilingRecord):
                if outcome.accession_number == selection.accession:
                    matches.append(outcome)
            elif outcome.row_index is None:
                raise ValueError("unsupported SEC filing page")
    return tuple(matches)


def _select_filing(
    selection: SecAdmissionSelection, evidence: VerifiedSecEvidence
) -> FilingRecord:
    matches = _filing_matches(selection, evidence)
    if len({row.source_revision_fingerprint for row in matches}) != 1:
        raise ValueError("missing or conflicting SEC accession evidence")
    if selection.fact_branch is not None:
        filing = matches[0]
    else:
        selected = tuple(
            row
            for row in matches
            if row.lineage.raw_payload_id == selection.source_payload_id
            and row.lineage.row_index == selection.row_index
        )
        if len(selected) != 1:
            raise ValueError("exact SEC filing row unavailable")
        filing = selected[0]
    if not selection.start <= filing.filing_date <= selection.end:
        raise ValueError("SEC filing lies outside approved window")
    return filing


def _fact_branch(fact: FinancialFact) -> tuple[str, str, str]:
    return (fact.taxonomy, fact.concept, fact.original_unit)


def _select_fact(
    selection: SecAdmissionSelection,
    source: ArchivedSecSource,
    filing: FilingRecord,
) -> FinancialFact:
    candidates = tuple(
        row
        for row in _map_payload(source.payload, selection.fact_branch)
        if isinstance(row, FinancialFact)
        and _fact_branch(row) == selection.fact_branch
    )
    selected = tuple(
        row
        for row in candidates
        if row.lineage.record_index == selection.row_index
    )
    if len(selected) != 1:
        raise ValueError("exact SEC financial observation unavailable")
    fact = selected[0]
    _validate_fact_revision(fact, filing, candidates)
    return fact


def _validate_fact_revision(
    fact: FinancialFact,
    filing: FilingRecord,
    candidates: tuple[FinancialFact, ...],
) -> None:
    if not _same_filing(fact, filing):
        raise ValueError("SEC financial observation filing linkage differs")
    versions = {
        row.source_revision_fingerprint
        for row in candidates
        if row.source_record_key == fact.source_record_key
    }
    if len(versions) != 1:
        raise ValueError("ambiguous SEC revisions in selected snapshot")


def normalize_archived_sec_row(
    selection: SecAdmissionSelection, archives: tuple[Path, ...]
) -> SecAdmittedRow:
    """Verify archived evidence and use the existing canonical row mappers."""
    evidence = verify_archived_sec_evidence(selection, archives)
    filing = _select_filing(selection, evidence)
    record: FilingRecord | FinancialFact = (
        filing
        if selection.fact_branch is None
        else _select_fact(selection, evidence.selected_source, filing)
    )
    proof = _proof(selection, evidence, record, filing)
    return SecAdmittedRow(
        record, filing, proof, evidence.selected_source.archive
    )


def normalize_archived_sec_metrics(
    window: SecAdmissionSelection,
    archives: tuple[Path, ...],
    concepts: frozenset[str],
) -> Iterator[SecAdmittedRow]:
    """Verify one window and snapshot, then admit exact, unambiguous rows."""
    if window.fact_branch is None:
        raise ValueError("a verified Company Facts selection is required")
    evidence = verify_archived_sec_evidence(window, archives)
    filings: dict[str, FilingRecord | None] = {}
    for fact in _metric_candidates(evidence, window, concepts):
        selection = _fact_selection(window, fact)
        if fact.accession_number not in filings:
            filings[fact.accession_number] = _metric_filing(
                selection, evidence
            )
        filing = filings[fact.accession_number]
        if filing is not None and _same_filing(fact, filing):
            proof = _proof(selection, evidence, fact, filing)
            yield SecAdmittedRow(
                fact, filing, proof, evidence.selected_source.archive
            )


def _fact_selection(
    window: SecAdmissionSelection,
    fact: FinancialFact,
) -> SecAdmissionSelection:
    return replace(
        window,
        accession=fact.accession_number,
        row_index=fact.lineage.record_index,
        fact_branch=_fact_branch(fact),
    )


def _metric_candidates(
    evidence: VerifiedSecEvidence,
    window: SecAdmissionSelection,
    concepts: frozenset[str],
) -> Iterator[FinancialFact]:
    revisions: dict[str, dict[str, FinancialFact]] = {}
    for fact in _map_payload(evidence.selected_source.payload):
        if (
            isinstance(fact, FinancialFact)
            and fact.taxonomy == "us-gaap"
            and fact.concept in concepts
        ):
            group = revisions.setdefault(fact.source_record_key, {})
            group.setdefault(fact.source_revision_fingerprint, fact)
    for group in revisions.values():
        if len(group) == 1:
            fact = next(iter(group.values()))
            if window.start <= fact.filing_date <= window.end:
                yield fact


def _metric_filing(
    selection: SecAdmissionSelection, evidence: VerifiedSecEvidence
) -> FilingRecord | None:
    matches = _filing_matches(selection, evidence)
    if len({row.source_revision_fingerprint for row in matches}) != 1:
        return None
    filing = matches[0]
    return (
        filing
        if selection.start <= filing.filing_date <= selection.end
        else None
    )


def _same_filing(fact: FinancialFact, filing: FilingRecord) -> bool:
    return (
        fact.issuer_cik,
        fact.accession_number,
        fact.form_type,
        fact.filing_date,
    ) == (
        filing.issuer_cik,
        filing.accession_number,
        filing.form_type,
        filing.filing_date,
    )


def reverify_archived_sec_row(
    proof: SecAdmissionProof, archives: tuple[Path, ...]
) -> SecAdmittedRow:
    verified = normalize_archived_sec_row(proof.selection, archives)
    if proof != verified.proof:
        raise ValueError("archived SEC admission proof differs")
    return verified


def _decode_selection(value: dict[str, object]) -> SecAdmissionSelection:
    fields = dict(value)
    branch = fields["fact_branch"]
    if branch is not None:
        if (
            not isinstance(branch, list)
            or len(branch) != 3
            or any(type(item) is not str for item in branch)
        ):
            raise ValueError("invalid SEC admission fact branch")
        fields["fact_branch"] = tuple(branch)
    fields["start"] = date.fromisoformat(str(fields["start"]))
    fields["end"] = date.fromisoformat(str(fields["end"]))
    selection = SecAdmissionSelection(**fields)  # type: ignore[arg-type]
    if _json(_selection_data(selection)) != _json(value):
        raise ValueError("invalid stored SEC admission selection")
    return selection


def decode_sec_admission(
    fingerprint: str, evidence_json: str, record: FilingRecord | FinancialFact
) -> SecAdmissionProof:
    """Validate the stored evidence identity against the canonical row."""
    trace = json.loads(evidence_json)
    if (
        _json(trace) != evidence_json
        or _fingerprint(evidence_json) != fingerprint
        or trace["version"] != SEC_ADMISSION_VERSION
        or trace["outcome"] != "verified"
        or trace["revision"] != _record_identity(record)
    ):
        raise ValueError("stored SEC admission proof differs")
    selection = _decode_selection(trace["selection"])
    _validate_record_locator(selection, record)
    return SecAdmissionProof(selection, fingerprint, evidence_json)


def _validate_record_locator(
    selection: SecAdmissionSelection, record: FilingRecord | FinancialFact
) -> None:
    branch = (
        _fact_branch(record) if isinstance(record, FinancialFact) else None
    )
    if (
        selection.cik != record.issuer_cik
        or selection.accession != record.accession_number
        or selection.source_payload_id != record.lineage.raw_payload_id
        or selection.row_index != _row_index(record)
        or selection.fact_branch != branch
    ):
        raise ValueError("stored SEC admission row locator differs")


def _row_index(record: FilingRecord | FinancialFact) -> int:
    if isinstance(record, FinancialFact):
        return record.lineage.record_index
    return record.lineage.row_index
