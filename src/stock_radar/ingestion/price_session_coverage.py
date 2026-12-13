"""Reconcile settled Massive daily archives and propose offline request windows."""

import csv
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from enum import Enum
from hashlib import sha256
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from stock_radar.ingestion.acquisition.response_validation import (
    JsonValue,
    decode_json_response,
    require_json_object,
    require_record_objects,
)
from stock_radar.ingestion.contracts.errors import AcquisitionError
from stock_radar.ingestion.contracts.ingestion_requests import IngestionRequest
from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.contracts.raw_capture import (
    CommittedRawBatch,
    CommittedRawPayload,
    RawCaptureError,
    RawRunReceipt,
)
from stock_radar.ingestion.raw_capture.sqlite_store import (
    ArchivedRawRun,
    read_raw_archive,
)

EASTERN = ZoneInfo("America/New_York")
MASSIVE_OVERNIGHT_START = time(21)
MASSIVE_OVERNIGHT_FIRST_TRADE_DATE = date(2026, 12, 7)
REGULAR_CLOSE = time(16)
CALENDAR_HOSTS = {
    "XNAS": ("www.nasdaqtrader.com", "www.nasdaq.net"),
    "XNYS": ("www.nyse.com",),
    "ARCX": ("www.nyse.com",),
}


@dataclass(frozen=True)
class CalendarArtifact:
    path: Path
    sha256: str

    def read_text(self) -> str:
        data = self.path.read_bytes()
        if sha256(data).hexdigest() != self.sha256:
            raise ValueError("calendar artifact checksum mismatch")
        return data.decode("utf-8")


@dataclass(frozen=True)
class CalendarApproval:
    mic: str
    version: str
    start: date
    end: date
    dates: CalendarArtifact
    exceptions: CalendarArtifact
    sources: CalendarArtifact


@dataclass(frozen=True)
class Session:
    day: date
    close: time

    def closed_by(self, planning_time: datetime) -> bool:
        close = datetime.combine(self.day, self.close, EASTERN)
        return close.astimezone(timezone.utc) <= planning_time


@dataclass(frozen=True)
class PriceScope:
    """One working MIC and Massive daily unadjusted provider symbol."""

    symbol: str
    mic: str
    start: date
    through: date

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[A-Z0-9][A-Z0-9.\-]{0,31}", self.symbol):
            raise ValueError("invalid provider symbol")
        if self.mic not in CALENDAR_HOSTS or self.start > self.through:
            raise ValueError("invalid price scope")


@dataclass(frozen=True)
class PlanningPolicy:
    planning_time: datetime
    last_ready: date
    entitlement_start: date
    entitlement_end: date
    request_budget: int
    page_budget: int

    def __post_init__(self) -> None:
        if self.planning_time.utcoffset() is None:
            raise ValueError("planning time must be timezone-aware")
        if self.entitlement_start > self.entitlement_end:
            raise ValueError("invalid entitlement bounds")
        budgets = (self.request_budget, self.page_budget)
        if any(type(budget) is not int or budget < 0 for budget in budgets):
            raise ValueError("invalid planning budget")


@dataclass(frozen=True)
class CaptureCoverage:
    archive: Path
    receipt: RawRunReceipt
    counts: tuple[tuple[date, int], ...] = ()
    missing: tuple[date, ...] = ()
    unexpected: tuple[date, ...] = ()
    duplicates: tuple[date, ...] = ()
    issue: str | None = None

    @property
    def covered(self) -> tuple[date, ...]:
        if self.issue or self.unexpected or self.duplicates:
            return ()
        return tuple(day for day, _ in self.counts)


@dataclass(frozen=True)
class RequestWindow:
    symbol: str
    mic: str
    sessions: tuple[date, ...]

    @property
    def start(self) -> date:
        return self.sessions[0]

    @property
    def end(self) -> date:
        return self.sessions[-1]


class PlanStatus(str, Enum):
    PLAN_ONLY = "PLAN_ONLY"
    CALENDAR_BLOCKED = "CALENDAR_BLOCKED"
    ARCHIVE_BLOCKED = "ARCHIVE_BLOCKED"


@dataclass(frozen=True)
class PricePlan:
    status: PlanStatus
    captures: tuple[CaptureCoverage, ...] = ()
    windows: tuple[RequestWindow, ...] = ()
    missing: tuple[date, ...] = ()
    deferred: tuple[date, ...] = ()
    entitlement_blocked: tuple[date, ...] = ()
    budget_deferred: tuple[date, ...] = ()
    calendar_blocked: tuple[date, date] | None = None
    blocked_archives: tuple[Path, ...] = ()
    highest_observed: date | None = None
    highest_verified: date | None = None
    latest_contiguous: date | None = None


def load_sessions(calendar: CalendarApproval) -> tuple[Session, ...]:
    """Validate the caller-pinned source index, date list and exceptions."""
    if calendar.mic not in CALENDAR_HOSTS or not calendar.version.strip():
        raise ValueError("invalid calendar identity")
    _verify_calendar_sources(calendar)
    days = tuple(map(_iso_day, calendar.dates.read_text().splitlines()))
    if calendar.start > calendar.end or days != tuple(sorted(set(days))):
        raise ValueError("invalid calendar dates")
    if any(not calendar.start <= day <= calendar.end for day in days):
        raise ValueError("calendar session out of bounds")
    closes = _read_exceptions(calendar, set(days))
    return tuple(Session(day, closes.get(day, REGULAR_CLOSE)) for day in days)


def _iso_day(value: str) -> date:
    day = date.fromisoformat(value)
    if day.isoformat() != value:
        raise ValueError("noncanonical calendar date")
    return day


def _verify_calendar_sources(calendar: CalendarApproval) -> None:
    rows = csv.DictReader(
        calendar.sources.read_text().splitlines(), delimiter="\t"
    )
    urls = tuple(row["source_url"] for row in rows)
    prefixes = tuple(
        f"https://{host}/" for host in CALENDAR_HOSTS[calendar.mic]
    )
    if not any(url.startswith(prefixes) for url in urls):
        raise ValueError("calendar source does not match exchange")


def _read_exceptions(
    calendar: CalendarApproval, days: set[date]
) -> dict[date, time]:
    closes: dict[date, time] = {}
    seen: set[date] = set()
    rows = csv.DictReader(calendar.exceptions.read_text().splitlines())
    for row in rows:
        day = _iso_day(row["session_date"])
        if day in seen or not calendar.start <= day <= calendar.end:
            raise ValueError("invalid calendar exception date")
        seen.add(day)
        close = _exception_close(row, day in days)
        if close is not None:
            closes[day] = close
    return closes


def _exception_close(row: dict[str, str], scheduled: bool) -> time | None:
    label = row["regular_close_eastern"]
    if row["status"] == "closed" and not scheduled and not label:
        return None
    close = time.fromisoformat(label)
    if (
        row["status"] != "early_close"
        or not scheduled
        or not time(9, 30) < close < REGULAR_CLOSE
    ):
        raise ValueError("invalid calendar exception")
    return close


def _payload_days(
    payload: CommittedRawPayload, symbol: str, route: str
) -> tuple[date, ...]:
    page = payload.reference.page
    if (page.dataset, page.identifier, page.url) != (
        "daily_bars",
        symbol,
        route,
    ):
        raise ValueError("unexpected daily page route")
    envelope = require_json_object(decode_json_response(payload.response))
    if (
        envelope.get("ticker") != symbol
        or envelope.get("adjusted") is not False
    ):
        raise ValueError("unexpected ticker or adjustment profile")
    rows = require_record_objects(envelope.get("results", []))
    if "resultsCount" in envelope and (
        type(envelope["resultsCount"]) is not int
        or envelope["resultsCount"] != len(rows)
    ):
        raise ValueError("inconsistent resultsCount")
    return tuple(_validated_bar_day(row) for row in rows)


def _validated_bar_day(row: dict[str, JsonValue]) -> date:
    numbers = tuple(row.get(field) for field in ("o", "h", "l", "c", "v"))
    if not all(type(value) in (int, float) for value in numbers):
        raise ValueError("invalid daily OHLCV")
    open_, high, low, close, volume = map(
        lambda value: Decimal(str(value)), numbers
    )
    if not (
        all(value.is_finite() for value in (open_, high, low, close, volume))
        and 0 < low <= open_ <= high
        and low <= close <= high
        and volume >= 0
    ):
        raise ValueError("invalid daily OHLCV")
    return _bar_day(row.get("t"))


def _bar_day(timestamp: object) -> date:
    if type(timestamp) is not int:
        raise ValueError("invalid daily timestamp")
    instant = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(
        milliseconds=timestamp
    )
    eastern = instant.astimezone(EASTERN)
    utc_day = instant.date()
    if utc_day < MASSIVE_OVERNIGHT_FIRST_TRADE_DATE:
        if utc_day != eastern.date():
            raise ValueError("UTC and exchange session labels differ")
        return utc_day
    if eastern.time() != MASSIVE_OVERNIGHT_START or eastern.isoweekday() in (
        5,
        6,
    ):
        raise ValueError("unsupported Massive overnight daily timestamp")
    return eastern.date() + timedelta(days=1)


def reconcile_capture(
    archive: Path,
    run: ArchivedRawRun,
    scope: PriceScope,
    sessions: tuple[Session, ...],
) -> CaptureCoverage:
    """Compare one verified archive run with an approved session grid."""
    request = run.request
    if not _matches_scope(request, scope):
        return CaptureCoverage(
            archive, run.receipt, issue="REQUEST_SCOPE_MISMATCH"
        )
    if run.batch is None:
        return CaptureCoverage(
            archive, run.receipt, issue=run.receipt.status.value
        )
    try:
        counts = _observed_counts(run.batch)
    except (AcquisitionError, ValueError, OverflowError):
        return CaptureCoverage(
            archive, run.receipt, issue="INVALID_DAILY_PAYLOAD"
        )
    selected = _sessions_within(sessions, request.start_date, request.end_date)
    expected = {session.day for session in selected}
    return _capture_coverage(archive, run.receipt, counts, expected)


def _matches_scope(request: IngestionRequest, scope: PriceScope) -> bool:
    return (request.provider, request.scope, request.symbols) == (
        Provider.MASSIVE,
        Scope.MARKET_PRICES,
        (scope.symbol,),
    )


def _sessions_within(
    sessions: tuple[Session, ...], start: date, end: date
) -> tuple[Session, ...]:
    return tuple(
        session for session in sessions if start <= session.day <= end
    )


def _observed_counts(batch: CommittedRawBatch) -> Counter[date]:
    request = batch.request
    symbol = request.symbols[0]
    route = (
        f"https://api.massive.com/v2/aggs/ticker/{symbol}/range/1/day/"
        f"{request.start_date}/{request.end_date}"
    )
    return Counter(
        day
        for payload in batch.payloads
        for day in _payload_days(payload, symbol, route)
    )


def _capture_coverage(
    archive: Path,
    receipt: RawRunReceipt,
    counts: Counter[date],
    expected: set[date],
) -> CaptureCoverage:
    return CaptureCoverage(
        archive,
        receipt,
        tuple(sorted(counts.items())),
        tuple(sorted(expected - counts.keys())),
        tuple(sorted(counts.keys() - expected)),
        tuple(sorted(day for day, count in counts.items() if count > 1)),
        None if counts else "EMPTY_CAPTURE",
    )


def _inventory(
    archives: tuple[Path, ...],
    scope: PriceScope,
    sessions: tuple[Session, ...],
    shared_archive: Path | None,
    reuse_archives: tuple[Path, ...] = (),
) -> tuple[tuple[CaptureCoverage, ...], tuple[Path, ...]]:
    captures: list[CaptureCoverage] = []
    blocked: list[Path] = []
    paths = (
        (*archives, shared_archive) if shared_archive is not None else archives
    )
    for archive in sorted(set(paths + reuse_archives)):
        try:
            runs = read_raw_archive(archive)
        except (RawCaptureError, OSError):
            blocked.append(archive)
            continue
        shared = archive == shared_archive or archive in reuse_archives
        captures.extend(
            reconcile_capture(archive, run, scope, sessions)
            for run in runs
            if _include_capture(run, scope, shared)
        )
    return tuple(captures), tuple(blocked)


def _include_capture(
    run: ArchivedRawRun, scope: PriceScope, shared: bool
) -> bool:
    if not shared:
        return True
    request = run.request
    return (
        request.symbols == (scope.symbol,)
        and request.scope is Scope.MARKET_PRICES
        and request.start_date <= scope.through
        and scope.start <= request.end_date
    )


def _windows(
    scope: PriceScope, sessions: tuple[Session, ...], eligible: set[date]
) -> tuple[RequestWindow, ...]:
    groups: list[list[date]] = []
    previous_eligible = False
    for session in sessions:
        if session.day in eligible:
            if not previous_eligible or len(groups[-1]) == 251:
                groups.append([])
            groups[-1].append(session.day)
        previous_eligible = session.day in eligible
    return tuple(
        RequestWindow(scope.symbol, scope.mic, tuple(group))
        for group in groups
    )


def _latest_contiguous(
    sessions: tuple[Session, ...], verified: set[date]
) -> date | None:
    latest = None
    for session in sessions:
        if session.day not in verified:
            break
        latest = session.day
    return latest


def _plan_coverage(
    scope: PriceScope,
    policy: PlanningPolicy,
    sessions: tuple[Session, ...],
    captures: tuple[CaptureCoverage, ...],
) -> PricePlan:
    dates = {session.day for session in sessions}
    observed = dates & {
        day for capture in captures for day, _ in capture.counts
    }
    verified = dates & {day for capture in captures for day in capture.covered}
    missing = dates - verified
    planned = _allocate_windows(scope, policy, sessions, missing)
    return PricePlan(
        PlanStatus.PLAN_ONLY,
        captures,
        windows=planned.windows,
        missing=tuple(sorted(missing)),
        deferred=planned.not_ready,
        entitlement_blocked=planned.outside_entitlement,
        budget_deferred=planned.over_budget,
        highest_observed=max(observed, default=None),
        highest_verified=max(verified, default=None),
        latest_contiguous=_latest_contiguous(sessions, verified),
    )


@dataclass(frozen=True)
class _WindowAllocation:
    windows: tuple[RequestWindow, ...]
    not_ready: tuple[date, ...]
    outside_entitlement: tuple[date, ...]
    over_budget: tuple[date, ...]


def _allocate_windows(
    scope: PriceScope,
    policy: PlanningPolicy,
    sessions: tuple[Session, ...],
    missing: set[date],
) -> _WindowAllocation:
    ready = {
        session.day
        for session in sessions
        if session.day <= policy.last_ready
        and session.closed_by(policy.planning_time)
    }
    entitled = {
        day
        for day in missing
        if policy.entitlement_start <= day <= policy.entitlement_end
    }
    windows = _windows(scope, sessions, ready & entitled)
    cap = min(policy.request_budget, policy.page_budget)
    return _WindowAllocation(
        windows[:cap],
        tuple(sorted(missing - ready)),
        tuple(sorted(missing - entitled)),
        tuple(day for window in windows[cap:] for day in window.sessions),
    )


def _approved_sessions(
    scope: PriceScope, calendar: CalendarApproval | None
) -> tuple[Session, ...]:
    if calendar is None or calendar.mic != scope.mic:
        raise ValueError("calendar approval unavailable")
    if scope.start < calendar.start or scope.through > calendar.end:
        raise ValueError("planning scope exceeds calendar approval")
    return load_sessions(calendar)


def plan_price_sessions(
    scope: PriceScope,
    calendar: CalendarApproval | None,
    policy: PlanningPolicy,
    archives: tuple[Path, ...],
    *,
    shared_archive: Path | None = None,
    reuse_archives: tuple[Path, ...] = (),
) -> PricePlan:
    """Plan one symbol using a trusted calendar approval and settled archives."""
    try:
        sessions = _approved_sessions(scope, calendar)
    except (OSError, ValueError, KeyError, TypeError, csv.Error):
        return PricePlan(
            PlanStatus.CALENDAR_BLOCKED,
            calendar_blocked=(scope.start, scope.through),
        )
    captures, blocked = _inventory(
        archives, scope, sessions, shared_archive, reuse_archives
    )
    if blocked:
        return PricePlan(
            PlanStatus.ARCHIVE_BLOCKED, captures, blocked_archives=blocked
        )
    selected = _sessions_within(sessions, scope.start, scope.through)
    return _plan_coverage(scope, policy, selected, captures)
