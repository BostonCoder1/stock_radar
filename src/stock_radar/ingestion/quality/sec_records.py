"""Validate SEC candidates and preserve exact normalization revisions."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from decimal import Decimal

from stock_radar.ingestion.normalization.sec.admission import (
    SecAdmittedRow,
    SecAdmissionProof,
    reverify_archived_sec_row,
)
from stock_radar.ingestion.contracts.filing_record import (
    FilingRecord,
    FilingRecordLineage,
    filing_document_url,
    is_filing_accession,
    is_filing_form,
    parse_filing_acceptance,
)
from stock_radar.ingestion.contracts.financial_fact import (
    FORM_PATTERN,
    SOURCE_NAME_PATTERN,
    UNIT_PATTERN,
    FactPeriodKind,
    FinancialFact,
    FinancialFactLineage,
    _validate_fiscal_labels,
    is_issuer_cik,
)
from stock_radar.ingestion.contracts.normalization_results import (
    InvalidNormalizationBatchError,
)
from stock_radar.ingestion.contracts.provider_types import Provider
from stock_radar.ingestion.contracts.quality_pit import (
    SEC_FACT_QUALITY_POLICY,
    SEC_FILING_QUALITY_POLICY,
    FindingCode,
    FindingLocation,
    PriceBarProvenance,
    QualityField,
    QualityFinding,
    QualityPitResult,
    QualitySeverity,
    RecordRevisionRef,
    _mark_evaluator_issued,
    sec_record_revision,
    unverified_disposition,
)
from stock_radar.ingestion.contracts.raw_capture import (
    CommittedRawBatch,
    RawBatchUnavailableError,
)
from stock_radar.ingestion.normalization.sec.filing_records import (
    normalize_sec_filing_records,
    normalize_sec_filing_records_fixture,
)
from stock_radar.ingestion.normalization.sec.financial_facts import (
    normalize_sec_financial_facts,
    normalize_sec_financial_facts_fixture,
)
from stock_radar.ingestion.raw_capture.sqlite_store import SqliteRawStore


@dataclass(frozen=True, slots=True)
class _FilingCorroboration:
    finding: QualityFinding | None
    revisions: tuple[RecordRevisionRef, ...]


def evaluate_financial_fact_quality(fact: FinancialFact) -> QualityPitResult:
    """Evaluate canonical quality without source or filing corroboration."""
    return _evaluate(fact, None, _corroboration(None, fact))


def evaluate_filing_record_quality(record: FilingRecord) -> QualityPitResult:
    """Evaluate canonical quality without establishing raw provenance."""
    return _evaluate(record, None)


def evaluate_financial_fact_quality_fixture(
    fact: FinancialFact,
    batch: CommittedRawBatch,
    *,
    filing_batch: CommittedRawBatch | None = None,
) -> QualityPitResult:
    """Compare synthetic evidence without granting durable provenance."""
    corroboration = _corroboration(_fixture_filings(filing_batch), fact)
    if not _contains_capture(batch, fact.lineage):
        return _evaluate(fact, None, corroboration, unsupported=True)
    facts = _fixture_facts(batch)
    return _evaluate(fact, facts, corroboration, unsupported=facts is None)


def evaluate_filing_record_quality_fixture(
    record: FilingRecord,
    batch: CommittedRawBatch,
) -> QualityPitResult:
    """Exercise recent and historical mappings on synthetic evidence."""
    if not _contains_capture(batch, record.lineage):
        return _evaluate(record, None, unsupported=True)
    records = _fixture_filings(batch)
    return _evaluate(record, records, unsupported=records is None)


def _contains_capture(
    batch: CommittedRawBatch,
    lineage: FinancialFactLineage | FilingRecordLineage,
) -> bool:
    if not isinstance(batch, CommittedRawBatch) or not isinstance(
        batch.payloads, tuple
    ):
        return False
    if (batch.request.run_id, batch.request.request_id) != (
        lineage.run_id,
        lineage.request_id,
    ):
        return False
    return any(
        (ref.source, ref.run_id, ref.request_id, ref.raw_payload_id)
        == (
            lineage.provider,
            lineage.run_id,
            lineage.request_id,
            lineage.raw_payload_id,
        )
        for ref in (payload.reference for payload in batch.payloads)
    )


def _fixture_facts(
    batch: CommittedRawBatch,
) -> tuple[FinancialFact, ...] | None:
    try:
        return normalize_sec_financial_facts_fixture(batch).facts
    except InvalidNormalizationBatchError:
        return None


def _fixture_filings(
    batch: CommittedRawBatch | None,
) -> tuple[FilingRecord, ...] | None:
    if batch is None:
        return None
    try:
        return normalize_sec_filing_records_fixture(batch).records
    except InvalidNormalizationBatchError:
        return None


def evaluate_archived_sec_quality(
    proof: SecAdmissionProof,
    archives: tuple[Path, ...],
    *,
    source_archive: Path | None = None,
) -> QualityPitResult:
    """Use the approved archived-evidence verifier and existing SEC evaluator."""
    admitted = reverify_archived_sec_row(proof, archives)
    if (
        source_archive is not None
        and admitted.source_archive != source_archive.resolve()
    ):
        raise ValueError("canonical store must own the source payload")
    return _admitted_sec_quality(admitted)


def _admitted_sec_quality(admitted: SecAdmittedRow) -> QualityPitResult:
    record = admitted.record
    if isinstance(record, FinancialFact):
        return _archived_fact_quality(record, admitted.filing)
    return _evaluate(record, (record,), verified=True)


def _archived_fact_quality(
    fact: FinancialFact, filing: FilingRecord
) -> QualityPitResult:
    quality = _evaluate(filing, (filing,), verified=True)
    if (
        quality.provenance
        is not PriceBarProvenance.SEC_SOURCE_REVISION_VERIFIED
    ):
        raise ValueError("archived corroborating filing failed quality")
    return _evaluate(
        fact, (fact,), _corroboration((filing,), fact), verified=True
    )


def evaluate_verified_financial_fact_quality(
    fact: FinancialFact,
    store: SqliteRawStore,
    *,
    filing_capture: tuple[str, str] | None = None,
) -> QualityPitResult:
    """Use the production Company Facts gate before checking the exact row."""
    locator = sec_record_revision(fact).lineage
    if locator.run_id is None or locator.request_id is None:
        return evaluate_financial_fact_quality(fact)
    facts = normalize_sec_financial_facts(
        store, locator.run_id, locator.request_id
    ).facts
    filings = _verified_corroboration(store, filing_capture)
    return _evaluate(fact, facts, _corroboration(filings, fact), verified=True)


def evaluate_verified_filing_record_quality(
    record: FilingRecord,
    store: SqliteRawStore,
) -> QualityPitResult:
    """Use the production submissions gate before checking the exact row."""
    locator = sec_record_revision(record).lineage
    if locator.run_id is None or locator.request_id is None:
        return evaluate_filing_record_quality(record)
    records = normalize_sec_filing_records(
        store, locator.run_id, locator.request_id
    ).records
    return _evaluate(record, records, verified=True)


def _verified_corroboration(
    store: SqliteRawStore,
    capture: tuple[str, str] | None,
) -> tuple[FilingRecord, ...] | None:
    if capture is None:
        return None
    try:
        return normalize_sec_filing_records(store, *capture).records
    except (RawBatchUnavailableError, InvalidNormalizationBatchError):
        return None


def _evaluate(
    candidate: FinancialFact | FilingRecord,
    records: tuple[FinancialFact, ...] | tuple[FilingRecord, ...] | None,
    corroboration: _FilingCorroboration | None = None,
    *,
    unsupported: bool = False,
    verified: bool = False,
) -> QualityPitResult:
    findings = (
        _fact_findings(candidate)
        if isinstance(candidate, FinancialFact)
        else _filing_findings(candidate)
    )
    source = _source_finding(candidate, records, unsupported)
    filing_finding = corroboration.finding if corroboration else None
    all_findings = findings + tuple(
        item for item in (filing_finding, source) if item is not None
    )
    provenance = (
        PriceBarProvenance.SEC_SOURCE_REVISION_VERIFIED
        if verified and source is None and not findings
        else PriceBarProvenance.UNVERIFIED
    )
    revisions = corroboration.revisions if corroboration else ()
    return _result(candidate, all_findings, provenance, revisions)


def _result(
    candidate: FinancialFact | FilingRecord,
    findings: tuple[QualityFinding, ...],
    provenance: PriceBarProvenance,
    corroborating_revisions: tuple[RecordRevisionRef, ...],
) -> QualityPitResult:
    status, reason = unverified_disposition(findings)
    policy = (
        SEC_FACT_QUALITY_POLICY
        if isinstance(candidate, FinancialFact)
        else SEC_FILING_QUALITY_POLICY
    )
    result = QualityPitResult(
        candidate,
        sec_record_revision(candidate),
        findings,
        status,
        None,
        (reason,),
        (),
        policy,
        corroborating_filing_revisions=corroborating_revisions,
    )
    return _mark_evaluator_issued(result, provenance)


def _source_finding(
    candidate: FinancialFact | FilingRecord,
    records: tuple[FinancialFact, ...] | tuple[FilingRecord, ...] | None,
    unsupported: bool,
) -> QualityFinding | None:
    if records is None:
        return _raw_context_warning(unsupported)
    matches = tuple(
        record for record in records if record.lineage == candidate.lineage
    )
    if len(matches) == 1 and _records_equal(matches[0], candidate):
        return None
    field = (
        _mismatch_field(matches[0], candidate)
        if len(matches) == 1
        else QualityField.LINEAGE
    )
    return QualityFinding(
        FindingCode.SEC_SOURCE_MISMATCH,
        QualitySeverity.ERROR,
        FindingLocation.RAW_CAPTURE,
        field,
    )


def _raw_context_warning(unsupported: bool) -> QualityFinding:
    code = (
        FindingCode.RAW_CONTEXT_UNSUPPORTED
        if unsupported
        else FindingCode.RAW_CONTEXT_MISSING
    )
    return QualityFinding(
        code, QualitySeverity.WARNING, FindingLocation.RAW_CAPTURE
    )


def _records_equal(
    left: FinancialFact | FilingRecord, right: FinancialFact | FilingRecord
) -> bool:
    if isinstance(right, FinancialFact) and not _finite_decimal(right.value):
        return False
    return left == right


def _mismatch_field(
    source: FinancialFact | FilingRecord,
    candidate: FinancialFact | FilingRecord,
) -> QualityField:
    if source.issuer_cik != candidate.issuer_cik:
        return QualityField.ISSUER_CIK
    if source.accession_number != candidate.accession_number:
        return QualityField.ACCESSION
    if isinstance(source, FinancialFact) and isinstance(
        candidate, FinancialFact
    ):
        if source.original_unit != candidate.original_unit:
            return QualityField.UNIT
        if (source.taxonomy, source.concept) != (
            candidate.taxonomy,
            candidate.concept,
        ):
            return QualityField.SOURCE_BRANCH
    return QualityField.REVISION


def _corroboration(
    filings: tuple[FilingRecord, ...] | None,
    fact: FinancialFact,
) -> _FilingCorroboration:
    applicable = tuple(
        record
        for record in filings or ()
        if record.accession_number == fact.accession_number
    )
    claims = {
        (record.issuer_cik, record.form_type, record.filing_date)
        for record in applicable
    }
    return _FilingCorroboration(
        _corroboration_finding(fact, claims),
        tuple(sec_record_revision(record) for record in applicable),
    )


def _corroboration_finding(
    fact: FinancialFact,
    claims: set[tuple[str, str, date]],
) -> QualityFinding | None:
    location = FindingLocation.FILING_CORROBORATION
    if not claims:
        code = FindingCode.SEC_FILING_CORROBORATION_MISSING
    elif len(claims) > 1:
        code = FindingCode.SEC_FILING_CORROBORATION_UNSUPPORTED
    elif (fact.issuer_cik, fact.form_type, fact.filing_date) not in claims:
        return QualityFinding(
            FindingCode.SEC_FILING_CORROBORATION_MISMATCH,
            QualitySeverity.ERROR,
            location,
        )
    else:
        return None
    return QualityFinding(code, QualitySeverity.WARNING, location)


def _finding(code: FindingCode, field: QualityField) -> QualityFinding:
    return QualityFinding(
        code, QualitySeverity.ERROR, FindingLocation.CANDIDATE, field
    )


def _identity_findings(
    cik: str, accession: str, valid_form: bool
) -> tuple[QualityFinding, ...]:
    checks = (
        (is_issuer_cik(cik), QualityField.ISSUER_CIK),
        (is_filing_accession(accession), QualityField.ACCESSION),
        (valid_form, QualityField.FORM),
    )
    return tuple(
        _finding(FindingCode.INVALID_SEC_IDENTITY, field)
        for valid, field in checks
        if not valid
    )


def _finite_decimal(value: object) -> bool:
    return isinstance(value, Decimal) and value.is_finite()


def _fact_period_valid(fact: FinancialFact) -> bool:
    if type(fact.period_end) is not date:
        return False
    if fact.period_kind is FactPeriodKind.INSTANT:
        return fact.period_start is None
    return (
        fact.period_kind is FactPeriodKind.DURATION
        and type(fact.period_start) is date
        and fact.period_start <= fact.period_end
    )


def _fiscal_labels_valid(fact: FinancialFact) -> bool:
    try:
        _validate_fiscal_labels(fact)
    except ValueError:
        return False
    return True


def _fact_findings(fact: FinancialFact) -> tuple[QualityFinding, ...]:
    form_ok = (
        isinstance(fact.form_type, str)
        and FORM_PATTERN.fullmatch(fact.form_type) is not None
    )
    identity = _identity_findings(
        fact.issuer_cik, fact.accession_number, form_ok
    )
    return identity + _fact_value_findings(fact) + _fact_lineage_findings(fact)


def _fact_value_findings(fact: FinancialFact) -> tuple[QualityFinding, ...]:
    checks = (
        (
            _finite_decimal(fact.value),
            FindingCode.INVALID_DECIMAL,
            QualityField.VALUE,
        ),
        (
            _valid_unit(fact.original_unit),
            FindingCode.INVALID_SEC_UNIT,
            QualityField.UNIT,
        ),
    )
    return _failed_checks(checks) + _fact_date_findings(fact)


def _fact_date_findings(fact: FinancialFact) -> tuple[QualityFinding, ...]:
    checks = (
        (
            _fact_period_valid(fact) and _fiscal_labels_valid(fact),
            FindingCode.INVALID_SEC_PERIOD,
            QualityField.PERIOD,
        ),
        (
            type(fact.filing_date) is date,
            FindingCode.INVALID_SEC_DATE,
            QualityField.FILING_DATE,
        ),
    )
    return _failed_checks(checks)


def _failed_checks(
    checks: tuple[tuple[bool, FindingCode, QualityField], ...],
) -> tuple[QualityFinding, ...]:
    return tuple(
        _finding(code, field) for valid, code, field in checks if not valid
    )


def _valid_unit(value: object) -> bool:
    return isinstance(value, str) and UNIT_PATTERN.fullmatch(value) is not None


def _fact_lineage_findings(fact: FinancialFact) -> tuple[QualityFinding, ...]:
    lineage = fact.lineage
    if not isinstance(lineage, FinancialFactLineage) or not _sec_lineage_valid(
        lineage
    ):
        return (_finding(FindingCode.INVALID_LINEAGE, QualityField.LINEAGE),)
    names = (fact.taxonomy, fact.concept)
    if names != (lineage.taxonomy, lineage.concept) or any(
        not isinstance(name, str)
        or SOURCE_NAME_PATTERN.fullmatch(name) is None
        for name in names
    ):
        return (
            _finding(FindingCode.INVALID_LINEAGE, QualityField.SOURCE_BRANCH),
        )
    if fact.original_unit != lineage.original_unit:
        return (_finding(FindingCode.INVALID_SEC_UNIT, QualityField.UNIT),)
    return ()


def _sec_lineage_valid(
    lineage: FinancialFactLineage | FilingRecordLineage,
) -> bool:
    index = (
        lineage.record_index
        if isinstance(lineage, FinancialFactLineage)
        else lineage.row_index
    )
    return (
        lineage.provider is Provider.SEC_EDGAR
        and type(index) is int
        and index >= 0
        and _is_utc(lineage.ingested_at)
        and all(
            type(value) is str and bool(value.strip())
            for value in (
                lineage.run_id,
                lineage.request_id,
                lineage.raw_payload_id,
            )
        )
    )


def _is_utc(value: object) -> bool:
    return isinstance(value, datetime) and value.utcoffset() == timedelta(0)


def _filing_findings(record: FilingRecord) -> tuple[QualityFinding, ...]:
    identity = _identity_findings(
        record.issuer_cik,
        record.accession_number,
        is_filing_form(record.form_type),
    )
    return (
        identity
        + _filing_metadata_findings(record)
        + _filing_date_findings(record)
    )


def _filing_metadata_findings(
    record: FilingRecord,
) -> tuple[QualityFinding, ...]:
    checks = (
        (
            _acceptance_valid(record),
            FindingCode.INVALID_SEC_ACCEPTANCE,
            QualityField.ACCEPTANCE,
        ),
        (
            _document_valid(record),
            FindingCode.INVALID_SEC_DOCUMENT,
            QualityField.DOCUMENT,
        ),
        (
            _filing_lineage_valid(record.lineage),
            FindingCode.INVALID_LINEAGE,
            QualityField.LINEAGE,
        ),
    )
    return _failed_checks(checks)


def _filing_date_findings(record: FilingRecord) -> tuple[QualityFinding, ...]:
    checks = (
        (
            type(record.filing_date) is date,
            FindingCode.INVALID_SEC_DATE,
            QualityField.FILING_DATE,
        ),
        (
            record.report_date is None or type(record.report_date) is date,
            FindingCode.INVALID_SEC_DATE,
            QualityField.REPORT_DATE,
        ),
    )
    return _failed_checks(checks)


def _filing_lineage_valid(lineage: FilingRecordLineage) -> bool:
    return (
        isinstance(lineage, FilingRecordLineage)
        and lineage.dataset in ("submissions", "submissions_history")
        and _sec_lineage_valid(lineage)
    )


def _acceptance_valid(record: FilingRecord) -> bool:
    if record.accepted_at is not None:
        return (
            _is_utc(record.accepted_at) and record.acceptance_evidence is None
        )
    if record.acceptance_evidence is None:
        return True
    try:
        accepted, unresolved = parse_filing_acceptance(
            record.acceptance_evidence
        )
    except ValueError:
        return False
    return accepted is None and unresolved is not None


def _document_valid(record: FilingRecord) -> bool:
    if record.primary_document is None:
        return record.document_url is None
    try:
        expected = filing_document_url(
            record.issuer_cik, record.accession_number, record.primary_document
        )
    except ValueError:
        return False
    return record.document_url == expected
