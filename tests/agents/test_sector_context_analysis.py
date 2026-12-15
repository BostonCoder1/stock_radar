"""Authorized context joins with graph-issued offline price evidence."""

from dataclasses import asdict, replace
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from hashlib import sha256
from collections.abc import Callable

import pytest

from stock_radar.agents.harness.evidence import PitStatus
from stock_radar.agents.sector_macro.alignment import (
    ComparisonApproval,
    ContextReason,
)
from stock_radar.agents.sector_macro.analysis import (
    ContextFeatureId,
    SectorContextResult,
    analyze_sector_context,
)
from stock_radar.agents.sector_macro.retrieval import (
    AvailabilityStatus,
    BroadMarketApproval,
    EvidenceCategory,
    SectorMacroRequest,
    SectorMacroRetrieval,
    retrieve_sector_macro,
)
from stock_radar.agents.technical.retrieval import (
    PriceRetrieval,
    TechnicalPriceRequest,
    retrieve_prices,
)
from stock_radar.agents.tools import gateway
from stock_radar.agents.tools.contracts import (
    PriceArgs,
    PriceRow,
    ReadRows,
    ReadTarget,
    fingerprint,
)
from stock_radar.ingestion.contracts.price_bar import SecurityBinding
from test_sector_macro_retrieval import CIK as SPY_CIK, SPY, _scope
from test_technical_retrieval import CIK as EQUITY_CIK, _price, _source
from test_tool_gateway import AAPL, CUTOFF, DAY, clock, running

PROXY = EvidenceCategory.BROAD_MARKET_PROXY


def _days(count: int) -> tuple[date, ...]:
    horizon = tuple(DAY - timedelta(days=index) for index in range(count * 2))
    return tuple(
        reversed(tuple(day for day in horizon if day.weekday() < 5)[:count])
    )


def _binding(ticker: str) -> str:
    return "evidence-v2." + sha256(ticker.encode("ascii")).hexdigest()


def _price_row(target: ReadTarget, day: date, amount: Decimal) -> PriceRow:
    assert target.security_id and target.exchange and target.ticker
    return replace(
        _price(day),
        ticker=target.ticker,
        security_id=target.security_id,
        exchange=target.exchange,
        open=amount,
        high=amount,
        low=amount,
        close=amount,
    )


def _quote(index: int, ticker: str) -> Decimal:
    return Decimal("1.1") ** (index // 2) if ticker == "AAPL" else Decimal(1)


def _reader(
    sessions: tuple[date, ...],
    historical: bool,
    defect: str,
) -> Callable[..., ReadRows]:
    def read(
        _: object, target: ReadTarget, args: object, cutoff: object
    ) -> ReadRows:
        assert target.ticker is not None
        days = (
            sessions[1:]
            if defect == "sessions" and target.ticker == "SPY"
            else sessions
        )
        return _rows(target, days, historical, defect)

    return read


def _rows(
    target: ReadTarget, days: tuple[date, ...], historical: bool, defect: str
) -> ReadRows:
    ticker = target.ticker
    assert ticker is not None
    prices = tuple(
        _price_row(target, day, _quote(index, ticker))
        for index, day in enumerate(days)
    )
    known = _availability(ticker, historical, defect)
    revision = (
        "other" if defect == "revision" and ticker == "AAPL" else "revision"
    )
    sources = tuple(
        replace(
            _source(ticker + str(day), known, revision),
            binding_id=_binding(ticker),
        )
        for day in days
    )
    return ReadRows(prices, sources, days)


def _availability(
    ticker: str, historical: bool, defect: str
) -> datetime | None:
    known = CUTOFF if historical and defect != "unknown" else None
    if known is not None and ticker == "SPY":
        known = (
            known - timedelta(seconds=1)
            if defect != "future"
            else known + timedelta(seconds=1)
        )
    return known


def _retrieve_target(window: PriceArgs, hist: bool) -> PriceRetrieval:
    state = running(historical=hist, cik=EQUITY_CIK, security=AAPL)
    assert state.target is not None
    return retrieve_prices(
        state.manifest,
        state.target,
        TechnicalPriceRequest(window),
        clock=clock,
    )


def _retrieve_proxy(
    window: PriceArgs, hist: bool, *, category: EvidenceCategory = PROXY
) -> SectorMacroRetrieval:
    manifest, target = _scope(hist)
    manifest = replace(
        manifest, request=replace(manifest.request, run_id="proxy")
    )
    request = (
        SectorMacroRequest((category,), "SPY", window)
        if category is PROXY
        else SectorMacroRequest((category,))
    )
    approval = BroadMarketApproval(manifest, target, request)
    return retrieve_sector_macro(
        manifest, target, request, approval=approval, clock=clock
    )


def _approval(
    target: PriceRetrieval,
    proxy: SectorMacroRetrieval,
    *,
    currency: str = "USD",
) -> ComparisonApproval:
    begin = target.bundle.request.window.start
    proofs = (
        SecurityBinding(
            "AAPL", AAPL, "XNAS", "USD", begin, DAY, _binding("AAPL")
        ),
        SecurityBinding(
            "SPY", SPY, "ARCX", currency, begin, DAY, _binding("SPY")
        ),
    )
    return ComparisonApproval(
        target.execution.result.manifest,
        proxy.execution.result.manifest,
        target.bundle.digest,
        proxy.evidence.digest,
        proofs,
    )


def _pair(
    monkeypatch: pytest.MonkeyPatch,
    *,
    count: int = 21,
    historical: bool = False,
    defect: str = "",
) -> tuple[PriceRetrieval, SectorMacroRetrieval]:
    monkeypatch.setattr(gateway, "verified_target", _fixture_identity)
    days = _days(count)
    monkeypatch.setattr(
        gateway, "_read_tool", _reader(days, historical, defect)
    )
    window = PriceArgs(days[0], DAY, revision_id="revision")
    return _retrieve_target(window, historical), _retrieve_proxy(
        window, historical
    )


def _fixture_identity(database: object, target: object) -> ReadTarget:
    security_id = getattr(target, "security_id", None)
    if security_id == AAPL:
        return ReadTarget(
            EQUITY_CIK, AAPL, "AAPL", "XNAS", DAY, _binding("AAPL")
        )
    if security_id == SPY:
        return ReadTarget(SPY_CIK, SPY, "SPY", "ARCX", DAY, _binding("SPY"))
    raise AssertionError("unexpected synthetic security")


def _reason(result: SectorContextResult) -> ContextReason | None:
    reasons = {feature.reason for feature in result.features}
    assert len(reasons) == 1 and not result.sources
    return next(iter(reasons))


def test_numeric_comparisons_preserve_sources_and_archive_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, proxy = _pair(monkeypatch)
    approval = _approval(target, proxy)
    result = analyze_sector_context(target, proxy, approval=approval)
    _assert_archive_values(result)
    assert (
        result.to_json()
        == analyze_sector_context(target, proxy, approval=approval).to_json()
    )


def _assert_archive_values(result: SectorContextResult) -> None:
    rows = {row.feature: row for row in result.features}
    assert result.status is AvailabilityStatus.AVAILABLE
    assert rows[ContextFeatureId.RELATIVE_RETURN20].value == Decimal(
        "1.5937424601"
    )
    assert rows[ContextFeatureId.RELATIVE_MOMENTUM5].value == Decimal(".331")
    spread = rows[ContextFeatureId.VOLATILITY_SPREAD20].value
    with localcontext() as ctx:
        ctx.prec = 30
        assert spread is not None and abs(
            spread - (Decimal("12.6") / 19).sqrt()
        ) < Decimal("1e-27")
    _assert_archive_lineage(result)


def _assert_archive_lineage(result: SectorContextResult) -> None:
    assert all(
        row.pit_status is PitStatus.PIT_UNKNOWN and row.known_at is None
        for row in result.features
    )
    assert len(result.sources) == 42 and result.currency == "USD"
    assert {row.reference.revision_id for row in result.sources} == {
        "revision"
    }


def test_historical_derived_availability_and_input_lineage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, proxy = _pair(monkeypatch, historical=True)
    result = analyze_sector_context(
        target, proxy, approval=_approval(target, proxy)
    )
    assert all(
        row.known_at == CUTOFF and row.pit_status is PitStatus.PIT_ELIGIBLE
        for row in result.features
    )
    row = result.features[-1]
    assert row.target is not None and row.proxy is not None
    assert len(row.target.evidence_ids) == len(row.proxy.evidence_ids) == 21
    assert set(row.target.evidence_ids).isdisjoint(row.proxy.evidence_ids)


@pytest.mark.parametrize(
    "defect,reason",
    [
        ("unknown", ContextReason.PIT_INELIGIBLE),
        ("future", ContextReason.PIT_INELIGIBLE),
        ("sessions", ContextReason.MISALIGNED_SESSIONS),
        ("revision", ContextReason.REVISION_CONFLICT),
    ],
)
def test_incompatible_or_pit_unavailable_receipts_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    defect: str,
    reason: ContextReason,
) -> None:
    target, proxy = _pair(
        monkeypatch, historical=defect in ("unknown", "future"), defect=defect
    )
    assert (
        _reason(
            analyze_sector_context(
                target, proxy, approval=_approval(target, proxy)
            )
        )
        is reason
    )


def test_short_history_does_not_fabricate_longer_comparisons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, proxy = _pair(monkeypatch, count=6)
    result = analyze_sector_context(
        target, proxy, approval=_approval(target, proxy)
    )
    rows = {item.feature: item for item in result.features}
    assert result.status is AvailabilityStatus.PARTIAL
    assert (
        rows[ContextFeatureId.RELATIVE_MOMENTUM5].status
        is AvailabilityStatus.AVAILABLE
    )
    assert (
        rows[ContextFeatureId.RELATIVE_RETURN20].reason
        is ContextReason.INSUFFICIENT_HISTORY
    )
    assert (
        rows[ContextFeatureId.VOLATILITY_SPREAD20].reason
        is ContextReason.INSUFFICIENT_HISTORY
    )


def test_missing_categories_remain_unavailable() -> None:
    window = PriceArgs(DAY, DAY)
    target = _retrieve_target(window, False)
    sector = _retrieve_proxy(
        window, False, category=EvidenceCategory.SECTOR_BENCHMARK
    )
    result = analyze_sector_context(target, sector)
    assert _reason(result) is ContextReason.PROXY_UNAVAILABLE
    assert sector.execution.tool_calls == 0
    assert result.categories[0].category is EvidenceCategory.SECTOR_BENCHMARK
    assert result.categories[0].status is AvailabilityStatus.UNAVAILABLE


def test_required_currency_and_exact_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, proxy = _pair(monkeypatch)
    approval = _approval(target, proxy, currency="CAD")
    assert (
        _reason(analyze_sector_context(target, proxy, approval=approval))
        is ContextReason.CURRENCY_MISMATCH
    )
    assert (
        _reason(analyze_sector_context(target, proxy))
        is ContextReason.APPROVAL_REQUIRED
    )
    empty = replace(approval, bindings=())
    assert (
        _reason(analyze_sector_context(target, proxy, approval=empty))
        is ContextReason.CURRENCY_UNVERIFIED
    )


def test_digest_bound_to_the_approved_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, proxy = _pair(monkeypatch)
    approval = _approval(target, proxy)
    changed = replace(target, bundle=replace(target.bundle, observations=()))
    assert (
        _reason(analyze_sector_context(changed, proxy, approval=approval))
        is ContextReason.INVALID_EVIDENCE
    )


def test_non_spy_identity_cannot_be_analysis_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, market = _pair(monkeypatch)
    receipt = market.evidence.proxy
    assert receipt is not None
    bad = replace(receipt, target=replace(receipt.target, ticker="QQQ"))
    evidence = replace(market.evidence, proxy=bad, digest="")
    changed = replace(
        market,
        evidence=replace(evidence, digest=fingerprint(asdict(evidence))),
    )
    assert (
        _reason(
            analyze_sector_context(
                target, changed, approval=_approval(target, changed)
            )
        )
        is ContextReason.INVALID_EVIDENCE
    )


def test_incompatible_adjustment_evidence_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, proxy = _pair(monkeypatch)
    window = replace(target.bundle.request.window)
    object.__setattr__(window, "adjustment", "adjusted")
    data = replace(
        target.bundle,
        request=replace(target.bundle.request, window=window),
        digest="",
    )
    changed = replace(
        target, bundle=replace(data, digest=fingerprint(asdict(data)))
    )
    approval = _approval(changed, proxy)
    assert (
        _reason(analyze_sector_context(changed, proxy, approval=approval))
        is ContextReason.INCOMPATIBLE_ADJUSTMENT
    )


def test_wrong_security_receipt_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, proxy = _pair(monkeypatch)
    receipt = proxy.evidence.proxy
    assert receipt is not None
    wrong = replace(receipt, target=replace(receipt.target, security_id=AAPL))
    evidence = replace(proxy.evidence, proxy=wrong, digest="")
    changed = replace(
        proxy, evidence=replace(evidence, digest=fingerprint(asdict(evidence)))
    )
    approval = _approval(target, changed)
    assert (
        _reason(analyze_sector_context(target, changed, approval=approval))
        is ContextReason.INVALID_EVIDENCE
    )


@pytest.mark.local_evidence
def test_production_sparse_coverage_does_not_create_features() -> None:
    window = PriceArgs(DAY - timedelta(days=2), DAY)
    target = _retrieve_target(window, False)
    proxy = _retrieve_proxy(window, False)
    result = analyze_sector_context(
        target, proxy, approval=_approval(target, proxy)
    )
    assert _reason(result) is ContextReason.PROXY_UNAVAILABLE
    assert result.status is AvailabilityStatus.UNAVAILABLE
