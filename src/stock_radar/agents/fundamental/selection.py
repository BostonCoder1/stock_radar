"""Period selection and filing associations for admitted SEC evidence."""

from collections import defaultdict
from datetime import date

from stock_radar.agents.harness.bundles import MemoryEntry, OBSERVATION_VALUE

from .contracts import (
    ComparablePeriods,
    CoverageCode,
    CoverageItem,
    FilingLink,
    FiscalSelection,
)


def field(entry: MemoryEntry, name: str) -> OBSERVATION_VALUE:
    return next(
        (value for key, value in entry.observation.fields if key == name), None
    )


def label(entry: MemoryEntry, name: str) -> str:
    value = field(entry, name)
    return value if isinstance(value, str) else ""


def day(entry: MemoryEntry, name: str) -> date:
    value = field(entry, name)
    return value if isinstance(value, date) else date.min


def matches_fiscal(entry: MemoryEntry, criteria: FiscalSelection) -> bool:
    return (
        (
            criteria.year is None
            or field(entry, "observation_fy") == criteria.year
        )
        and (
            criteria.period is None
            or field(entry, "observation_fp") == criteria.period
        )
        and (
            criteria.kind is None
            or field(entry, "period_type") == criteria.kind.value
        )
    )


def fact_order(
    entry: MemoryEntry,
) -> tuple[str, str, date, date, str, str, str]:
    return (
        label(entry, "taxonomy"),
        label(entry, "concept"),
        day(entry, "period_end"),
        day(entry, "period_start"),
        label(entry, "unit"),
        entry.provenance.revision_id,
        entry.provenance.observation_id,
    )


def filing_order(entry: MemoryEntry) -> tuple[date, str, str, str]:
    return (
        day(entry, "filing_date"),
        label(entry, "accession_number"),
        entry.provenance.revision_id,
        entry.provenance.observation_id,
    )


FILING_KEY = tuple[str | None, str, str, date]


def _filing_key(entry: MemoryEntry) -> FILING_KEY:
    return (
        entry.reference.issuer_cik,
        label(entry, "accession_number"),
        label(entry, "form_type"),
        day(entry, "filing_date"),
    )


def associate_filings(
    facts: tuple[MemoryEntry, ...],
    filings: tuple[MemoryEntry, ...],
) -> tuple[tuple[FilingLink, ...], tuple[CoverageItem, ...]]:
    indexed: dict[FILING_KEY, list[MemoryEntry]] = defaultdict(list)
    for filing in filings:
        indexed[_filing_key(filing)].append(filing)
    links: list[FilingLink] = []
    issues: list[CoverageItem] = []
    for fact in facts:
        exact, issue = _link(fact, indexed.get(_filing_key(fact), []))
        links.append(exact)
        if issue is not None:
            issues.append(issue)
    return tuple(links), tuple(issues)


def _link(
    fact: MemoryEntry,
    candidates: list[MemoryEntry],
) -> tuple[FilingLink, CoverageItem | None]:
    pointer = label(fact, "filing_observation_id")
    eligible = [
        row
        for row in candidates
        if not pointer or row.provenance.observation_id == pointer
    ]
    fact_id = fact.reference.evidence_id
    if len(eligible) == 1:
        return FilingLink(fact_id, eligible[0].reference.evidence_id), None
    problem = (
        CoverageCode.AMBIGUOUS_FILING
        if eligible
        else CoverageCode.MISSING_FILING
    )
    return FilingLink(fact_id, None), CoverageItem(problem, fact_id)


COMPARABLE_KEY = tuple[str, str, str, str, str, str]


def _period_key(entry: MemoryEntry) -> COMPARABLE_KEY | None:
    if (
        label(entry, "fiscal_status") != "verified"
        or field(entry, "observation_fy") is None
    ):
        return None
    key = (
        label(entry, "taxonomy"),
        label(entry, "concept"),
        label(entry, "unit"),
        label(entry, "period_kind"),
        label(entry, "period_type"),
        label(entry, "observation_fp"),
    )
    if not all(key) or key[4] == "unresolved":
        return None
    return key


def compare_candidates(
    facts: tuple[MemoryEntry, ...]
) -> tuple[ComparablePeriods, ...]:
    staged: dict[COMPARABLE_KEY, list[MemoryEntry]] = defaultdict(list)
    for entry in facts:
        key = _period_key(entry)
        if key is not None:
            staged[key].append(entry)
    return tuple(
        ComparablePeriods(
            *key, tuple(entry.reference.evidence_id for entry in rows)
        )
        for key, rows in sorted(staged.items())
        if _has_distinct_periods(rows)
    )


def _has_distinct_periods(entries: list[MemoryEntry]) -> bool:
    years = {field(entry, "observation_fy") for entry in entries}
    dates = {
        (day(entry, "period_start"), day(entry, "period_end"))
        for entry in entries
    }
    return len(years) > 1 and len(dates) > 1


def period_issues(
    facts: tuple[MemoryEntry, ...],
    groups: tuple[ComparablePeriods, ...],
) -> set[CoverageItem]:
    units: dict[str, set[str]] = defaultdict(set)
    issues = set()
    comparable = {group.concept for group in groups}
    for fact in facts:
        concept = label(fact, "concept")
        units[concept].add(label(fact, "unit"))
        if _period_key(fact) is None:
            issues.add(
                CoverageItem(
                    CoverageCode.UNRESOLVED_PERIOD, fact.reference.evidence_id
                )
            )
    for concept, reported_units in units.items():
        if len(reported_units) > 1:
            issues.add(CoverageItem(CoverageCode.INCOMPATIBLE_UNITS, concept))
        if concept not in comparable:
            issues.add(
                CoverageItem(CoverageCode.MISSING_COMPARABLE_PERIOD, concept)
            )
    return issues
