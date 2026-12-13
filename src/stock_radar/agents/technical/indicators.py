"""Deterministic indicators for certified canonical price windows."""

from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext
from enum import StrEnum

from stock_radar.agents.harness.bundles import BundleScope, MemoryEntry
from stock_radar.agents.harness.contracts import ContractError
from stock_radar.agents.harness.evidence import PitStatus
from stock_radar.agents.tools.contracts import canonical_json, fingerprint

from .feature_inputs import (
    CertifiedPrices,
    FeatureError,
    IndicatorStatus,
    PriceSample,
    certify,
)
from .retrieval import PriceEvidenceBundle

VERSION = "3b-v1"
_PRECISION = Context(prec=50, rounding=ROUND_HALF_EVEN)


class IndicatorId(StrEnum):
    SMA20 = "sma20"
    SMA50 = "sma50"
    SMA200 = "sma200"
    EMA12 = "ema12"
    EMA26 = "ema26"
    RSI14 = "rsi14"
    MACD = "macd"
    MACD_SIGNAL = "macd_signal"
    MACD_HISTOGRAM = "macd_histogram"
    RETURN1 = "return1"
    RETURN5 = "return5"
    RETURN20 = "return20"
    VOLATILITY20 = "volatility20"
    MOMENTUM20 = "momentum20"
    VOLUME_SMA20 = "volume_sma20"


class FeatureStatus(StrEnum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class _IndicatorSpec:
    minimum: int
    unit: str = "price"
    recursive: bool = False


_SPECS = {
    IndicatorId.SMA20: _IndicatorSpec(20),
    IndicatorId.SMA50: _IndicatorSpec(50),
    IndicatorId.SMA200: _IndicatorSpec(200),
    IndicatorId.EMA12: _IndicatorSpec(12, recursive=True),
    IndicatorId.EMA26: _IndicatorSpec(26, recursive=True),
    IndicatorId.RSI14: _IndicatorSpec(15, "index_points", True),
    IndicatorId.MACD: _IndicatorSpec(26, recursive=True),
    IndicatorId.MACD_SIGNAL: _IndicatorSpec(34, recursive=True),
    IndicatorId.MACD_HISTOGRAM: _IndicatorSpec(34, recursive=True),
    IndicatorId.RETURN1: _IndicatorSpec(2, "fraction"),
    IndicatorId.RETURN5: _IndicatorSpec(6, "fraction"),
    IndicatorId.RETURN20: _IndicatorSpec(21, "fraction"),
    IndicatorId.VOLATILITY20: _IndicatorSpec(21, "annualized_fraction"),
    IndicatorId.MOMENTUM20: _IndicatorSpec(21),
    IndicatorId.VOLUME_SMA20: _IndicatorSpec(20, "shares_per_session"),
}
_DEFAULT = tuple(_SPECS)


@dataclass(frozen=True, slots=True)
class TechnicalIndicator:
    indicator: IndicatorId
    version: str
    status: IndicatorStatus
    value: Decimal | None
    unit: str
    first_session: date | None
    last_session: date | None
    evidence_ids: tuple[str, ...]
    pit_status: PitStatus
    known_at: datetime | None
    limitations: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TechnicalFeatureSet:
    scope: BundleScope
    security_id: str | None
    adjustment: str
    version: str
    status: FeatureStatus
    limitations: tuple[str, ...]
    indicators: tuple[TechnicalIndicator, ...]
    sources: tuple[MemoryEntry, ...]
    bundle_digests: tuple[str, ...]
    digest: str

    def to_json(self) -> str:
        return canonical_json(asdict(self))


def calculate_features(
    bundles: tuple[PriceEvidenceBundle, ...],
    indicators: tuple[IndicatorId, ...] = _DEFAULT,
) -> TechnicalFeatureSet:
    """Calculate endpoint features from a bounded series of 3A windows."""
    _validate_input(bundles, indicators)
    first = bundles[0]
    limits = _limitations(bundles)
    sources: tuple[MemoryEntry, ...] = ()
    try:
        prices = certify(bundles)
        sources = tuple(bar.entry for bar in prices.bars)
        rows = tuple(
            _indicator(key, prices, first.scope, limits)
            for key in sorted(indicators)
        )
    except FeatureError as error:
        rows = tuple(
            _unavailable(key, error.status, limits)
            for key in sorted(indicators)
        )
    result = _feature_set(bundles, rows, sources, limits)
    return replace(result, digest=fingerprint(asdict(result)))


def _validate_input(
    bundles: tuple[PriceEvidenceBundle, ...],
    indicators: tuple[IndicatorId, ...],
) -> None:
    if (
        type(bundles) is not tuple
        or not 1 <= len(bundles) <= 4
        or any(type(bundle) is not PriceEvidenceBundle for bundle in bundles)
    ):
        raise ContractError("one to four certified 3A windows required")
    if (
        type(indicators) is not tuple
        or not 1 <= len(indicators) <= len(_SPECS)
        or any(type(key) is not IndicatorId for key in indicators)
        or len(set(indicators)) != len(indicators)
    ):
        raise ContractError("unique supported technical indicators required")


def _feature_set(
    bundles: tuple[PriceEvidenceBundle, ...],
    rows: tuple[TechnicalIndicator, ...],
    sources: tuple[MemoryEntry, ...],
    limits: tuple[str, ...],
) -> TechnicalFeatureSet:
    first = bundles[0]
    security = (
        first.evidence.target.security_id
        if first.evidence is not None
        else None
    )
    return TechnicalFeatureSet(
        first.scope,
        security,
        first.request.window.adjustment,
        VERSION,
        _feature_status(rows),
        limits,
        rows,
        sources,
        tuple(bundle.digest for bundle in bundles),
        "",
    )


def _feature_status(rows: tuple[TechnicalIndicator, ...]) -> FeatureStatus:
    count = sum(row.status is IndicatorStatus.AVAILABLE for row in rows)
    if count == len(rows):
        return FeatureStatus.COMPLETE
    return FeatureStatus.PARTIAL if count else FeatureStatus.UNAVAILABLE


def _limitations(bundles: tuple[PriceEvidenceBundle, ...]) -> tuple[str, ...]:
    flags = {
        item.value
        for bundle in bundles
        if bundle.evidence is not None
        for item in bundle.evidence.coverage.limitations
    }
    flags.add("unadjusted_price_series")
    if bundles[0].scope.descriptive_only:
        flags.add("descriptive_only")
    return tuple(sorted(flags))


def _indicator(
    key: IndicatorId,
    prices: CertifiedPrices,
    scope: BundleScope,
    limits: tuple[str, ...],
) -> TechnicalIndicator:
    minimum = _SPECS[key].minimum
    if len(prices.bars) < minimum:
        return _unavailable(key, IndicatorStatus.INSUFFICIENT_HISTORY, limits)
    window = (
        prices.sessions
        if _SPECS[key].recursive
        else prices.sessions[-minimum:]
    )
    tail = tuple(row for row in prices.bars if row.session >= window[0])
    if tuple(row.session for row in tail) != window:
        return _unavailable(key, IndicatorStatus.MISSING_SESSIONS, limits)
    with localcontext(_PRECISION):
        value = _value(key, tail)
    return _available(key, value, tail, scope, limits)


def _available(
    key: IndicatorId,
    value: Decimal,
    tail: tuple[PriceSample, ...],
    scope: BundleScope,
    limits: tuple[str, ...],
) -> TechnicalIndicator:
    refs = tuple(row.entry.reference for row in tail)
    times = tuple(ref.known_at for ref in refs if ref.known_at is not None)
    historical = not scope.descriptive_only
    return TechnicalIndicator(
        key,
        VERSION,
        IndicatorStatus.AVAILABLE,
        value,
        _SPECS[key].unit,
        tail[0].session,
        tail[-1].session,
        tuple(ref.evidence_id for ref in refs),
        PitStatus.PIT_ELIGIBLE if historical else PitStatus.PIT_UNKNOWN,
        max(times) if historical else None,
        limits,
    )


def _unavailable(
    key: IndicatorId, status: IndicatorStatus, limits: tuple[str, ...]
) -> TechnicalIndicator:
    return TechnicalIndicator(
        key,
        VERSION,
        status,
        None,
        _SPECS[key].unit,
        None,
        None,
        (),
        PitStatus.PIT_UNKNOWN,
        None,
        limits,
    )


def _value(key: IndicatorId, rows: tuple[PriceSample, ...]) -> Decimal:
    closes = tuple(row.close for row in rows)
    if key in (IndicatorId.SMA20, IndicatorId.SMA50, IndicatorId.SMA200):
        return _mean(closes)
    if key in (IndicatorId.EMA12, IndicatorId.EMA26):
        return _ema(closes, _SPECS[key].minimum)[-1]
    if key is IndicatorId.RSI14:
        return _rsi(closes)
    if key in (
        IndicatorId.MACD,
        IndicatorId.MACD_SIGNAL,
        IndicatorId.MACD_HISTOGRAM,
    ):
        return _macd(closes, key)
    if key is IndicatorId.VOLATILITY20:
        return _volatility(closes)
    if key is IndicatorId.MOMENTUM20:
        return closes[-1] - closes[0]
    if key is IndicatorId.VOLUME_SMA20:
        return _mean(tuple(row.volume for row in rows))
    return fractional_return(closes[0], closes[-1])


def _mean(values: tuple[Decimal, ...]) -> Decimal:
    return sum(values, Decimal(0)) / len(values)


def _ema(values: tuple[Decimal, ...], period: int) -> tuple[Decimal, ...]:
    current = _mean(values[:period])
    weight = Decimal(2) / (period + 1)
    series = [current]
    for value in values[period:]:
        current += weight * (value - current)
        series.append(current)
    return tuple(series)


def _rsi(closes: tuple[Decimal, ...]) -> Decimal:
    deltas = tuple(right - left for left, right in zip(closes, closes[1:]))
    gains = tuple(max(Decimal(0), delta) for delta in deltas)
    losses = tuple(max(Decimal(0), -delta) for delta in deltas)
    gain, loss = _wilder(gains), _wilder(losses)
    return Decimal(50) if not gain and not loss else 100 * gain / (gain + loss)


def _wilder(values: tuple[Decimal, ...]) -> Decimal:
    average = _mean(values[:14])
    for value in values[14:]:
        average = (13 * average + value) / 14
    return average


def _macd(closes: tuple[Decimal, ...], key: IndicatorId) -> Decimal:
    slow = _ema(closes, 26)
    fast = _ema(closes, 12)[14:]
    line = tuple(left - right for left, right in zip(fast, slow, strict=True))
    if key is IndicatorId.MACD:
        return line[-1]
    signal = _ema(line, 9)[-1]
    return signal if key is IndicatorId.MACD_SIGNAL else line[-1] - signal


def fractional_return(first: Decimal, last: Decimal) -> Decimal:
    return (last - first) / first


def _volatility(closes: tuple[Decimal, ...]) -> Decimal:
    returns = tuple(
        fractional_return(left, right)
        for left, right in zip(closes, closes[1:])
    )
    mean = _mean(returns)
    squared_errors = sum(
        ((value - mean) ** 2 for value in returns), Decimal(0)
    )
    return (252 * squared_errors / (len(returns) - 1)).sqrt()
