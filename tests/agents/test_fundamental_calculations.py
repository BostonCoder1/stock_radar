"""Financial calculation and evidence-policy regression tests."""

from dataclasses import asdict, replace
from datetime import date, datetime, timezone
from decimal import Decimal, localcontext
from hashlib import sha256
from pathlib import Path
import socket

import pytest

from stock_radar.agents.fundamental.calculations import (
    calculate_metric,
    calculate_metrics,
)
from stock_radar.agents.fundamental.contracts import (
    Concept,
    ConceptSelection,
    FundamentalEvidenceBundle,
    FundamentalQuery,
    PeriodType,
    RetrievalStatus,
)
from stock_radar.agents.fundamental.metrics import (
    DerivedFinancialMetric,
    FactSelector,
    MetricId,
    MetricLimitation,
    MetricRequest,
    MetricStatus,
    ObservationPeriod,
)
from stock_radar.agents.fundamental.retrieval import retrieve_fundamentals
from stock_radar.agents.fundamental.selection import label
from stock_radar.agents.harness.bundles import (
    BundleScope,
    Coverage,
    EvidenceBundle,
    MemoryEntry,
    Observation,
)
from stock_radar.agents.harness.contracts import (
    ArchiveWalkthroughRequest,
    ContractError,
    Experiment,
    ResearchRunRequest,
    Role,
    RunManifest,
    RunPolicy,
)
from stock_radar.agents.harness.evidence import (
    EvidenceRef,
    IdentityStatus,
    PitStatus,
    TargetVerification,
)
from stock_radar.agents.tools.contracts import (
    FilingArgs,
    Provenance,
    ReadTarget,
    ToolId,
)


CIK = "0000000042"
HASH = "a" * 64
CUTOFF = datetime(2026, 12, 9, 23, tzinfo=timezone.utc)
SID = "synthetic-security"
Q2 = ObservationPeriod(
    PeriodType.QUARTER, 2026, "Q2", date(2025, 10, 1), date(2025, 12, 31)
)
Q1 = ObservationPeriod(
    PeriodType.QUARTER, 2026, "Q1", date(2025, 7, 1), date(2025, 9, 30)
)
Q2_PRIOR = ObservationPeriod(
    PeriodType.QUARTER, 2025, "Q2", date(2024, 10, 1), date(2024, 12, 31)
)
FY = ObservationPeriod(
    PeriodType.ANNUAL, 2026, "FY", date(2025, 7, 1), date(2026, 6, 30)
)
FY_PRIOR = ObservationPeriod(
    PeriodType.ANNUAL, 2025, "FY", date(2024, 7, 1), date(2025, 6, 30)
)
YTD = replace(Q2, type=PeriodType.YTD, start=Q1.start)
INSTANT = replace(Q2, type=PeriodType.INSTANT, start=None)
FILED = date(2026, 11, 1)


def _reference(ident: str, cutoff: datetime | None) -> EvidenceRef:
    return EvidenceRef(
        ident,
        "sec_edgar",
        f"rev-{ident}",
        "0",
        "fixture",
        HASH,
        "policy",
        "v1",
        SID if cutoff else None,
        CIK,
        True,
        IdentityStatus.VERIFIED,
        PitStatus.PIT_ELIGIBLE if cutoff else PitStatus.PIT_UNKNOWN,
        cutoff,
        "raw-" + ident,
    )


def _provenance(ref: EvidenceRef) -> Provenance:
    assert ref.raw_payload_id is not None
    return Provenance(
        "sec_edgar",
        f"obs-{ref.evidence_id}",
        ref.revision_id,
        ref.raw_payload_id,
        HASH,
        "provider",
        "request",
        1,
        "0",
        "source-" + ref.evidence_id,
        "fingerprint-" + ref.evidence_id,
        ref.pit_status.value,
        ref.known_at,
    )


def fact(
    ident: str,
    concept: Concept,
    amount: str,
    period: ObservationPeriod = Q2,
    *,
    unit: str = "USD",
    known: datetime | None = None,
    relation: str = "current",
    accession: str = "0000000042-26-000001",
) -> MemoryEntry:
    ref = _reference(ident, known)
    fields = (
        ("concept", concept.value),
        ("value", Decimal(amount)),
        ("unit", unit),
        ("filing_relation", relation),
        ("accession_number", accession),
    )
    return MemoryEntry(
        ref,
        _provenance(ref),
        Observation(
            ToolId.FINANCIAL_FACTS, (*fields, *_fiscal_fields(period))
        ),
    )


def _fiscal_fields(
    period: ObservationPeriod,
) -> tuple[tuple[str, str | int | date | None], ...]:
    kind = "instant" if period.type is PeriodType.INSTANT else "duration"
    return (
        ("taxonomy", "us-gaap"),
        ("form_type", "10-Q"),
        ("filing_date", FILED),
        ("period_kind", kind),
        ("period_type", period.type.value),
        ("period_start", period.start),
        ("period_end", period.end),
        ("observation_fy", period.fiscal_year),
        ("observation_fp", period.fiscal_period),
        (
            "fiscal_status",
            (
                "unresolved"
                if period.type is PeriodType.UNRESOLVED
                else "verified"
            ),
        ),
    )


def _target(historical: bool) -> ReadTarget:
    return (
        ReadTarget(CIK, SID, "SYN", "XNAS", CUTOFF.date(), "binding")
        if historical
        else ReadTarget(CIK, None)
    )


def bundle(
    *facts: MemoryEntry, historical: bool = False
) -> FundamentalEvidenceBundle:
    scope = _scope(historical)
    target = _target(historical)
    query = _query(facts)
    evidence = _financial_bundle(scope, target, facts)
    return FundamentalEvidenceBundle(
        scope,
        target,
        query,
        facts,
        (),
        (evidence,),
        (),
        (),
        tuple(item.concept.value for item in query.concepts),
        (),
        RetrievalStatus.AVAILABLE,
        HASH,
    )


def _scope(historical: bool) -> BundleScope:
    return BundleScope(
        "calculation",
        "fixture",
        HASH,
        not historical,
        CUTOFF if historical else None,
    )


def _query(facts: tuple[MemoryEntry, ...]) -> FundamentalQuery:
    selections = tuple(
        ConceptSelection(Concept(name))
        for name in sorted({label(row, "concept") for row in facts})
    )
    return FundamentalQuery(
        selections or (ConceptSelection(Concept.DILUTED_EPS),), filings=()
    )


def _financial_bundle(
    scope: BundleScope, target: ReadTarget, facts: tuple[MemoryEntry, ...]
) -> EvidenceBundle:
    return EvidenceBundle(
        scope,
        target,
        ToolId.FINANCIAL_FACTS,
        "1b-v1",
        Role.FUNDAMENTAL,
        HASH,
        None,
        tuple(row.reference.evidence_id for row in facts),
        Coverage((), (), ()),
        "bundle",
    )


def request(metric: MetricId, *entries: MemoryEntry) -> MetricRequest:
    return MetricRequest(
        metric,
        tuple(
            FactSelector(
                Concept(label(row, "concept")),
                evidence_id=row.reference.evidence_id,
            )
            for row in entries
        ),
    )


@pytest.mark.parametrize(
    ("metric", "concept", "first", "prior"),
    [
        (MetricId.REVENUE_YOY, Concept.REVENUES, FY, FY_PRIOR),
        (MetricId.NET_INCOME_YOY, Concept.NET_INCOME, Q2, Q2_PRIOR),
        (MetricId.REVENUE_QOQ, Concept.CONTRACT_REVENUE, Q2, Q1),
        (MetricId.NET_INCOME_QOQ, Concept.NET_INCOME, Q2, Q1),
    ],
)
def test_growth_reports_exact_scale_and_period(
    metric: MetricId,
    concept: Concept,
    first: ObservationPeriod,
    prior: ObservationPeriod,
) -> None:
    new, old = fact("new", concept, "125", first), fact(
        "old", concept, "100", prior
    )
    result = calculate_metric(bundle(new, old), request(metric, new, old))
    assert result.status is MetricStatus.CALCULATED
    assert (result.amount, result.unit, result.period) == (
        Decimal(25),
        "%",
        first,
    )
    assert (
        result.pit_status is PitStatus.PIT_UNKNOWN and result.known_at is None
    )
    assert [item.reference.evidence_id for item in result.inputs] == [
        "new",
        "old",
    ]


@pytest.mark.parametrize(
    ("prior", "status"),
    [
        (YTD, MetricStatus.INCOMPARABLE_PERIODS),
        (INSTANT, MetricStatus.INCOMPARABLE_PERIODS),
        (
            replace(Q2_PRIOR, type=PeriodType.UNRESOLVED),
            MetricStatus.UNRESOLVED_PERIOD,
        ),
        (
            replace(Q2_PRIOR, fiscal_period="Q3"),
            MetricStatus.INCOMPARABLE_PERIODS,
        ),
        (
            replace(Q2_PRIOR, start=date(2024, 11, 1)),
            MetricStatus.INCOMPARABLE_PERIODS,
        ),
    ],
)
def test_growth_fails_closed_on_period_mismatch(
    prior: ObservationPeriod, status: MetricStatus
) -> None:
    current = fact("new", Concept.NET_INCOME, "125")
    old = fact("old", Concept.NET_INCOME, "100", prior)
    result = calculate_metric(
        bundle(current, old), request(MetricId.NET_INCOME_YOY, current, old)
    )
    assert result.status is status and result.amount is None


@pytest.mark.parametrize(
    ("base", "current", "limitation"),
    [
        ("0", "10", MetricLimitation.NONPOSITIVE_BASE),
        ("-10", "-1", MetricLimitation.NONPOSITIVE_BASE),
        ("-10", "15", MetricLimitation.SIGN_TRANSITION),
        ("10", "-15", MetricLimitation.SIGN_TRANSITION),
    ],
)
def test_growth_rejects_invalid_bases_and_turnarounds(
    base: str,
    current: str,
    limitation: MetricLimitation,
) -> None:
    new = fact("new", Concept.NET_INCOME, current)
    prior = fact("prior", Concept.NET_INCOME, base, Q2_PRIOR)
    result = calculate_metric(
        bundle(new, prior), request(MetricId.NET_INCOME_YOY, new, prior)
    )
    assert (
        result.amount is None
        and result.status is MetricStatus.INVALID_DENOMINATOR
    )
    assert limitation in result.limitations


@pytest.mark.parametrize(
    ("metric", "concept", "expected"),
    [
        (MetricId.OPERATING_MARGIN, Concept.OPERATING_INCOME, "25"),
        (MetricId.NET_MARGIN, Concept.NET_INCOME, "-12.5"),
    ],
)
def test_margins_preserve_signed_income(
    metric: MetricId, concept: Concept, expected: str
) -> None:
    revenue = fact("revenue", Concept.REVENUES, "200")
    income = fact(
        "income",
        concept,
        "50" if concept is Concept.OPERATING_INCOME else "-25",
    )
    result = calculate_metric(
        bundle(income, revenue), request(metric, income, revenue)
    )
    assert (
        result.status is MetricStatus.CALCULATED
        and result.amount == Decimal(expected)
    )


def test_margin_requires_common_duration_and_disclosure() -> None:
    income = fact("income", Concept.OPERATING_INCOME, "50")
    ytd = fact("ytd", Concept.REVENUES, "200", YTD)
    other = fact(
        "other", Concept.REVENUES, "200", accession="0000000042-26-000002"
    )
    assert (
        calculate_metric(
            bundle(income, ytd),
            request(MetricId.OPERATING_MARGIN, income, ytd),
        ).status
        is MetricStatus.INCOMPARABLE_PERIODS
    )
    result = calculate_metric(
        bundle(income, other),
        request(MetricId.OPERATING_MARGIN, income, other),
    )
    assert result.status is MetricStatus.REVISION_AMBIGUOUS
    assert MetricLimitation.DISCLOSURE_MISMATCH in result.limitations


@pytest.mark.parametrize(
    ("metric", "amount"),
    [
        (MetricId.FREE_CASH_FLOW, "-17.125"),
        (MetricId.FREE_CASH_FLOW_MARGIN, "-17.125"),
        (MetricId.OPERATING_CASH_FLOW, "-10.125"),
        (MetricId.CAPITAL_EXPENDITURE, "7"),
    ],
)
def test_cash_flow_keeps_signed_operations_and_labeled_ytd(
    metric: MetricId, amount: str
) -> None:
    cash = fact("ocf", Concept.OPERATING_CASH_FLOW, "-10.125", YTD)
    capex = fact("capex", Concept.CAPITAL_EXPENDITURE, "7", YTD)
    revenue = fact("revenue", Concept.REVENUES, "100", YTD)
    selections = {
        MetricId.FREE_CASH_FLOW: (cash, capex),
        MetricId.FREE_CASH_FLOW_MARGIN: (cash, capex, revenue),
        MetricId.OPERATING_CASH_FLOW: (cash,),
        MetricId.CAPITAL_EXPENDITURE: (capex,),
    }
    result = calculate_metric(
        bundle(cash, capex, revenue), request(metric, *selections[metric])
    )
    assert result.status is MetricStatus.CALCULATED
    assert result.amount == Decimal(amount) and result.period == YTD


def test_fcf_rejects_signed_negative_capex_and_missing_capex() -> None:
    cash = fact("ocf", Concept.OPERATING_CASH_FLOW, "100")
    capex = fact("capex", Concept.CAPITAL_EXPENDITURE, "-7")
    choice = request(MetricId.FREE_CASH_FLOW, cash, capex)
    result = calculate_metric(bundle(cash, capex), choice)
    assert result.status is MetricStatus.INVALID_SOURCE_VALUE
    assert MetricLimitation.SIGNED_CAPEX_UNSUPPORTED in result.limitations
    assert (
        calculate_metric(bundle(cash), choice).status
        is MetricStatus.INSUFFICIENT_EVIDENCE
    )


def test_current_ratio_requires_one_balance_sheet_date() -> None:
    assets = fact("assets", Concept.CURRENT_ASSETS, "200", INSTANT)
    liabilities = fact("liabs", Concept.CURRENT_LIABILITIES, "80", INSTANT)
    earlier = fact(
        "earlier",
        Concept.CURRENT_LIABILITIES,
        "80",
        replace(INSTANT, end=Q1.end),
    )
    valid = calculate_metric(
        bundle(assets, liabilities),
        request(MetricId.CURRENT_RATIO, assets, liabilities),
    )
    assert (valid.amount, valid.unit) == (Decimal("2.5"), "x")
    bad = calculate_metric(
        bundle(assets, earlier),
        request(MetricId.CURRENT_RATIO, assets, earlier),
    )
    assert bad.status is MetricStatus.INCOMPARABLE_PERIODS


@pytest.mark.parametrize(
    "metric",
    [MetricId.TOTAL_DEBT, MetricId.CASH_TO_DEBT, MetricId.DEBT_TO_EQUITY],
)
def test_debt_requires_more_than_long_term_debt(metric: MetricId) -> None:
    debt = fact("long-debt", Concept.LONG_TERM_DEBT, "100", INSTANT)
    result = calculate_metric(bundle(debt), request(metric, debt))
    assert (
        result.amount is None
        and result.status is MetricStatus.INSUFFICIENT_EVIDENCE
    )
    assert MetricLimitation.DEBT_COVERAGE_INCOMPLETE in result.limitations


@pytest.mark.parametrize(
    ("value", "status"),
    [
        ("NaN", MetricStatus.INVALID_SOURCE_VALUE),
        ("Infinity", MetricStatus.INVALID_SOURCE_VALUE),
        ("1E129", MetricStatus.INVALID_SOURCE_VALUE),
    ],
)
def test_invalid_source_value(value: str, status: MetricStatus) -> None:
    income = fact("income", Concept.OPERATING_CASH_FLOW, value)
    assert (
        calculate_metric(
            bundle(income), request(MetricId.OPERATING_CASH_FLOW, income)
        ).status
        is status
    )


@pytest.mark.parametrize("unit", ["EUR", "USD/shares"])
def test_currency_and_unit_mismatch(unit: str) -> None:
    income = fact("income", Concept.NET_INCOME, "100")
    revenue = fact("revenue", Concept.REVENUES, "200", unit=unit)
    result = calculate_metric(
        bundle(income, revenue), request(MetricId.NET_MARGIN, income, revenue)
    )
    assert (
        result.status is MetricStatus.UNIT_MISMATCH and result.amount is None
    )


def test_mixed_issuer_and_missing_evidence_fail_closed() -> None:
    income = fact("income", Concept.NET_INCOME, "100")
    revenue = fact("revenue", Concept.REVENUES, "200")
    foreign = replace(
        revenue, reference=replace(revenue.reference, issuer_cik="0000000043")
    )
    choice = request(MetricId.NET_MARGIN, income, revenue)
    assert (
        calculate_metric(bundle(income, foreign), choice).status
        is MetricStatus.IDENTITY_UNRESOLVED
    )
    assert (
        calculate_metric(bundle(revenue), choice).status
        is MetricStatus.INSUFFICIENT_EVIDENCE
    )
    assert (
        calculate_metric(bundle(income), choice).status
        is MetricStatus.INSUFFICIENT_EVIDENCE
    )


def test_revisions_require_explicit_selection_when_values_are_identical() -> (
    None
):
    new, old, restated = _restated_eps()
    choice = request(MetricId.DILUTED_EPS_YOY, new, old)
    by_end = FactSelector(
        Concept.DILUTED_EPS, end=Q2_PRIOR.end, period_type=PeriodType.QUARTER
    )
    wide = replace(choice, inputs=(choice.inputs[0], by_end))
    evidence = bundle(new, old, restated)
    assert (
        calculate_metric(evidence, wide).status
        is MetricStatus.REVISION_AMBIGUOUS
    )
    exact = replace(
        wide,
        inputs=(choice.inputs[0], replace(by_end, revision_id="rev-restated")),
    )
    selected = calculate_metric(evidence, exact)
    assert selected.inputs[1].reference.revision_id == "rev-restated"
    assert selected.inputs[1].filing_relation == "comparative"


def _restated_eps() -> tuple[MemoryEntry, MemoryEntry, MemoryEntry]:
    old = fact("old", Concept.DILUTED_EPS, "3.72", Q2_PRIOR, unit="USD/shares")
    restated = fact(
        "restated",
        Concept.DILUTED_EPS,
        "3.72",
        Q2_PRIOR,
        unit="USD/shares",
        relation="comparative",
    )
    new = fact("new", Concept.DILUTED_EPS, "4.92", unit="USD/shares")
    return new, old, restated


@pytest.mark.parametrize(
    "known", [None, datetime(2026, 12, 10, tzinfo=timezone.utc)]
)
def test_ineligible_revision_cannot_enter_derived_historical_value(
    known: datetime | None,
) -> None:
    row = fact("cash", Concept.OPERATING_CASH_FLOW, "7", known=known)
    ref = replace(row.reference, security_id=SID)
    row = replace(row, reference=ref)
    result = calculate_metric(
        bundle(row, historical=True),
        request(MetricId.OPERATING_CASH_FLOW, row),
    )
    assert result.status is MetricStatus.PIT_INELIGIBLE
    assert result.known_at is None and result.amount is None


def _historical_eps() -> tuple[MemoryEntry, MemoryEntry, datetime]:
    early = datetime(2026, 11, 2, tzinfo=timezone.utc)
    old = fact(
        "old",
        Concept.DILUTED_EPS,
        "2",
        Q2_PRIOR,
        unit="USD/shares",
        known=early,
        relation="comparative",
    )
    new = fact(
        "new", Concept.DILUTED_EPS, "3.25", unit="USD/shares", known=CUTOFF
    )
    return old, new, early


def test_calculated_availability_equals_latest_exact_input() -> None:
    old, new, early = _historical_eps()
    result = calculate_metric(
        bundle(old, new, historical=True),
        request(MetricId.DILUTED_EPS_YOY, new, old),
    )
    assert (
        result.amount == Decimal("62.5")
        and result.pit_status is PitStatus.PIT_ELIGIBLE
    )
    assert (
        result.known_at == CUTOFF
        and result.inputs[1].reference.known_at == early
    )
    assert result.inputs[1].provenance.observation_id == "obs-old"


def test_decimal_context_is_local_and_replay_is_byte_identical() -> None:
    old = fact("old", Concept.DILUTED_EPS, "3.72", Q2_PRIOR, unit="USD/shares")
    new = fact("new", Concept.DILUTED_EPS, "4.92", unit="USD/shares")
    growth = request(MetricId.DILUTED_EPS_YOY, new, old)
    unsupported = MetricRequest("unsupported")
    with localcontext() as ctx:
        ctx.prec = 2
        first = calculate_metrics(bundle(old, new), (growth, unsupported))
    replay = calculate_metrics(bundle(new, old), (unsupported, growth))
    assert [row.to_json() for row in first] == [
        row.to_json() for row in replay
    ]
    assert first[0].amount == Decimal("32.25806451612903225806451612903226")
    assert first[1].status is MetricStatus.UNSUPPORTED_METRIC


def test_eps_levels_and_dilution_use_exact_amounts() -> None:
    basic = fact(
        "basic",
        Concept.BASIC_EPS,
        "1.123456789012345678901234567890123456",
        unit="USD/shares",
    )
    diluted = fact("diluted", Concept.DILUTED_EPS, "1.1", unit="USD/shares")
    result = calculate_metric(
        bundle(basic, diluted),
        request(MetricId.EPS_DILUTION_GAP, basic, diluted),
    )
    assert result.amount == Decimal("0.023456789012345678901234567890123456")
    assert result.unit == "USD/shares"
    for metric, item in (
        (MetricId.BASIC_EPS, basic),
        (MetricId.DILUTED_EPS, diluted),
    ):
        level = calculate_metric(bundle(item), request(metric, item))
        assert level.amount == level.inputs[0].value
        assert level.status is MetricStatus.CALCULATED


def _forbid_network(*args: object, **kwargs: object) -> None:
    raise AssertionError("unexpected external connection")


_MSFT = "0000789019"
_MSFT_SECURITY = "stock-radar-equity-BBG001S5TD05"
_MSFT_CURRENT = (
    "9a66008aada59f52acea139562d71293cbaf7593ed3dfb768c2b89eba4c67786"
)
_MSFT_PRIOR = (
    "54b0ca69bbd151831f8cae4273f728da4b597d9110b8773d8f4bd507cd4d776e"
)


def _msft_manifest(strict: bool) -> tuple[RunManifest, TargetVerification]:
    req: ResearchRunRequest | ArchiveWalkthroughRequest
    if strict:
        req = ResearchRunRequest(
            "msft", _MSFT_SECURITY, CUTOFF, Experiment.E3, "data", "metrics"
        )
    else:
        req = ArchiveWalkthroughRequest("msft", _MSFT, "data", "metrics")
    return (_manifest_with_msft_policy(req), _msft_target(strict))


def _manifest_with_msft_policy(
    req: ResearchRunRequest | ArchiveWalkthroughRequest,
) -> RunManifest:
    policy = RunPolicy(
        "policy",
        "v1",
        8,
        8,
        10,
        120000,
        60000,
        0,
        0,
        (Role.FUNDAMENTAL,),
        (ToolId.FINANCIAL_FACTS.value, ToolId.SEC_FILINGS.value),
    )
    return RunManifest(
        req, HASH, HASH, policy, "schema", "code", "calc", "none", "none"
    )


def _msft_target(strict: bool) -> TargetVerification:
    return TargetVerification(
        _MSFT_SECURITY if strict else None,
        _MSFT,
        IdentityStatus.VERIFIED,
        CUTOFF.date() if strict else None,
        HASH,
    )


def _msft_analysis(strict: bool) -> DerivedFinancialMetric:
    manifest, target = _msft_manifest(strict)
    current = ConceptSelection(Concept.DILUTED_EPS, revision_id=_MSFT_CURRENT)
    prior = ConceptSelection(Concept.DILUTED_EPS, revision_id=_MSFT_PRIOR)
    query = FundamentalQuery(
        (current, prior),
        filings=(FilingArgs(form="10-Q", accession="0001193125-26-436133"),),
    )
    retrieval = retrieve_fundamentals(manifest, target, query)
    first = FactSelector(
        Concept.DILUTED_EPS, end=date(2026, 9, 30), revision_id=_MSFT_CURRENT
    )
    second = FactSelector(
        Concept.DILUTED_EPS, end=date(2025, 9, 30), revision_id=_MSFT_PRIOR
    )
    return calculate_metric(
        retrieval.bundle,
        MetricRequest(MetricId.DILUTED_EPS_YOY, (first, second)),
    )


@pytest.mark.local_evidence
def test_real_msft_archive_and_strict_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = Path(__file__).resolve().parents[2] / "data/stock_radar.sqlite"
    before = sha256(database.read_bytes()).hexdigest()
    monkeypatch.setattr(socket.socket, "connect", _forbid_network)
    result = _msft_analysis(False)
    assert result.amount == Decimal("32.25806451612903225806451612903226")
    assert (
        result.pit_status is PitStatus.PIT_UNKNOWN and result.known_at is None
    )
    assert [item.value for item in result.inputs] == [
        Decimal("4.92"),
        Decimal("3.72"),
    ]
    assert [item.reference.revision_id for item in result.inputs] == [
        _MSFT_CURRENT,
        _MSFT_PRIOR,
    ]
    strict = _msft_analysis(True)
    assert strict.status is MetricStatus.IDENTITY_UNRESOLVED
    assert strict.amount is None
    assert sha256(database.read_bytes()).hexdigest() == before


@pytest.mark.parametrize(
    "key", ["revision_id", "raw_payload_id", "source_locator"]
)
def test_mismatched_source_provenance_cannot_be_calculated(key: str) -> None:
    row = fact("cash", Concept.OPERATING_CASH_FLOW, "25")
    lineage = _mismatched_provenance(row.provenance, key)
    tampered = replace(row, provenance=lineage)
    result = calculate_metric(
        bundle(tampered), request(MetricId.OPERATING_CASH_FLOW, tampered)
    )
    assert result.status is MetricStatus.INVALID_SOURCE_VALUE
    assert not result.inputs and result.amount is None


def _mismatched_provenance(source: Provenance, key: str) -> Provenance:
    if key == "revision_id":
        return replace(source, revision_id="wrong")
    if key == "raw_payload_id":
        return replace(source, raw_payload_id="wrong")
    return replace(source, source_locator="wrong")


def test_unadmitted_fact_cannot_be_used() -> None:
    row = fact("cash", Concept.OPERATING_CASH_FLOW, "25")
    collection = replace(bundle(row), source_bundles=())
    result = calculate_metric(
        collection, request(MetricId.OPERATING_CASH_FLOW, row)
    )
    assert result.status is MetricStatus.INVALID_SOURCE_VALUE
    assert result.amount is None


def test_missing_exact_revision_does_not_select_alternative() -> None:
    row = fact("cash", Concept.OPERATING_CASH_FLOW, "25")
    exact = FactSelector(
        Concept.OPERATING_CASH_FLOW, end=Q2.end, revision_id="missing"
    )
    result = calculate_metric(
        bundle(row), MetricRequest(MetricId.OPERATING_CASH_FLOW, (exact,))
    )
    assert result.status is MetricStatus.INSUFFICIENT_EVIDENCE
    assert MetricLimitation.REVISION_NOT_FOUND in result.limitations


def test_invalid_batch_does_not_change_admitted_evidence() -> None:
    row = fact("cash", Concept.OPERATING_CASH_FLOW, "25")
    collection = bundle(row)
    snapshot = collection.to_json()
    with pytest.raises(ContractError):
        calculate_metrics(
            collection, (request(MetricId.OPERATING_CASH_FLOW, row),) * 65
        )
    assert collection.to_json() == snapshot
