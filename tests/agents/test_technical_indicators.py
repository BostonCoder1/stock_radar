"""Golden indicators and safety checks for certified 3A evidence."""

from dataclasses import asdict, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, localcontext

import pytest

from stock_radar.agents.harness.bundles import (
    BundleScope,
    Coverage,
    EvidenceBundle,
    MemoryEntry,
    Observation,
)
from stock_radar.agents.harness.contracts import Role
from stock_radar.agents.harness.evidence import (
    EvidenceRef,
    IdentityStatus,
    PitStatus,
)
from stock_radar.agents.technical.indicators import (
    IndicatorId,
    calculate_features,
)
from stock_radar.agents.technical.feature_inputs import IndicatorStatus
from stock_radar.agents.technical.retrieval import (
    CoverageStatus,
    PriceEvidenceBundle,
    TechnicalPriceRequest,
)
from stock_radar.agents.tools.contracts import (
    ErrorCode,
    PriceArgs,
    Provenance,
    ReadTarget,
    ToolId,
    fingerprint,
)
from test_technical_retrieval import _run
from test_tool_gateway import DAY

UTC_CUTOFF = datetime(2026, 12, 9, 23, tzinfo=timezone.utc)
DATASET = "a" * 64
SECURITY = "synthetic-equity"
CIK = "0000000042"
RID = "fixture-revision"


def _days(count: int) -> tuple[date, ...]:
    start = date(2026, 1, 5)
    return tuple(
        start + timedelta(days=index + 2 * (index // 5))
        for index in range(count)
    )


def _reference(day: date, known: datetime | None) -> EvidenceRef:
    return EvidenceRef(
        day.isoformat(),
        "massive",
        RID,
        "0",
        "dataset",
        DATASET,
        "policy",
        "v1",
        SECURITY,
        CIK,
        True,
        IdentityStatus.VERIFIED,
        PitStatus.PIT_ELIGIBLE if known else PitStatus.PIT_UNKNOWN,
        known,
        f"raw-{day}",
    )


def _provenance(day: date, ref: EvidenceRef) -> Provenance:
    assert ref.raw_payload_id is not None
    return Provenance(
        "massive",
        f"obs-{day}",
        ref.revision_id,
        ref.raw_payload_id,
        DATASET,
        "raw-run",
        "request",
        1,
        "0",
        f"record-{day}",
        f"fingerprint-{day}",
        ref.pit_status.value,
        ref.known_at,
        binding_id=f"binding-{day}",
    )


def _entry(day: date, close: Decimal, cutoff: datetime | None) -> MemoryEntry:
    known = cutoff - timedelta(minutes=(day.day % 10)) if cutoff else None
    ref = _reference(day, known)
    fields = (
        ("session", day),
        ("open", close),
        ("high", close),
        ("low", close),
        ("close", close),
        ("volume", Decimal("172.125")),
        ("timestamp_ms", 1760000000000),
        ("adjustment", "unadjusted"),
    )
    return MemoryEntry(
        ref,
        _provenance(day, ref),
        Observation(ToolId.CANONICAL_PRICES, fields),
    )


def _seal(bundle: PriceEvidenceBundle) -> PriceEvidenceBundle:
    return replace(
        bundle, digest=fingerprint(asdict(replace(bundle, digest="")))
    )


def _bundle(
    start: date,
    days: tuple[date, ...],
    entries: tuple[MemoryEntry, ...],
    cutoff: datetime | None,
) -> PriceEvidenceBundle:
    scope = BundleScope("run", "dataset", DATASET, cutoff is None, cutoff)
    request = TechnicalPriceRequest(
        PriceArgs(start, days[-1], revision_id=RID, limit=100)
    )
    evidence = _evidence(scope, days, entries)
    status = (
        CoverageStatus.PARTIAL
        if evidence.coverage.missing_sessions
        else CoverageStatus.COMPLETE
    )
    return _seal(
        PriceEvidenceBundle(
            scope, request, evidence, entries, status, None, ""
        )
    )


def _evidence(
    scope: BundleScope,
    days: tuple[date, ...],
    entries: tuple[MemoryEntry, ...],
) -> EvidenceBundle:
    binding_date = scope.cutoff.date() if scope.cutoff else UTC_CUTOFF.date()
    target = ReadTarget(CIK, SECURITY, "SYN", "XNAS", binding_date, "binding")
    seen = {dict(row.observation.fields)["session"] for row in entries}
    coverage = Coverage(
        days, tuple(day for day in days if day not in seen), ()
    )
    return EvidenceBundle(
        scope,
        target,
        ToolId.CANONICAL_PRICES,
        "v1",
        Role.TECHNICAL,
        DATASET,
        RID,
        tuple(row.reference.evidence_id for row in entries),
        coverage,
        f"bundle-{days[0]}",
    )


def fixture(
    closes: tuple[Decimal, ...],
    cutoff: datetime | None = None,
    missing: frozenset[int] = frozenset(),
) -> tuple[PriceEvidenceBundle, ...]:
    days = _days(len(closes))
    windows = []
    for index in range(0, len(days), 100):
        block = days[index : index + 100]
        entries = tuple(
            _entry(day, closes[offset], cutoff)
            for offset, day in enumerate(block, start=index)
            if offset not in missing
        )
        start = days[index - 1] + timedelta(days=1) if index else block[0]
        windows.append(_bundle(start, block, entries, cutoff))
    return tuple(windows)


def _linear(count: int) -> tuple[Decimal, ...]:
    return tuple(Decimal(index) for index in range(1, count + 1))


def _values(
    bundles: tuple[PriceEvidenceBundle, ...]
) -> dict[IndicatorId, Decimal | None]:
    return {
        row.indicator: row.value
        for row in calculate_features(bundles).indicators
    }


def test_moving_averages_macd_and_momentum_on_certified_long_window() -> None:
    values = _values(fixture(_linear(200)))
    assert values[IndicatorId.SMA20] == Decimal("190.5")
    assert values[IndicatorId.SMA50] == Decimal("175.5")
    assert values[IndicatorId.SMA200] == Decimal("100.5")
    assert values[IndicatorId.EMA12] == Decimal("194.5")
    assert values[IndicatorId.EMA26] == Decimal("187.5")
    assert values[IndicatorId.MACD] == Decimal(7)
    assert values[IndicatorId.MACD_SIGNAL] == Decimal(7)
    assert values[IndicatorId.MACD_HISTOGRAM] == Decimal(0)
    assert values[IndicatorId.RSI14] == Decimal(100)
    assert values[IndicatorId.MOMENTUM20] == Decimal(20)
    assert values[IndicatorId.VOLUME_SMA20] == Decimal("172.125")


@pytest.mark.parametrize(
    "key,size",
    [
        (IndicatorId.EMA12, 12),
        (IndicatorId.EMA26, 26),
        (IndicatorId.SMA200, 200),
        (IndicatorId.SMA20, 20),
        (IndicatorId.SMA50, 50),
        (IndicatorId.MACD_SIGNAL, 34),
    ],
)
def test_warmup_boundary(key: IndicatorId, size: int) -> None:
    early = calculate_features(fixture(_linear(size - 1)), (key,)).indicators[
        0
    ]
    assert (
        early.status is IndicatorStatus.INSUFFICIENT_HISTORY
        and early.value is None
    )
    ready = calculate_features(fixture(_linear(size)), (key,)).indicators[0]
    assert ready.status is IndicatorStatus.AVAILABLE


def test_macd_signal_tracks_price_shock() -> None:
    values = _values(fixture((*_linear(34), Decimal(40))))
    with localcontext() as ctx:
        ctx.prec = 30
        diff = 5 * (Decimal(2) / 13 - Decimal(2) / 27)
        for key, expected in (
            (IndicatorId.MACD, 7 + diff),
            (IndicatorId.MACD_SIGNAL, 7 + diff / 5),
            (IndicatorId.MACD_HISTOGRAM, 4 * diff / 5),
        ):
            actual = values[key]
            assert actual is not None and abs(actual - expected) < Decimal(
                "1e-27"
            )


@pytest.mark.parametrize("slope,expected", [(0, 50), (-1, 0), (1, 100)])
def test_rsi_no_gain_no_loss_cases(slope: int, expected: int) -> None:
    series = tuple(Decimal(100 + slope * index) for index in range(15))
    assert _values(fixture(series))[IndicatorId.RSI14] == Decimal(expected)


def test_wilder_smooths_after_seed() -> None:
    series = tuple(Decimal(100 + index % 2) for index in range(15))
    value = _values(fixture((*series, Decimal(102))))[IndicatorId.RSI14]
    with localcontext() as ctx:
        ctx.prec = 30
        assert value is not None and abs(value - Decimal(850) / 15) < Decimal(
            "1e-27"
        )


def test_returns_and_sample_volatility() -> None:
    series = tuple(Decimal("1.1") ** (index // 2) for index in range(21))
    values = _values(fixture(series))
    assert values[IndicatorId.RETURN1] == Decimal(".1")
    assert values[IndicatorId.RETURN5] == Decimal(".331")
    assert values[IndicatorId.RETURN20] == Decimal("1.5937424601")
    with localcontext() as ctx:
        ctx.prec = 30
        expected = (Decimal("12.6") / 19).sqrt()
        value = values[IndicatorId.VOLATILITY20]
        assert value is not None and abs(value - expected) < Decimal("1e-27")
    assert _values(fixture((Decimal(14),) * 21))[IndicatorId.VOLATILITY20] == 0


def test_gap_blocks_recursive_history_and_preserves_clear_trailing_window() -> (
    None
):
    data = fixture(_linear(30), missing=frozenset({3}))
    result = calculate_features(data, (IndicatorId.SMA20, IndicatorId.EMA12))
    rows = {row.indicator: row for row in result.indicators}
    assert rows[IndicatorId.SMA20].value == Decimal("20.5")
    assert rows[IndicatorId.EMA12].status is IndicatorStatus.MISSING_SESSIONS


def _mutate_row(
    row: MemoryEntry, field_name: str, value: Decimal | str
) -> MemoryEntry:
    fields = tuple(
        (key, value if key == field_name else old)
        for key, old in row.observation.fields
    )
    return replace(row, observation=replace(row.observation, fields=fields))


@pytest.mark.parametrize(
    "key,item,status",
    [
        ("low", Decimal(0), IndicatorStatus.INVALID_PRICE),
        ("volume", Decimal(-1), IndicatorStatus.INVALID_PRICE),
        ("close", Decimal("NaN"), IndicatorStatus.INVALID_PRICE),
        ("adjustment", "adjusted", IndicatorStatus.UNSUPPORTED_ADJUSTMENT),
    ],
)
def test_invalid_market_values_fail_closed(
    key: str,
    item: Decimal | str,
    status: IndicatorStatus,
) -> None:
    (bundle,) = fixture(_linear(21))
    row = _mutate_row(bundle.observations[0], key, item)
    altered = replace(bundle, observations=(row, *bundle.observations[1:]))
    result = calculate_features((altered,), (IndicatorId.RETURN1,))
    assert result.indicators[0].status is status and not result.sources


@pytest.mark.parametrize("defect", ["duplicate", "revision"])
def test_duplicate_or_competing_revisions_fail_closed(defect: str) -> None:
    (bundle,) = fixture(_linear(21))
    first = bundle.observations[0]
    if defect == "revision":
        first = replace(
            first, provenance=replace(first.provenance, revision_id="other")
        )
    items = (
        (*bundle.observations, first)
        if defect == "duplicate"
        else (first, *bundle.observations[1:])
    )
    result = calculate_features((replace(bundle, observations=items),))
    assert all(
        row.status is IndicatorStatus.REVISION_CONFLICT
        for row in result.indicators
    )


@pytest.mark.parametrize("known", [None, UTC_CUTOFF + timedelta(seconds=1)])
def test_unknown_or_future_historical_input_fails_closed(
    known: datetime | None,
) -> None:
    (bundle,) = fixture(_linear(20), UTC_CUTOFF)
    day = _days(20)[0]
    ref = _reference(day, known)
    row = replace(
        bundle.observations[0], reference=ref, provenance=_provenance(day, ref)
    )
    altered = replace(bundle, observations=(row, *bundle.observations[1:]))
    assert (
        calculate_features((altered,)).indicators[0].status
        is IndicatorStatus.PIT_INELIGIBLE
    )


def test_historical_feature_tracks_only_its_sources() -> None:
    data = fixture(_linear(20), UTC_CUTOFF)
    result = calculate_features(data, (IndicatorId.RETURN1,))
    (indicator,) = result.indicators
    inputs = result.sources[-2:]
    assert indicator.pit_status is PitStatus.PIT_ELIGIBLE
    assert indicator.evidence_ids == tuple(
        item.reference.evidence_id for item in inputs
    )
    assert indicator.known_at == max(
        item.reference.known_at
        for item in inputs
        if item.reference.known_at is not None
    )
    assert all(
        item.provenance.binding_id and item.reference.raw_payload_id
        for item in inputs
    )


def test_precision_and_replay_are_independent_of_ambient_context() -> None:
    series = (
        Decimal("1.000000000000000000000000000001"),
        Decimal("1.000000000000000000000000000002"),
    )
    data = fixture(series)
    with localcontext() as ctx:
        ctx.prec = 4
        first = calculate_features(
            data, (IndicatorId.RETURN1, IndicatorId.EMA12)
        )
    replay = calculate_features(data, (IndicatorId.EMA12, IndicatorId.RETURN1))
    assert first.to_json() == replay.to_json()
    actual = first.indicators[-1].value
    assert actual is not None and Decimal(
        "9.99999999999e-31"
    ) < actual < Decimal("1e-30")
    assert first.indicators[-1].known_at is None
    assert first.indicators[-1].pit_status is PitStatus.PIT_UNKNOWN


@pytest.mark.local_evidence
def test_actual_archive_cannot_supply_long_feature_windows() -> None:
    bundle = _run(PriceArgs(DAY - timedelta(days=2), DAY)).bundle
    result = calculate_features(
        (bundle,), (IndicatorId.SMA20, IndicatorId.SMA50, IndicatorId.SMA200)
    )
    assert bundle.status is CoverageStatus.BLOCKED
    assert bundle.error is ErrorCode.IDENTITY_UNRESOLVED
    assert result.sources == ()
    assert all(
        row.status is IndicatorStatus.IDENTITY_UNRESOLVED
        for row in result.indicators
    )


def test_missing_endpoint_never_uses_an_older_close() -> None:
    data = fixture(_linear(24), missing=frozenset({23}))
    result = calculate_features(data, (IndicatorId.RETURN1, IndicatorId.SMA20))
    assert all(
        row.status is IndicatorStatus.MISSING_SESSIONS
        for row in result.indicators
    )
    assert all(
        row.last_session is None and row.value is None
        for row in result.indicators
    )


def test_windows_cannot_bridge_an_uncertified_calendar_day() -> None:
    first, second = fixture(_linear(200))
    start = second.request.window.start + timedelta(days=1)
    window = replace(second.request.window, start=start)
    shifted = _seal(
        replace(second, request=replace(second.request, window=window))
    )
    result = calculate_features((first, shifted), (IndicatorId.SMA200,))
    assert result.indicators[0].status is IndicatorStatus.INVALID_EVIDENCE
    assert not result.sources


def test_changed_source_identity_is_rejected() -> None:
    (bundle,) = fixture(_linear(20))
    row = bundle.observations[-1]
    moved = replace(
        row, reference=replace(row.reference, security_id="different-security")
    )
    altered = _seal(
        replace(bundle, observations=(*bundle.observations[:-1], moved))
    )
    result = calculate_features((altered,), (IndicatorId.SMA20,))
    assert result.indicators[0].status is IndicatorStatus.INVALID_EVIDENCE
    assert not result.sources
