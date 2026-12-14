"""Plan SEC evidence discovery and reuse from immutable local captures."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from hashlib import sha256
from pathlib import Path

from stock_radar.ingestion.acquisition.response_validation import (
    JsonValue,
    decode_json_response,
    parse_record_date,
    require_json_object,
)
from stock_radar.ingestion.adapters.sec_edgar_adapter import SecEdgarAdapter
from stock_radar.ingestion.contracts.errors import (
    AcquisitionError,
    PolicyError,
)
from stock_radar.ingestion.contracts.ingestion_requests import ValidatedInput
from stock_radar.ingestion.contracts.financial_fact import is_issuer_cik
from stock_radar.ingestion.contracts.filing_record import (
    filing_document_url,
    is_filing_accession,
    is_primary_document,
    parse_filing_acceptance,
)
from stock_radar.ingestion.contracts.http_requests import PageRequest
from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.contracts.raw_capture import (
    CommittedRawPayload,
    RawCaptureError,
    RawPayloadRef,
    RawRunReceipt,
)
from stock_radar.ingestion.contracts.security_master import SecurityMaster
from stock_radar.ingestion.normalization.security_master import (
    resolve_provider_symbol,
)
from stock_radar.ingestion.raw_capture.metadata import safe_page
from stock_radar.ingestion.raw_capture.sqlite_store import (
    SecInventoryRun,
    read_sec_inventory_archive,
)

CORPORATE_SYMBOLS = frozenset(
    ("AAPL", "AMZN", "CAT", "COST", "JPM", "MSFT", "NEE", "PG", "UNH", "XOM")
)
PERIODIC_FORMS = frozenset(("10-K", "10-Q", "10-K/A", "10-Q/A"))


class FilingRegime(str, Enum):
    CORPORATE_PERIODIC = "corporate_periodic"
    FUND_TRUST = "fund_trust"


@dataclass(frozen=True)
class SecTarget:
    symbol: str
    regime: FilingRegime | None = None
    verified_assertions: tuple[SecurityMaster, ...] = ()


@dataclass(frozen=True)
class SecEvidencePolicy:
    """Use inclusive filing-date bounds and a caller-approved discovery cadence."""

    start: date
    end: date
    as_of: datetime
    discovery_interval: timedelta
    facts_interval: timedelta

    def __post_init__(self) -> None:
        if self.as_of.utcoffset() != timedelta(0):
            raise ValueError("SEC planning time must be UTC")
        if not self.start <= self.end <= self.as_of.date():
            raise ValueError("invalid SEC evidence window")
        if min(self.discovery_interval, self.facts_interval) <= timedelta(0):
            raise ValueError("SEC freshness intervals must be positive")


@dataclass(frozen=True, order=True)
class FilingDocument:
    cik: str
    accession: str
    primary_document: str

    @property
    def url(self) -> str:
        return filing_document_url(
            self.cik, self.accession, self.primary_document
        )


@dataclass(frozen=True)
class LocalDocumentEvidence:
    """Caller-approved local source artifact; this planner has no document store."""

    document: FilingDocument
    source_url: str
    path: Path
    sha256: str


@dataclass(frozen=True)
class FilingObservation:
    cik: str
    accession: str
    form: str
    filed: date
    reported: date | None
    accepted_at: datetime | None
    acceptance_evidence: str | None
    document: FilingDocument | None
    source: RawPayloadRef
    row_index: int


@dataclass(frozen=True)
class FactsObservation:
    cik: str
    source: RawPayloadRef
    facts_digest: str
    change: str
    reported_accessions: frozenset[str] = frozenset()


@dataclass(frozen=True)
class SecDiscovery:
    cik: str
    scope: Scope
    reason: str


@dataclass(frozen=True)
class SecHistoryAuthorization:
    """Exact history page approved against an identified raw root response."""

    parent: RawPayloadRef
    page: PageRequest
    approved_url: str


@dataclass(frozen=True)
class SecEvidencePlan:
    status: str
    cik: str | None = None
    filings: tuple[FilingObservation, ...] = ()
    facts: tuple[FactsObservation, ...] = ()
    reuse_documents: tuple[LocalDocumentEvidence, ...] = ()
    missing_documents: tuple[FilingDocument, ...] = ()
    unresolved_accessions: tuple[str, ...] = ()
    discovery: tuple[SecDiscovery, ...] = ()
    pending_history: tuple[PageRequest, ...] = ()
    audit_runs: tuple[RawRunReceipt, ...] = ()
    captured_documents: tuple[RawPayloadRef, ...] = ()


def _verified_cik(target: SecTarget, policy: SecEvidencePolicy) -> str | None:
    ciks: set[str] = set()
    for offset in range((policy.end - policy.start).days + 1):
        day = policy.start + timedelta(days=offset)
        resolution = resolve_provider_symbol(
            target.verified_assertions, Provider.MASSIVE, target.symbol, day
        )
        record = resolution.assignment
        if record is None or record.issuer_cik is None:
            return None
        ciks.add(record.issuer_cik)
        if len(ciks) > 1:
            return None
    return next(iter(ciks), None)


def _eligible_runs(
    archives: tuple[Path, ...], cik: str, as_of: datetime | None
) -> tuple[SecInventoryRun, ...]:
    runs = (
        item
        for path in sorted(set(archives))
        for item in read_sec_inventory_archive(path)
        if item.run.request.ciks == (cik,)
        and not item.run.request.symbols
        and (as_of is None or item.run.receipt.committed_at <= as_of)
    )
    return _deduplicate_runs(tuple(runs))


def _deduplicate_runs(
    runs: tuple[SecInventoryRun, ...]
) -> tuple[SecInventoryRun, ...]:
    indexed: dict[tuple[str, str], SecInventoryRun] = {}
    for item in runs:
        receipt = item.run.receipt
        existing = indexed.setdefault(
            (receipt.run_id, receipt.request_id), item
        )
        if existing != item:
            raise ValueError("conflicting stored SEC run identity")
    return tuple(indexed[key] for key in sorted(indexed))


def _inventory_pages(
    runs: tuple[SecInventoryRun, ...]
) -> tuple[CommittedRawPayload, ...]:
    pages: dict[str, CommittedRawPayload] = {}
    for run in runs:
        for page in run.inspected_pages:
            ref = page.reference
            if ref.page.identifier != run.run.request.ciks[0]:
                raise ValueError(
                    "SEC inventory page belongs to a different issuer"
                )
            existing = pages.setdefault(ref.raw_payload_id, page)
            if existing != page:
                raise ValueError("conflicting SEC raw payload identity")
    return tuple(
        sorted(
            pages.values(), key=lambda page: _observation_order(page.reference)
        )
    )


def _observation_order(reference: RawPayloadRef) -> tuple[datetime, str]:
    return reference.retrieved_at, reference.raw_payload_id


def _validate_history_request(
    validated: ValidatedInput, approval: SecHistoryAuthorization
) -> None:
    if not isinstance(validated, ValidatedInput):
        raise PolicyError("acquisition requires a Component 1 ValidatedInput")
    request = validated.request
    page = approval.page
    if (
        request.provider is not Provider.SEC_EDGAR
        or request.scope is not Scope.FILINGS
        or request.symbols
        or request.ciks != (page.identifier,)
        or validated.config.max_attempts != 1
        or page.dataset != "submissions_history"
        or page.url != approval.approved_url
        or page.filing_from is None
        or page.filing_to is None
        or page.filing_from > request.end_date
        or page.filing_to < request.start_date
    ):
        raise PolicyError("SEC history request differs from approved scope")


def _verify_history_parent(
    validated: ValidatedInput,
    approval: SecHistoryAuthorization,
    parent: CommittedRawPayload,
) -> None:
    adapter = SecEdgarAdapter()
    root = parent.reference.page
    if (root,) != adapter.plan(validated) or parent.response.status != 200:
        raise PolicyError("invalid SEC history parent route or status")
    inspection = adapter.inspect(root, parent.response, validated)
    adverts = tuple(
        page
        for page in inspection.continuations
        if page.url == approval.page.url
    )
    if (
        adverts != (approval.page,)
        or safe_page(approval.page) != approval.page
    ):
        raise PolicyError(
            "SEC history descriptor differs from parent response"
        )


def _verify_missing_history_page(
    pages: tuple[CommittedRawPayload, ...],
    validated: ValidatedInput,
    approval: SecHistoryAuthorization,
) -> PageRequest:
    parents = tuple(
        page for page in pages if page.reference == approval.parent
    )
    if len(parents) != 1:
        raise PolicyError("verified SEC history parent is unavailable")
    _verify_history_parent(validated, approval, parents[0])
    if any(page.reference.page.url == approval.page.url for page in pages):
        raise PolicyError("SEC history page already has stored evidence")
    return approval.page


def verify_sec_history_request(
    validated: ValidatedInput,
    approval: SecHistoryAuthorization,
    archives: tuple[Path, ...],
) -> PageRequest:
    """Reopen settled evidence and verify an exact, missing SEC history page."""
    _validate_history_request(validated, approval)
    try:
        runs = _eligible_runs(archives, approval.page.identifier, None)
        request = validated.request
        if any(
            (item.run.request.run_id, item.run.request.request_id)
            == (request.run_id, request.request_id)
            for item in runs
        ):
            raise PolicyError("SEC history request identity is already stored")
        return _verify_missing_history_page(
            _inventory_pages(runs), validated, approval
        )
    except (AcquisitionError, RawCaptureError, OSError, ValueError) as error:
        if isinstance(error, PolicyError):
            raise
        raise PolicyError(
            "SEC history evidence could not be verified"
        ) from error


def _filing_columns(
    payload: CommittedRawPayload, cik: str
) -> dict[str, JsonValue]:
    envelope = require_json_object(decode_json_response(payload.response))
    if payload.reference.page.dataset == "submissions":
        _check_cik(envelope, cik)
        filings = require_json_object(envelope.get("filings"))
        return dict(require_json_object(filings.get("recent")))
    if "cik" in envelope:
        _check_cik(envelope, cik)
        del envelope["cik"]
    return dict(envelope)


def _check_cik(envelope: Mapping[str, object], cik: str) -> None:
    value = envelope.get("cik")
    if type(value) not in (int, str) or str(value).zfill(10) != cik:
        raise ValueError("SEC inventory CIK mismatch")


def _filing_rows(
    payload: CommittedRawPayload, cik: str, policy: SecEvidencePolicy
) -> tuple[FilingObservation, ...]:
    rows = []
    for index, fields in enumerate(
        _periodic_rows(_filing_columns(payload, cik))
    ):
        if fields is None:
            continue
        filed = parse_record_date(fields["filingDate"])
        if policy.start <= filed <= policy.end:
            rows.append(
                _filing_observation(
                    payload.reference, index, cik, fields, filed
                )
            )
    return tuple(rows)


def _periodic_rows(
    columns: dict[str, JsonValue],
) -> tuple[dict[str, JsonValue] | None, ...]:
    forms = columns.get("form")
    if not isinstance(forms, list):
        raise ValueError("SEC filing forms missing")
    aligned = {
        key: values
        for key, values in columns.items()
        if isinstance(values, list)
    }
    if len(aligned) != len(columns) or any(
        len(values) != len(forms) for values in aligned.values()
    ):
        raise ValueError("SEC filing columns are not aligned")
    return tuple(
        (
            {key: values[index] for key, values in aligned.items()}
            if isinstance(form, str) and form in PERIODIC_FORMS
            else None
        )
        for index, form in enumerate(forms)
    )


def _filing_observation(
    source: RawPayloadRef,
    index: int,
    cik: str,
    fields: dict[str, JsonValue],
    filed: date,
) -> FilingObservation:
    accession = _accession(fields["accessionNumber"])
    form = str(fields["form"])
    key = _filing_document(cik, accession, fields.get("primaryDocument"))
    reported = _reported_date(fields.get("reportDate"))
    accepted, unresolved = parse_filing_acceptance(
        fields.get("acceptanceDateTime")
    )
    return FilingObservation(
        cik,
        accession,
        form,
        filed,
        reported,
        accepted,
        unresolved,
        key,
        source,
        index,
    )


def _accession(value: object) -> str:
    if not isinstance(value, str) or not is_filing_accession(value):
        raise ValueError("invalid SEC filing accession")
    return value


def _reported_date(value: JsonValue) -> date | None:
    return None if value in (None, "") else parse_record_date(value)


def _filing_document(
    cik: str, accession: str, document: object
) -> FilingDocument | None:
    if document in (None, ""):
        return None
    if not isinstance(document, str) or not is_primary_document(document):
        raise ValueError("invalid SEC filing document")
    return FilingDocument(cik, accession, document)


def _facts_snapshot(
    payload: CommittedRawPayload, cik: str
) -> tuple[str, frozenset[str]]:
    # The adapter already inspected this page. Re-decode with exact numeric tokens.
    envelope = json.loads(payload.response.body, parse_float=Decimal)
    _check_cik(envelope, cik)
    facts = envelope["facts"]
    if not isinstance(facts, dict):
        raise ValueError("invalid SEC Company Facts payload")
    digest = sha256(
        json.dumps(
            facts, sort_keys=True, separators=(",", ":"), default=_decimal_json
        ).encode("ascii")
    ).hexdigest()
    return digest, _reported_accessions(facts)


def _reported_accessions(facts: dict[str, object]) -> frozenset[str]:
    return frozenset(
        accession
        for taxonomy in facts.values()
        if isinstance(taxonomy, dict)
        for concept in taxonomy.values()
        if isinstance(concept, dict)
        for units in (concept.get("units"),)
        if isinstance(units, dict)
        for rows in units.values()
        if isinstance(rows, list)
        for row in rows
        if isinstance(row, dict)
        for accession in (row.get("accn"),)
        if isinstance(accession, str) and is_filing_accession(accession)
    )


def _decimal_json(value: object) -> dict[str, str]:
    if not isinstance(value, Decimal):
        raise TypeError("unsupported SEC fact value")
    return {"decimal": str(value)}


def _facts_history(
    pages: tuple[CommittedRawPayload, ...], cik: str
) -> tuple[FactsObservation, ...]:
    history: list[FactsObservation] = []
    for page in pages:
        if page.reference.page.dataset != "companyfacts":
            continue
        digest, accessions = _facts_snapshot(page, cik)
        change = (
            "INITIAL"
            if not history
            else _facts_change(history[-1], page.reference, digest)
        )
        history.append(
            FactsObservation(cik, page.reference, digest, change, accessions)
        )
    return tuple(history)


def _facts_change(
    old: FactsObservation, new: RawPayloadRef, digest: str
) -> str:
    if old.source.sha256 == new.sha256:
        return "UNCHANGED_BYTES"
    return "UNCHANGED_FACTS" if old.facts_digest == digest else "CHANGED_FACTS"


def _document_inventory(
    filings: tuple[FilingObservation, ...],
    evidence: tuple[LocalDocumentEvidence, ...],
) -> tuple[
    tuple[LocalDocumentEvidence, ...],
    tuple[FilingDocument, ...],
    tuple[str, ...],
]:
    accessions: dict[str, set[FilingDocument | None]] = {}
    for row in filings:
        accessions.setdefault(row.accession, set()).add(row.document)
    keys: set[FilingDocument] = set()
    unresolved = []
    for accession, documents in sorted(accessions.items()):
        if len(documents) != 1 or None in documents:
            unresolved.append(accession)
        keys.update(
            document
            for document in documents
            if document and len(documents) == 1
        )
    reusable = _local_documents(keys, evidence)
    missing = tuple(sorted(keys - {item.document for item in reusable}))
    return reusable, missing, tuple(unresolved)


def _local_documents(
    keys: set[FilingDocument], evidence: tuple[LocalDocumentEvidence, ...]
) -> tuple[LocalDocumentEvidence, ...]:
    verified: list[LocalDocumentEvidence] = []
    for item in sorted(
        set(evidence), key=lambda item: (item.document, item.sha256, item.path)
    ):
        if item.document not in keys:
            continue
        if (
            item.source_url != item.document.url
            or sha256(item.path.read_bytes()).hexdigest() != item.sha256
        ):
            raise ValueError("invalid local SEC document provenance")
        verified.append(item)
    return tuple(verified)


def _pending_history(
    runs: tuple[SecInventoryRun, ...],
    pages: tuple[CommittedRawPayload, ...],
    policy: SecEvidencePolicy,
) -> tuple[PageRequest, ...]:
    roots = tuple(
        page for page in pages if page.reference.page.dataset == "submissions"
    )
    if not roots:
        return ()
    latest = roots[-1].reference
    captured = {page.reference.page for page in pages}
    pending = {
        page
        for item in runs
        if item.run.receipt.request_id == latest.request_id
        and item.run.receipt.run_id == latest.run_id
        for page in item.run.receipt.pending
        if page not in captured and _relevant_history(page, policy)
    }
    return tuple(sorted(pending, key=lambda page: (page.url, repr(page))))


def _relevant_history(page: PageRequest, policy: SecEvidencePolicy) -> bool:
    return (
        page.dataset == "submissions_history"
        and page.filing_from is not None
        and page.filing_to is not None
        and page.filing_from <= policy.end
        and page.filing_to >= policy.start
    )


def _discovery(
    cik: str,
    policy: SecEvidencePolicy,
    pages: tuple[CommittedRawPayload, ...],
    pending: tuple[PageRequest, ...],
    facts: tuple[FactsObservation, ...],
    filings: tuple[FilingObservation, ...],
) -> tuple[SecDiscovery, ...]:
    roots = tuple(
        page.reference.retrieved_at
        for page in pages
        if page.reference.page.dataset == "submissions"
    )
    submissions = "HISTORY_PENDING" if pending else None
    if not roots or policy.as_of - max(roots) >= policy.discovery_interval:
        submissions = submissions or "SUBMISSIONS_DISCOVERY_DUE"
    facts_reason = _facts_discovery_reason(policy, facts, filings)
    scopes = (
        (Scope.FILINGS, submissions),
        (Scope.FINANCIAL_FACTS, facts_reason),
    )
    return tuple(
        SecDiscovery(cik, scope, reason) for scope, reason in scopes if reason
    )


def _facts_discovery_reason(
    policy: SecEvidencePolicy,
    facts: tuple[FactsObservation, ...],
    filings: tuple[FilingObservation, ...],
) -> str | None:
    if (
        not facts
        or policy.as_of - facts[-1].source.retrieved_at
        >= policy.facts_interval
    ):
        return "COMPANY_FACTS_DISCOVERY_DUE"
    if _new_accession_since(filings, facts[-1]):
        return "NEW_ACCESSION_OBSERVED"
    return None


def _new_accession_since(
    filings: tuple[FilingObservation, ...], last: FactsObservation
) -> bool:
    previously_seen = {
        row.accession
        for row in filings
        if row.source.retrieved_at <= last.source.retrieved_at
    }
    known = previously_seen | last.reported_accessions
    return any(row.accession not in known for row in filings)


def plan_sec_evidence(
    target: SecTarget,
    policy: SecEvidencePolicy,
    archives: tuple[Path, ...],
    documents: tuple[LocalDocumentEvidence, ...] = (),
) -> SecEvidencePlan:
    """Return offline discovery proposals and document gaps for one issuer."""
    if status := _filing_regime_block(target):
        return SecEvidencePlan(status)
    cik = _verified_cik(target, policy)
    if cik is None:
        return SecEvidencePlan("CIK_IDENTITY_BLOCKED")
    return plan_sec_issuer_evidence(cik, policy, archives, documents)


def plan_sec_issuer_evidence(
    cik: str,
    policy: SecEvidencePolicy,
    archives: tuple[Path, ...],
    documents: tuple[LocalDocumentEvidence, ...] = (),
) -> SecEvidencePlan:
    """Plan raw corporate filing evidence for a caller-selected explicit CIK."""
    if not is_issuer_cik(cik):
        return SecEvidencePlan("CIK_IDENTITY_BLOCKED")
    try:
        return _plan_inventory(cik, policy, archives, documents)
    except (
        AcquisitionError,
        RawCaptureError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
    ):
        return SecEvidencePlan("EVIDENCE_BLOCKED", cik)


def _filing_regime_block(target: SecTarget) -> str | None:
    if target.symbol == "SPY" and target.regime is FilingRegime.FUND_TRUST:
        return "FUND_PERIODIC_FORMS_OUT_OF_SCOPE"
    if (
        target.symbol not in CORPORATE_SYMBOLS
        or target.regime is not FilingRegime.CORPORATE_PERIODIC
    ):
        return "FILING_REGIME_BLOCKED"
    return None


def _plan_inventory(
    cik: str,
    policy: SecEvidencePolicy,
    archives: tuple[Path, ...],
    documents: tuple[LocalDocumentEvidence, ...],
) -> SecEvidencePlan:
    runs = _eligible_runs(archives, cik, policy.as_of)
    pages = _inventory_pages(runs)
    filings = _filing_inventory(pages, cik, policy)
    facts = _facts_history(pages, cik)
    reused, missing, unresolved = _document_inventory(filings, documents)
    pending = _pending_history(runs, pages, policy)
    captured = _captured_documents(runs)
    return SecEvidencePlan(
        "PLAN_ONLY",
        cik,
        filings,
        facts,
        reused,
        tuple(doc for doc in missing if doc.url not in captured),
        unresolved,
        _discovery(cik, policy, pages, pending, facts, filings),
        pending,
        tuple(run.run.receipt for run in runs),
        tuple(ref for url in sorted(captured) for ref in captured[url]),
    )


def _captured_documents(
    runs: tuple[SecInventoryRun, ...],
) -> dict[str, list[RawPayloadRef]]:
    captured: dict[str, list[RawPayloadRef]] = {}
    for item in runs:
        target = item.run.request.primary_document
        if target is not None and item.run.batch is not None:
            (payload,) = item.run.batch.payloads
            captured.setdefault(target.url, []).append(payload.reference)
    return captured


def _filing_inventory(
    pages: tuple[CommittedRawPayload, ...], cik: str, policy: SecEvidencePolicy
) -> tuple[FilingObservation, ...]:
    return tuple(
        row
        for page in pages
        if page.reference.page.dataset
        in ("submissions", "submissions_history")
        for row in _filing_rows(page, cik, policy)
    )
