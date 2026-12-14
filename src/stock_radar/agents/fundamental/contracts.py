"""Typed selection and output for fundamental evidence retrieval."""

from dataclasses import asdict, dataclass
from enum import StrEnum

from stock_radar.agents.harness.bundles import (
    BundleScope,
    EvidenceBundle,
    MemoryEntry,
)
from stock_radar.agents.harness.contracts import ContractError, validate_count
from stock_radar.agents.harness.orchestration import RunExecution
from stock_radar.agents.tools.contracts import (
    FilingArgs,
    FinancialArgs,
    ReadTarget,
    canonical_json,
)


class Concept(StrEnum):
    REVENUES = "Revenues"
    CONTRACT_REVENUE = "RevenueFromContractWithCustomerExcludingAssessedTax"
    NET_INCOME = "NetIncomeLoss"
    BASIC_EPS = "EarningsPerShareBasic"
    DILUTED_EPS = "EarningsPerShareDiluted"
    OPERATING_INCOME = "OperatingIncomeLoss"
    GROSS_PROFIT = "GrossProfit"
    ASSETS = "Assets"
    CURRENT_ASSETS = "AssetsCurrent"
    LIABILITIES = "Liabilities"
    CURRENT_LIABILITIES = "LiabilitiesCurrent"
    EQUITY = "StockholdersEquity"
    OPERATING_CASH_FLOW = "NetCashProvidedByUsedInOperatingActivities"
    CAPITAL_EXPENDITURE = "PaymentsToAcquirePropertyPlantAndEquipment"
    CASH = "CashAndCashEquivalentsAtCarryingValue"
    LONG_TERM_DEBT = "LongTermDebt"


class PeriodType(StrEnum):
    ANNUAL = "annual"
    QUARTER = "quarter"
    YTD = "ytd"
    INSTANT = "instant"
    UNRESOLVED = "unresolved"


@dataclass(frozen=True, slots=True)
class FiscalSelection:
    year: int | None = None
    period: str | None = None
    kind: PeriodType | None = None

    def __post_init__(self) -> None:
        if self.year is not None:
            validate_count(self.year, 1, 9999)
        if self.period is not None and self.period not in (
            "FY",
            "Q1",
            "Q2",
            "Q3",
            "Q4",
        ):
            raise ContractError("unknown observation fiscal period")
        if self.kind is not None and not isinstance(self.kind, PeriodType):
            raise ContractError("typed observation period kind required")


@dataclass(frozen=True, slots=True)
class ConceptSelection:
    concept: Concept
    unit: str | None = None
    revision_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.concept, Concept):
            raise ContractError("recognized SEC concept required")
        self.arguments(1)

    def arguments(self, limit: int) -> FinancialArgs:
        return FinancialArgs(
            self.concept.value, self.unit, self.revision_id, limit
        )


_FORMS = frozenset({"10-K", "10-Q", "10-K/A", "10-Q/A"})
_DEFAULT_FILINGS = (FilingArgs(form="10-K"), FilingArgs(form="10-Q"))


@dataclass(frozen=True, slots=True)
class FundamentalQuery:
    concepts: tuple[ConceptSelection, ...]
    fiscal: FiscalSelection = FiscalSelection()
    filings: tuple[FilingArgs, ...] = _DEFAULT_FILINGS
    per_concept_limit: int = 40
    max_records: int = 128

    def __post_init__(self) -> None:
        if (
            type(self.concepts) is not tuple
            or not 1 <= len(self.concepts) <= 32
            or any(
                type(item) is not ConceptSelection for item in self.concepts
            )
        ):
            raise ContractError("bounded concept selections required")
        _validate_filings(self.filings)
        if len(set(self.concepts)) != len(self.concepts) or len(
            set(self.filings)
        ) != len(self.filings):
            raise ContractError("duplicate retrieval selection")
        if type(self.fiscal) is not FiscalSelection:
            raise ContractError("typed fiscal filter required")
        validate_count(self.per_concept_limit, 1, 100)
        validate_count(self.max_records, 1, 128)


def _validate_filings(filings: tuple[FilingArgs, ...]) -> None:
    if (
        type(filings) is not tuple
        or len(filings) > 8
        or any(
            type(item) is not FilingArgs or item.form not in _FORMS
            for item in filings
        )
    ):
        raise ContractError("bounded approved filing selections required")


class RetrievalStatus(StrEnum):
    AVAILABLE = "available"
    NO_DATA = "no_data"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    PIT_INELIGIBLE = "pit_ineligible"
    IDENTITY_UNRESOLVED = "identity_unresolved"


class CoverageCode(StrEnum):
    MISSING_CONCEPT = "missing_concept"
    MISSING_FILING = "missing_filing"
    AMBIGUOUS_FILING = "ambiguous_filing"
    MISSING_COMPARABLE_PERIOD = "missing_comparable_period"
    UNRESOLVED_PERIOD = "unresolved_period"
    INCOMPATIBLE_UNITS = "incompatible_units"
    UNSUPPORTED_REVISION = "unsupported_revision"
    NO_MATCHING_PERIOD = "no_matching_period"
    NOT_RETRIEVED = "not_retrieved"
    PIT_INELIGIBLE = "pit_ineligible"
    IDENTITY_UNRESOLVED = "identity_unresolved"
    PERMISSION_DENIED = "permission_denied"
    TIMEOUT = "timeout"
    BUDGET_EXHAUSTED = "budget_exhausted"
    RETRIEVAL_FAILED = "retrieval_failed"
    RECORD_LIMIT = "record_limit"


@dataclass(frozen=True, slots=True, order=True)
class CoverageItem:
    code: CoverageCode
    subject: str


@dataclass(frozen=True, slots=True)
class FilingLink:
    fact_evidence_id: str
    filing_evidence_id: str | None


@dataclass(frozen=True, slots=True)
class ComparablePeriods:
    taxonomy: str
    concept: str
    unit: str
    period_kind: str
    period_type: str
    fiscal_period: str
    evidence_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class FundamentalEvidenceBundle:
    scope: BundleScope
    target: ReadTarget | None
    query: FundamentalQuery
    facts: tuple[MemoryEntry, ...]
    filings: tuple[MemoryEntry, ...]
    source_bundles: tuple[EvidenceBundle, ...]
    links: tuple[FilingLink, ...]
    comparable: tuple[ComparablePeriods, ...]
    available_concepts: tuple[str, ...]
    coverage: tuple[CoverageItem, ...]
    status: RetrievalStatus
    digest: str

    def to_json(self) -> str:
        return canonical_json(asdict(self))


@dataclass(frozen=True, slots=True)
class FundamentalRetrieval:
    bundle: FundamentalEvidenceBundle
    execution: RunExecution
