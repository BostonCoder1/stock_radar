"""Fundamental evidence retrieval through the shared orchestration graph."""

from dataclasses import asdict, dataclass, replace
from time import monotonic_ns

from stock_radar.agents.harness.bundles import (
    EvidenceBundle,
    MemoryCode,
    MemoryEntry,
    bundle_scope,
)
from stock_radar.agents.harness.contracts import (
    ContractError,
    Role,
    RunManifest,
)
from stock_radar.agents.harness.evidence import (
    IdentityStatus,
    TargetVerification,
)
from stock_radar.agents.harness.orchestration import (
    RETRIEVAL_OBSERVER,
    RunExecution,
    ToolStep,
    WorkflowScript,
    run_script,
)
from stock_radar.agents.harness.state import CLOCK, StopReason
from stock_radar.agents.tools.contracts import (
    ErrorCode,
    FilingArgs,
    FinancialArgs,
    ToolId,
    fingerprint,
)

from .contracts import (
    ConceptSelection,
    CoverageCode,
    CoverageItem,
    FundamentalEvidenceBundle,
    FundamentalQuery,
    FundamentalRetrieval,
    RetrievalStatus,
)
from .selection import (
    associate_filings,
    compare_candidates,
    fact_order,
    filing_order,
    label,
    matches_fiscal,
    period_issues,
)


@dataclass(frozen=True, slots=True)
class _Read:
    step: ToolStep
    outcome: EvidenceBundle | ErrorCode
    entries: tuple[MemoryEntry, ...]


def retrieve_fundamentals(
    manifest: RunManifest,
    target: TargetVerification,
    query: FundamentalQuery,
    *,
    clock: CLOCK = monotonic_ns,
) -> FundamentalRetrieval:
    """Retrieve canonical facts and filing associations for the authorized target."""
    if not isinstance(query, FundamentalQuery) or not isinstance(
        target, TargetVerification
    ):
        raise ContractError(
            "typed fundamental query and verified target required"
        )
    query = _ordered_query(query)
    steps = _steps(query)
    received: list[_Read] = []
    execution = run_script(
        manifest,
        WorkflowScript(_fundamental_target(target), steps, None),
        clock=clock,
        retrieval_observer=_collect(received),
    )
    return FundamentalRetrieval(
        _assemble(execution, query, steps, received), execution
    )


def _fundamental_target(target: TargetVerification) -> TargetVerification:
    if (
        target.issuer_cik is None
        and target.identity_status is IdentityStatus.VERIFIED
    ):
        return replace(target, identity_status=IdentityStatus.UNRESOLVED)
    return target


def _collect(received: list[_Read]) -> RETRIEVAL_OBSERVER:
    def collect(
        step: ToolStep,
        outcome: EvidenceBundle | ErrorCode,
        entries: tuple[MemoryEntry, ...],
    ) -> None:
        received.append(_Read(step, outcome, entries))

    return collect


def _ordered_query(query: FundamentalQuery) -> FundamentalQuery:
    return replace(
        query,
        concepts=tuple(sorted(query.concepts, key=_concept_key)),
        filings=tuple(sorted(query.filings, key=_filing_key)),
    )


def _concept_key(selection: ConceptSelection) -> tuple[str, str, str]:
    return (
        selection.concept.value,
        selection.unit or "",
        selection.revision_id or "",
    )


def _filing_key(selection: FilingArgs) -> tuple[str, str, str, int]:
    return (
        selection.form or "",
        selection.accession or "",
        selection.revision_id or "",
        selection.limit,
    )


def _steps(query: FundamentalQuery) -> tuple[ToolStep, ...]:
    facts = (
        ToolStep(
            Role.FUNDAMENTAL,
            ToolId.FINANCIAL_FACTS,
            item.arguments(query.per_concept_limit),
            allow_absence=True,
        )
        for item in query.concepts
    )
    filings = (
        ToolStep(
            Role.FUNDAMENTAL, ToolId.SEC_FILINGS, item, allow_absence=True
        )
        for item in query.filings
    )
    return (*facts, *filings)


def _select(
    received: list[_Read],
    query: FundamentalQuery,
) -> tuple[tuple[MemoryEntry, ...], tuple[MemoryEntry, ...]]:
    facts: dict[str, MemoryEntry] = {}
    filings: dict[str, MemoryEntry] = {}
    for read in received:
        if read.step.tool is ToolId.SEC_FILINGS:
            filings.update(
                (row.reference.evidence_id, row) for row in read.entries
            )
        else:
            facts.update(
                (row.reference.evidence_id, row)
                for row in read.entries
                if matches_fiscal(row, query.fiscal)
            )
    return tuple(sorted(facts.values(), key=fact_order)), tuple(
        sorted(filings.values(), key=filing_order)
    )


def _assemble(
    execution: RunExecution,
    query: FundamentalQuery,
    steps: tuple[ToolStep, ...],
    received: list[_Read],
) -> FundamentalEvidenceBundle:
    facts, filings = _select(received, query)
    issues = _read_issues(execution, steps, received, query)
    if len(facts) + len(filings) > query.max_records:
        issues.add(CoverageItem(CoverageCode.RECORD_LIMIT, "run"))
        facts, filings = (), ()
    return _bundle(
        execution.result.manifest, query, received, facts, filings, issues
    )


def _bundle(
    manifest: RunManifest,
    query: FundamentalQuery,
    received: list[_Read],
    facts: tuple[MemoryEntry, ...],
    filings: tuple[MemoryEntry, ...],
    issues: set[CoverageItem],
) -> FundamentalEvidenceBundle:
    source = _source_bundles(received)
    links, filing_issues = associate_filings(facts, filings)
    groups = compare_candidates(facts)
    issues.update(filing_issues)
    issues.update(period_issues(facts, groups))
    result = FundamentalEvidenceBundle(
        bundle_scope(manifest),
        source[0].target if source else None,
        query,
        facts,
        filings,
        source,
        links,
        groups,
        tuple(sorted({label(row, "concept") for row in facts})),
        tuple(sorted(issues)),
        _status(facts, issues),
        "",
    )
    return replace(result, digest=fingerprint(asdict(result)))


def _source_bundles(received: list[_Read]) -> tuple[EvidenceBundle, ...]:
    return tuple(
        read.outcome
        for read in received
        if isinstance(read.outcome, EvidenceBundle)
    )


def _status(
    facts: tuple[MemoryEntry, ...], issues: set[CoverageItem]
) -> RetrievalStatus:
    codes = {issue.code for issue in issues}
    if CoverageCode.PIT_INELIGIBLE in codes:
        return RetrievalStatus.PIT_INELIGIBLE
    if CoverageCode.IDENTITY_UNRESOLVED in codes:
        return RetrievalStatus.IDENTITY_UNRESOLVED
    no_data = {
        CoverageCode.MISSING_CONCEPT,
        CoverageCode.MISSING_FILING,
        CoverageCode.NO_MATCHING_PERIOD,
    }
    if not facts and codes <= no_data:
        return RetrievalStatus.NO_DATA
    return (
        RetrievalStatus.INSUFFICIENT_EVIDENCE
        if issues
        else RetrievalStatus.AVAILABLE
    )


_ERROR_CODES = {
    ErrorCode.PIT_INELIGIBLE: CoverageCode.PIT_INELIGIBLE,
    ErrorCode.REVISION_UNAVAILABLE: CoverageCode.UNSUPPORTED_REVISION,
    ErrorCode.RESULT_LIMIT: CoverageCode.RECORD_LIMIT,
}
_STOP_CODES = {
    StopReason.IDENTITY_UNRESOLVED: CoverageCode.IDENTITY_UNRESOLVED,
    StopReason.IDENTITY_CONFLICT: CoverageCode.IDENTITY_UNRESOLVED,
    StopReason.PERMISSION_DENIED: CoverageCode.PERMISSION_DENIED,
    StopReason.TIMEOUT: CoverageCode.TIMEOUT,
    StopReason.BUDGET_EXHAUSTED: CoverageCode.BUDGET_EXHAUSTED,
}


def _read_issues(
    execution: RunExecution,
    steps: tuple[ToolStep, ...],
    received: list[_Read],
    query: FundamentalQuery,
) -> set[CoverageItem]:
    issues = {
        issue
        for read in received
        if (issue := _read_issue(read, query)) is not None
    }
    if execution.result.stop_reason is StopReason.RETRIEVAL_ONLY:
        return issues
    subject = (
        _subject(steps[len(received)]) if len(received) < len(steps) else "run"
    )
    code = _termination_code(execution)
    issues.add(CoverageItem(code, subject))
    issues.update(
        CoverageItem(CoverageCode.NOT_RETRIEVED, _subject(step))
        for step in steps[len(received) + 1 :]
    )
    return issues


def _termination_code(execution: RunExecution) -> CoverageCode:
    if execution.memory_error is MemoryCode.PIT_INELIGIBLE:
        return CoverageCode.PIT_INELIGIBLE
    if execution.memory_error is MemoryCode.IDENTITY_UNRESOLVED:
        return CoverageCode.IDENTITY_UNRESOLVED
    code = (
        _ERROR_CODES.get(execution.tool_error)
        if execution.tool_error is not None
        else None
    )
    return code or _STOP_CODES.get(
        execution.result.stop_reason, CoverageCode.RETRIEVAL_FAILED
    )


def _read_issue(read: _Read, query: FundamentalQuery) -> CoverageItem | None:
    subject = _subject(read.step)
    if isinstance(read.outcome, ErrorCode):
        if read.outcome is ErrorCode.REVISION_UNAVAILABLE:
            return CoverageItem(CoverageCode.UNSUPPORTED_REVISION, subject)
        code = (
            CoverageCode.MISSING_CONCEPT
            if read.step.tool is ToolId.FINANCIAL_FACTS
            else CoverageCode.MISSING_FILING
        )
        return CoverageItem(code, subject)
    if read.step.tool is ToolId.FINANCIAL_FACTS and not any(
        matches_fiscal(entry, query.fiscal) for entry in read.entries
    ):
        return CoverageItem(CoverageCode.NO_MATCHING_PERIOD, subject)
    return None


def _subject(step: ToolStep) -> str:
    if isinstance(step.arguments, FinancialArgs):
        return ":".join(
            value
            for value in (
                step.arguments.concept,
                step.arguments.unit,
                step.arguments.revision_id,
            )
            if value
        )
    assert isinstance(step.arguments, FilingArgs)
    return ":".join(
        value
        for value in (
            step.arguments.form,
            step.arguments.accession,
            step.arguments.revision_id,
        )
        if value
    )
