"""Read canonical or explicitly research-only daily prices from settled SQLite."""

from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from decimal import Context, Decimal, localcontext
from enum import Enum
from pathlib import Path
import sqlite3

from stock_radar.ingestion.contracts.price_bar import PriceBar
from stock_radar.ingestion.contracts.provider_types import Scope
from stock_radar.ingestion.contracts.raw_capture import (
    CommittedRawBatch,
    CommittedRawPayload,
    RawPayloadRef,
)
from stock_radar.ingestion.daily_ingestion import (
    DATABASE,
    EVIDENCE,
    RAW,
    ROSTER,
    _assertions,
    _calendar,
    _historical_calendar,
)
from stock_radar.ingestion.normalization.massive_price_bars import (
    _number,
    _read_records,
    _timestamp,
)
from stock_radar.ingestion.normalization.security_master import (
    project_security_binding,
)
from stock_radar.ingestion.persistence.decoding import StoredAssessment
from stock_radar.ingestion.persistence.price_relational import price_values
from stock_radar.ingestion.persistence.readback import (
    assessment_row,
    decode_assessment_row,
    validate_audit,
)
from stock_radar.ingestion.price_session_coverage import (
    PriceScope,
    Session,
    _bar_day,
    load_sessions,
    reconcile_capture,
)
from stock_radar.ingestion.quality.price_bars import _verified_raw_issue
from stock_radar.ingestion.raw_capture.sqlite_store import (
    ArchivedRawRun,
    read_raw_archive,
)


class PriceAccessPolicy(str, Enum):
    CANONICAL_ONLY = "CANONICAL_ONLY"
    VERIFIED_RAW_RESEARCH = "VERIFIED_RAW_RESEARCH"


class PriceAccessError(ValueError):
    """The selected series or required evidence cannot be safely delivered."""


@dataclass(frozen=True)
class PriceObservation:
    session: date
    symbol: str
    exchange: str
    timestamp_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    source: RawPayloadRef
    record_index: int
    archive: Path
    canonical_admitted: bool
    identity_status: str
    security_id: str | None = None
    pit_status: str = "PIT_UNKNOWN"
    available_at: None = None
    verification_status: str = "VERIFIED"
    adjustment: str = "unadjusted"
    observation_id: str | None = None
    revision_id: str | None = None
    quality_provenance: str | None = None


@dataclass(frozen=True)
class PriceSeries:
    policy: PriceAccessPolicy
    symbol: str
    exchange: str
    observations: tuple[PriceObservation, ...]
    expected_sessions: tuple[date, ...]
    missing_sessions: tuple[date, ...]
    as_of: date | None
    limitations: tuple[str, ...]
    security_type: str | None
    identity_boundaries: tuple[date, ...]

    @property
    def session_count(self) -> int:
        return len(self.observations)

    def close_returns(
        self, *, split_identity_boundaries: bool = False
    ) -> tuple[tuple[date, Decimal], ...]:
        """Return consecutive-session fractional close changes, without filling gaps."""
        if self.missing_sessions:
            raise PriceAccessError("returns require complete session coverage")
        if self.identity_boundaries and not split_identity_boundaries:
            raise PriceAccessError("explicit XOM transition handling required")
        with localcontext(Context(prec=34)):
            return tuple(
                (right.session, right.close / left.close - 1)
                for left, right in zip(
                    self.observations, self.observations[1:]
                )
                if not _crosses_boundary(
                    left.session, right.session, self.identity_boundaries
                )
            )

    def trailing_sessions(self, count: int) -> "PriceSeries":
        """Select the last expected sessions, retaining any coverage gaps."""
        if type(count) is not int or count <= 0:
            raise PriceAccessError("positive session count required")
        expected = self.expected_sessions[-count:]
        selected = set(expected)
        rows = tuple(
            row for row in self.observations if row.session in selected
        )
        return _series(
            self.policy, self.symbol, self.exchange, expected, rows, self.as_of
        )


_FIRST = date(2025, 12, 1)
_LAST = date(2026, 12, 10)
_XOM_BOUNDARIES = (date(2026, 7, 1), date(2026, 7, 2))
_FIELDS = ("o", "h", "l", "c", "v")


def read_prices(
    symbol: str,
    start: date,
    end: date,
    policy: PriceAccessPolicy,
    *,
    as_of: date | None = None,
    require_pit: bool = False,
    security_id: str | None = None,
    revision_id: str | None = None,
    adjustment_status: str = "unadjusted",
) -> PriceSeries:
    """Read one approved symbol, using as_of only as an inclusive session bound."""
    mic = _validate_request(symbol, start, end, policy, as_of, require_pit)
    end = min(end, as_of) if as_of is not None else end
    sessions = _sessions(mic)
    expected = tuple(s.day for s in sessions if start <= s.day <= end)
    rows = _price_rows(
        policy,
        PriceScope(symbol, mic, start, max(start, end)),
        sessions,
        expected,
        security_id,
        revision_id,
        adjustment_status,
    )
    return _series(policy, symbol, mic, expected, rows, as_of)


def read_price_batch(
    symbols: tuple[str, ...],
    start: date,
    end: date,
    policy: PriceAccessPolicy,
    *,
    as_of: date | None = None,
    require_pit: bool = False,
) -> tuple[PriceSeries, ...]:
    """Read several independent ticker series, retaining each session grid."""
    return tuple(
        read_prices(
            symbol, start, end, policy, as_of=as_of, require_pit=require_pit
        )
        for symbol in dict.fromkeys(symbols)
    )


def _price_rows(
    policy: PriceAccessPolicy,
    scope: PriceScope,
    sessions: tuple[Session, ...],
    expected: tuple[date, ...],
    security_id: str | None,
    revision_id: str | None,
    adjustment_status: str,
) -> tuple[PriceObservation, ...]:
    if adjustment_status != "unadjusted":
        raise PriceAccessError(
            "only the unadjusted price profile is supported"
        )
    if policy is PriceAccessPolicy.VERIFIED_RAW_RESEARCH and (
        security_id is not None or revision_id is not None
    ):
        raise PriceAccessError(
            "identity and revision filters require canonical prices"
        )
    if not expected:
        return ()
    if policy is PriceAccessPolicy.CANONICAL_ONLY:
        return _unique(
            _canonical(scope, set(expected), security_id, revision_id)
        )
    raw = _research(
        scope.symbol, scope.mic, scope.start, scope.through, sessions
    )
    return _unique(raw)


def _validate_request(
    symbol: str,
    start: date,
    end: date,
    policy: PriceAccessPolicy,
    as_of: date | None,
    require_pit: bool,
) -> str:
    if not isinstance(policy, PriceAccessPolicy):
        raise PriceAccessError("explicit price access policy required")
    if any(type(day) is not date for day in (start, end)) or (
        as_of is not None and type(as_of) is not date
    ):
        raise PriceAccessError("date-only session bounds required")
    if not _FIRST <= start <= end <= _LAST:
        raise PriceAccessError("range exceeds approved evidence bounds")
    if require_pit:
        raise PriceAccessError(
            "verified historical publication time unavailable"
        )
    for mic, symbols in ROSTER.items():
        if symbol in symbols.split():
            return mic
    raise PriceAccessError("symbol outside approved universe")


def _sessions(mic: str) -> tuple[Session, ...]:
    return (
        *load_sessions(_historical_calendar(mic)),
        *load_sessions(_calendar(mic)),
    )


def _archives(symbol: str) -> tuple[Path, ...]:
    historical = (
        EVIDENCE / "aapl-one-year-raw-only-v1"
        if symbol == "AAPL"
        else EVIDENCE / "one-year-cohort-raw-v1" / symbol
    )
    return historical / "raw.sqlite", RAW


def _research(
    symbol: str,
    mic: str,
    start: date,
    end: date,
    sessions: tuple[Session, ...],
) -> Iterator[PriceObservation]:
    scope = PriceScope(symbol, mic, start, end)
    for archive in _archives(symbol):
        for run in read_raw_archive(archive):
            if not _matches_scope(run, scope) or run.batch is None:
                continue
            coverage = reconcile_capture(archive, run, scope, sessions)
            if coverage.issue == "EMPTY_CAPTURE":
                continue
            if coverage.unexpected or coverage.duplicates or coverage.issue:
                raise PriceAccessError(
                    f"raw session reconciliation failed for {symbol}"
                )
            for payload in run.batch.payloads:
                yield from _payload_observations(scope, archive, payload)


def _matches_scope(run: ArchivedRawRun, scope: PriceScope) -> bool:
    req = run.request
    return (
        req.symbols == (scope.symbol,)
        and req.scope is Scope.MARKET_PRICES
        and req.start_date <= scope.through
        and req.end_date >= scope.start
    )


def _payload_observations(
    scope: PriceScope,
    archive: Path,
    payload: CommittedRawPayload,
) -> Iterator[PriceObservation]:
    for index, row in enumerate(
        _read_records(payload.response.body, scope.symbol)
    ):
        result = _raw_observation(
            scope, archive, payload.reference, index, row
        )
        if scope.start <= result.session <= scope.through:
            yield result


def _raw_observation(
    scope: PriceScope,
    archive: Path,
    source: RawPayloadRef,
    index: int,
    row: object,
) -> PriceObservation:
    if not isinstance(row, dict):
        raise PriceAccessError("invalid raw bar")
    timestamp = _timestamp(row.get("t"))
    values = _verified_values(row)
    return PriceObservation(
        _bar_day(timestamp),
        scope.symbol,
        scope.mic,
        timestamp,
        *values,
        source,
        index,
        archive,
        False,
        "UNVERIFIED_PROVIDER_SYMBOL",
    )


def _verified_values(
    row: dict[str, object]
) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal]:
    open_, high, low, close, volume = (
        _number(row.get(key), key) for key in _FIELDS
    )
    if not (0 < low <= open_ <= high and low <= close <= high and volume >= 0):
        raise PriceAccessError("invalid raw OHLCV")
    return open_, high, low, close, volume


def _canonical(
    scope: PriceScope,
    sessions: set[date],
    security_id: str | None,
    revision_id: str | None,
) -> Iterator[PriceObservation]:
    assertions = _assertions(DATABASE)
    batches = _canonical_batches()
    for stored, projected in _stored_prices(scope, security_id, revision_id):
        bar = stored.candidate
        if not isinstance(bar, PriceBar) or bar.trading_date not in sessions:
            continue
        binding = project_security_binding(
            assertions, scope.symbol, bar.trading_date
        ).binding
        batch = batches.get((bar.lineage.run_id, bar.lineage.request_id))
        if (
            binding is None
            or binding.exchange != scope.mic
            or batch is None
            or projected["exchange_mic"] not in (None, binding.exchange)
            or _verified_raw_issue(bar, batch, binding) is not None
        ):
            raise PriceAccessError("canonical identity or lineage failed")
        yield _canonical_observation(stored, bar, scope.mic, batch)


def _canonical_batches() -> dict[tuple[str, str], CommittedRawBatch]:
    return {
        (r.request.run_id, r.request.request_id): r.batch
        for r in read_raw_archive(DATABASE)
        if r.batch is not None
    }


_STOCK_QUERY = (
    "SELECT * FROM stock_prices WHERE ticker = ? AND session_date BETWEEN ? AND ?"
    " AND observation_id IS NOT NULL"
    " AND (? IS NULL OR security_id = ?) AND (? IS NULL OR revision_id = ?)"
    " ORDER BY session_date, observation_id"
)


def _stored_prices(
    scope: PriceScope,
    security_id: str | None,
    revision_id: str | None,
) -> Iterator[tuple[StoredAssessment, sqlite3.Row]]:
    with closing(
        sqlite3.connect(DATABASE.resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        params = (
            scope.symbol,
            scope.start.isoformat(),
            scope.through.isoformat(),
            security_id,
            security_id,
            revision_id,
            revision_id,
        )
        for projected in db.execute(_STOCK_QUERY, params):
            yield _verified_projection(db, projected), projected


def _verified_projection(
    db: sqlite3.Connection, projected: sqlite3.Row
) -> StoredAssessment:
    (assessment_id,) = db.execute(
        "SELECT min(assessment_id) FROM canonical_assessments WHERE observation_id = ?",
        (projected["observation_id"],),
    ).fetchone()
    if not isinstance(assessment_id, str):
        raise PriceAccessError("canonical assessment missing")
    row = assessment_row(db, assessment_id)
    if row is None:
        raise PriceAccessError("canonical assessment vanished")
    stored = decode_assessment_row(row)
    validate_audit(db, stored.first_write_id)
    if tuple(projected) != price_values(stored, projected["exchange_mic"]):
        raise PriceAccessError(
            "stock price projection differs from canonical data"
        )
    return stored


def _canonical_observation(
    stored: StoredAssessment, bar: PriceBar, mic: str, batch: CommittedRawBatch
) -> PriceObservation:
    return PriceObservation(
        bar.trading_date,
        bar.source_symbol,
        mic,
        bar.source_timestamp_ms,
        bar.open,
        bar.high,
        bar.low,
        bar.close,
        bar.volume,
        _canonical_source(bar, batch),
        bar.lineage.record_index,
        DATABASE,
        True,
        "APPROVED_DATE_EFFECTIVE_BINDING",
        bar.security_id,
        observation_id=stored.observation_id,
        revision_id=stored.revision_id,
        quality_provenance=stored.disposition.quality.recorded_provenance.value,
    )


def _canonical_source(
    bar: PriceBar, batch: CommittedRawBatch
) -> RawPayloadRef:
    return next(
        z.reference
        for z in batch.payloads
        if z.reference.raw_payload_id == bar.lineage.raw_payload_id
    )


def _unique(
    observations: Iterator[PriceObservation],
) -> tuple[PriceObservation, ...]:
    indexed: dict[date, PriceObservation] = {}
    for row in observations:
        if row.session in indexed:
            raise PriceAccessError(
                f"duplicate or conflicting bar for {row.symbol} on {row.session}"
            )
        indexed[row.session] = row
    return tuple(indexed[day] for day in sorted(indexed))


def _crosses_boundary(
    first: date, last: date, boundaries: tuple[date, ...]
) -> bool:
    return any(first < boundary <= last for boundary in boundaries)


def _series(
    policy: PriceAccessPolicy,
    symbol: str,
    mic: str,
    expected: tuple[date, ...],
    rows: tuple[PriceObservation, ...],
    as_of: date | None,
) -> PriceSeries:
    observed = {row.session for row in rows}
    boundaries = tuple(
        day
        for day in _XOM_BOUNDARIES
        if symbol == "XOM" and expected and expected[0] < day <= expected[-1]
    )
    return PriceSeries(
        policy,
        symbol,
        mic,
        rows,
        expected,
        tuple(d for d in expected if d not in observed),
        as_of,
        _limitations(policy, symbol),
        "ETF" if symbol == "SPY" else None,
        boundaries,
    )


def _limitations(policy: PriceAccessPolicy, symbol: str) -> tuple[str, ...]:
    limits: tuple[str, ...] = (
        "PIT_UNKNOWN: historical publication time is unverified; as_of bounds sessions only.",
    )
    if policy is PriceAccessPolicy.VERIFIED_RAW_RESEARCH:
        limits += (
            "Research only. Canonical admission and continuous security identity are unverified for this series.",
        )
    if symbol == "XOM":
        limits += (
            "XOM legal transition July 1, 2026; provider assignment intervals unresolved.",
        )
    if symbol == "SPY":
        limits += (
            "SPY is an ETF. Sponsor listing date 1993-01-22 differs from the provider's 2009-02-24 observation.",
        )
    return limits
