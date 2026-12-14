"""Metric definitions and immutable calculation contracts."""

from dataclasses import asdict, dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType

from stock_radar.agents.harness.bundles import BundleScope
from stock_radar.agents.harness.contracts import ContractError, validate_ids
from stock_radar.agents.harness.evidence import EvidenceRef, PitStatus
from stock_radar.agents.tools.contracts import Provenance, canonical_json

from .contracts import Concept, PeriodType


CALCULATOR_VERSION = "2b-v1"


class MetricId(StrEnum):
    REVENUE_YOY = "revenue_yoy"
    NET_INCOME_YOY = "net_income_yoy"
    DILUTED_EPS_YOY = "diluted_eps_yoy"
    REVENUE_QOQ = "revenue_qoq"
    NET_INCOME_QOQ = "net_income_qoq"
    DILUTED_EPS_QOQ = "diluted_eps_qoq"
    OPERATING_MARGIN = "operating_margin"
    NET_MARGIN = "net_margin"
    OPERATING_CASH_FLOW = "operating_cash_flow"
    CAPITAL_EXPENDITURE = "capital_expenditure"
    FREE_CASH_FLOW = "free_cash_flow"
    FREE_CASH_FLOW_MARGIN = "free_cash_flow_margin"
    TOTAL_DEBT = "total_debt"
    DEBT_TO_EQUITY = "debt_to_equity"
    CASH_TO_DEBT = "cash_to_debt"
    CURRENT_RATIO = "current_ratio"
    BASIC_EPS = "basic_eps"
    DILUTED_EPS = "diluted_eps"
    EPS_DILUTION_GAP = "eps_dilution_gap"


class MetricStatus(StrEnum):
    CALCULATED = "calculated"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    INCOMPARABLE_PERIODS = "incomparable_periods"
    UNIT_MISMATCH = "unit_mismatch"
    REVISION_AMBIGUOUS = "revision_ambiguous"
    INVALID_DENOMINATOR = "invalid_denominator"
    UNRESOLVED_PERIOD = "unresolved_period"
    PIT_INELIGIBLE = "pit_ineligible"
    IDENTITY_UNRESOLVED = "identity_unresolved"
    UNSUPPORTED_METRIC = "unsupported_metric"
    INVALID_SOURCE_VALUE = "invalid_source_value"


class MetricLimitation(StrEnum):
    DESCRIPTIVE_ONLY = "descriptive_only"
    DEBT_COVERAGE_INCOMPLETE = "debt_coverage_incomplete"
    SIGN_TRANSITION = "sign_transition"
    NONPOSITIVE_BASE = "nonpositive_base"
    SIGNED_CAPEX_UNSUPPORTED = "signed_capex_unsupported"
    DISCLOSURE_MISMATCH = "disclosure_mismatch"
    REVISION_NOT_FOUND = "revision_not_found"


class Scale(StrEnum):
    CURRENCY = "currency"
    PER_SHARE = "per_share"
    PERCENT = "percent"
    MULTIPLE = "multiple"


class Formula(StrEnum):
    REPORTED = "reported"
    CAPEX_MAGNITUDE = "capex_magnitude"
    YEAR_OVER_YEAR = "year_over_year_pct"
    SEQUENTIAL = "sequential_quarter_pct"
    MARGIN = "margin_pct"
    FREE_CASH_FLOW = "operating_cash_flow_less_capex"
    FREE_CASH_FLOW_MARGIN = "free_cash_flow_margin_pct"
    RATIO = "ratio"
    DILUTION_GAP = "basic_less_diluted_eps"


@dataclass(frozen=True, slots=True)
class FactSelector:
    concept: Concept
    evidence_id: str | None = None
    end: date | None = None
    start: date | None = None
    period_type: PeriodType | None = None
    revision_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.concept, Concept):
            raise ContractError("recognized financial concept required")
        if self.evidence_id is None and self.end is None:
            raise ContractError(
                "exact evidence ID or observation end required"
            )
        for value in (self.evidence_id, self.revision_id):
            if value is not None:
                validate_ids(value)
        self._validate_period()

    def _validate_period(self) -> None:
        if any(
            value is not None and type(value) is not date
            for value in (self.start, self.end)
        ):
            raise ContractError("date-only period selection required")
        if (
            self.start is not None
            and self.end is not None
            and self.start > self.end
        ):
            raise ContractError("reversed observation period")
        if self.period_type is not None and not isinstance(
            self.period_type, PeriodType
        ):
            raise ContractError("typed observation period required")


@dataclass(frozen=True, slots=True)
class MetricRequest:
    metric: str
    inputs: tuple[FactSelector, ...] = ()

    def __post_init__(self) -> None:
        validate_ids(self.metric)
        if (
            type(self.inputs) is not tuple
            or len(self.inputs) > 3
            or any(type(item) is not FactSelector for item in self.inputs)
        ):
            raise ContractError("bounded ordered fact selectors required")


@dataclass(frozen=True, slots=True)
class ObservationPeriod:
    type: PeriodType
    fiscal_year: int | None
    fiscal_period: str | None
    start: date | None
    end: date


@dataclass(frozen=True, slots=True)
class MetricInput:
    concept: Concept
    value: Decimal
    unit: str
    period: ObservationPeriod
    accession: str
    form: str
    filing_date: date
    filing_relation: str
    reference: EvidenceRef
    provenance: Provenance


@dataclass(frozen=True, slots=True)
class DerivedFinancialMetric:
    request: MetricRequest
    scope: BundleScope
    issuer_cik: str | None
    status: MetricStatus
    amount: Decimal | None
    unit: str | None
    scale: Scale | None
    period: ObservationPeriod | None
    inputs: tuple[MetricInput, ...]
    formula: Formula | None
    calculator_version: str
    pit_status: PitStatus
    known_at: datetime | None
    limitations: tuple[MetricLimitation, ...]
    digest: str

    def to_json(self) -> str:
        return canonical_json(asdict(self))


@dataclass(frozen=True, slots=True)
class MetricSpec:
    formula: Formula
    concepts: tuple[tuple[Concept, ...], ...]
    input_scale: Scale
    output_scale: Scale


_REVENUE = (Concept.REVENUES, Concept.CONTRACT_REVENUE)
_NET = (Concept.NET_INCOME,)
_DILUTED = (Concept.DILUTED_EPS,)
_BASIC = (Concept.BASIC_EPS,)
_CASH_FLOW = (Concept.OPERATING_CASH_FLOW,)
_CAPEX = (Concept.CAPITAL_EXPENDITURE,)


def _growth(
    concepts: tuple[Concept, ...], scale: Scale, formula: Formula
) -> MetricSpec:
    return MetricSpec(formula, (concepts, concepts), scale, Scale.PERCENT)


REGISTRY = MappingProxyType(
    {
        MetricId.REVENUE_YOY: _growth(
            _REVENUE, Scale.CURRENCY, Formula.YEAR_OVER_YEAR
        ),
        MetricId.NET_INCOME_YOY: _growth(
            _NET, Scale.CURRENCY, Formula.YEAR_OVER_YEAR
        ),
        MetricId.DILUTED_EPS_YOY: _growth(
            _DILUTED, Scale.PER_SHARE, Formula.YEAR_OVER_YEAR
        ),
        MetricId.REVENUE_QOQ: _growth(
            _REVENUE, Scale.CURRENCY, Formula.SEQUENTIAL
        ),
        MetricId.NET_INCOME_QOQ: _growth(
            _NET, Scale.CURRENCY, Formula.SEQUENTIAL
        ),
        MetricId.DILUTED_EPS_QOQ: _growth(
            _DILUTED, Scale.PER_SHARE, Formula.SEQUENTIAL
        ),
        MetricId.OPERATING_MARGIN: MetricSpec(
            Formula.MARGIN,
            ((Concept.OPERATING_INCOME,), _REVENUE),
            Scale.CURRENCY,
            Scale.PERCENT,
        ),
        MetricId.NET_MARGIN: MetricSpec(
            Formula.MARGIN, (_NET, _REVENUE), Scale.CURRENCY, Scale.PERCENT
        ),
        MetricId.OPERATING_CASH_FLOW: MetricSpec(
            Formula.REPORTED, (_CASH_FLOW,), Scale.CURRENCY, Scale.CURRENCY
        ),
        MetricId.CAPITAL_EXPENDITURE: MetricSpec(
            Formula.CAPEX_MAGNITUDE, (_CAPEX,), Scale.CURRENCY, Scale.CURRENCY
        ),
        MetricId.FREE_CASH_FLOW: MetricSpec(
            Formula.FREE_CASH_FLOW,
            (_CASH_FLOW, _CAPEX),
            Scale.CURRENCY,
            Scale.CURRENCY,
        ),
        MetricId.FREE_CASH_FLOW_MARGIN: MetricSpec(
            Formula.FREE_CASH_FLOW_MARGIN,
            (_CASH_FLOW, _CAPEX, _REVENUE),
            Scale.CURRENCY,
            Scale.PERCENT,
        ),
        MetricId.CURRENT_RATIO: MetricSpec(
            Formula.RATIO,
            ((Concept.CURRENT_ASSETS,), (Concept.CURRENT_LIABILITIES,)),
            Scale.CURRENCY,
            Scale.MULTIPLE,
        ),
        MetricId.BASIC_EPS: MetricSpec(
            Formula.REPORTED, (_BASIC,), Scale.PER_SHARE, Scale.PER_SHARE
        ),
        MetricId.DILUTED_EPS: MetricSpec(
            Formula.REPORTED, (_DILUTED,), Scale.PER_SHARE, Scale.PER_SHARE
        ),
        MetricId.EPS_DILUTION_GAP: MetricSpec(
            Formula.DILUTION_GAP,
            (_BASIC, _DILUTED),
            Scale.PER_SHARE,
            Scale.PER_SHARE,
        ),
    }
)

INCOMPLETE_DEBT_METRICS = frozenset(
    {
        MetricId.TOTAL_DEBT,
        MetricId.DEBT_TO_EQUITY,
        MetricId.CASH_TO_DEBT,
    }
)
