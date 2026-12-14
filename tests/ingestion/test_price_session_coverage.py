"""Exercise the offline planner with immutable and synthetic evidence."""

from dataclasses import replace
from datetime import date, datetime, time, timezone
from hashlib import sha256
from pathlib import Path
import sqlite3

import pytest
from acquisition_helpers import (
    FakeClock,
    ScriptedTransport,
    json_response,
    validated_request,
)

from stock_radar.ingestion.acquisition.workflow import Acquirer
from stock_radar.ingestion.contracts.acquisition_policy import (
    AcquisitionPolicy,
)
from stock_radar.ingestion.contracts.raw_capture import (
    RawRunStatus,
    RawStorageError,
)
from stock_radar.ingestion.price_session_coverage import (
    CalendarApproval,
    CalendarArtifact,
    PlanStatus,
    PlanningPolicy,
    PricePlan,
    PriceScope,
    _bar_day,
    load_sessions,
    plan_price_sessions,
)
from stock_radar.ingestion.raw_capture.sqlite_store import (
    SqliteRawStore,
    read_raw_archive,
)
from stock_radar.ingestion.raw_capture.workflow import capture_raw

ROOT = Path(__file__).resolve().parents[2] / ".validation-evidence"
START = date(2025, 12, 1)
END = date(2026, 11, 30)
DECEMBER = date(2026, 12, 1)
FIRST = date(2026, 1, 2)
MIDDLE = date(2026, 1, 5)
LAST = date(2026, 1, 6)
HOLIDAY = date(2026, 1, 1)
WEEKEND = date(2026, 1, 3)
EARLY_CLOSE = date(2026, 11, 27)
POLICY = PlanningPolicy(
    datetime(2026, 12, 10, tzinfo=timezone.utc), END, START, END, 5, 5
)
VENUES = {
    "XNAS": ("AAPL", "AMZN", "COST", "MSFT"),
    "XNYS": ("CAT", "JPM", "NEE", "PG", "UNH", "XOM"),
    "ARCX": ("SPY",),
}
DATES_DIGEST = (
    "66e4415743da675048c1d71e4ef8c463e010e44f85c3286a0d6ae6caa6393656"
)
XNAS_EXCEPTIONS = (
    "ba43f69b5380e6c2e8291ee270f43a20dc9e7dd96f4da1c58c841c7143f42a7e"
)
NYSE_EXCEPTIONS = (
    "1adff36332c397a07bc206ec75a558acc2f9417bbfa9cc06f457a64f828085b3"
)
XNAS_SOURCES = (
    "148a527918d4b72d6ce5abd54dcf34ca154c29e491f01ae4c36bea9dc947e7c9"
)
NYSE_SOURCES = (
    "d6efb1ac54add4aeaf15566c261f50020ddddd2e24e18db595b39148e6b5cab6"
)


def _calendar(mic: str = "XNAS") -> CalendarApproval:
    nasdaq = mic == "XNAS"
    directory = ROOT / (
        "aapl-basic-one-year-v1" if nasdaq else "nyse-one-year-calendars-v1"
    )
    stem = "xnas-one-year" if nasdaq else mic.lower()
    return CalendarApproval(
        mic,
        "v1",
        START,
        END,
        CalendarArtifact(directory / f"{stem}-sessions-v1.txt", DATES_DIGEST),
        CalendarArtifact(
            directory / f"{stem}-exceptions-v1.csv",
            XNAS_EXCEPTIONS if nasdaq else NYSE_EXCEPTIONS,
        ),
        CalendarArtifact(
            directory / "sources.tsv", XNAS_SOURCES if nasdaq else NYSE_SOURCES
        ),
    )


def _archive(symbol: str) -> Path:
    if symbol == "AAPL":
        return ROOT / "aapl-one-year-raw-only-v1" / "raw.sqlite"
    return ROOT / "one-year-cohort-raw-v1" / symbol / "raw.sqlite"


def _cohort_plan(symbol: str, mic: str) -> PricePlan:
    return plan_price_sessions(
        PriceScope(symbol, mic, START, END),
        _calendar(mic),
        POLICY,
        (_archive(symbol),),
    )


def _assert_baseline(symbol: str, plan: PricePlan) -> int:
    (capture,) = plan.captures
    assert plan.status is PlanStatus.PLAN_ONLY
    assert not (
        plan.missing
        or plan.windows
        or capture.duplicates
        or capture.unexpected
    )
    assert (
        plan.latest_contiguous
        == plan.highest_observed
        == plan.highest_verified
        == END
    )
    assert len(capture.covered) == 251, symbol
    assert capture.receipt.status is RawRunStatus.COMPLETE
    disposition = capture.archive.with_name("disposition.txt").read_text()
    assert disposition.splitlines()[0] == "UNVERIFIED_IDENTITY"
    return sum(count for _, count in capture.counts)


def test_exact_cohort_coverage_and_no_new_work() -> None:
    assert (
        sum(
            _assert_baseline(symbol, _cohort_plan(symbol, mic))
            for mic, symbols in VENUES.items()
            for symbol in symbols
        )
        == 2761
    )
    assert sum(map(len, VENUES.values())) == 11


def _synthetic_plan(path: Path, policy: PlanningPolicy = POLICY) -> PricePlan:
    return plan_price_sessions(
        PriceScope("AAPL", "XNAS", HOLIDAY, LAST), _calendar(), policy, (path,)
    )


def _stamp(day: date) -> int:
    return int(datetime.combine(day, time(5), timezone.utc).timestamp()) * 1000


def _capture(
    path: Path,
    days: tuple[date, ...],
    *,
    adjusted: bool = False,
    symbol: str = "AAPL",
    status: int = 200,
    pending: bool = False,
) -> None:
    input_request = validated_request()
    request = replace(input_request.request, end_date=LAST, symbols=(symbol,))
    payload: dict[str, object] = {
        "status": "OK",
        "ticker": symbol,
        "adjusted": adjusted,
        "results": [
            dict(t=_stamp(day), o=1, h=2, l=1, c=2, v=10) for day in days
        ],
    }
    if pending:
        payload["next_url"] = (
            f"https://api.massive.com/v2/aggs/ticker/{symbol}/range/1/day/{HOLIDAY}/{LAST}?cursor=next"
        )
    transport = ScriptedTransport([json_response(payload, status)])
    acquirer = Acquirer(transport, AcquisitionPolicy(max_pages=1), FakeClock())
    result = acquirer.acquire(replace(input_request, request=request))
    capture_raw(result, SqliteRawStore(path))


@pytest.mark.parametrize("missing", [FIRST, MIDDLE, LAST])
def test_detects_first_middle_and_final_gaps(
    tmp_path: Path, missing: date
) -> None:
    archive = tmp_path / "raw.sqlite"
    _capture(
        archive, tuple(day for day in (FIRST, MIDDLE, LAST) if day != missing)
    )
    plan = _synthetic_plan(archive)
    (window,) = plan.windows
    assert window.sessions == plan.missing == (missing,)
    assert plan.captures[0].missing == (missing,)
    assert plan.highest_verified == (MIDDLE if missing == LAST else LAST)
    assert (
        plan.latest_contiguous
        == {FIRST: None, MIDDLE: FIRST, LAST: MIDDLE}[missing]
    )
    assert _synthetic_plan(archive) == plan


@pytest.mark.parametrize("day", [WEEKEND, HOLIDAY])
def test_exchange_closures_produce_no_work(day: date) -> None:
    scope = PriceScope("AAPL", "XNAS", day, day)
    result = plan_price_sessions(scope, _calendar(), POLICY, ())
    assert result.status is PlanStatus.PLAN_ONLY
    assert not (result.missing or result.windows)


def test_early_close_requires_both_close_and_approved_readiness() -> None:
    scope = PriceScope("AAPL", "XNAS", EARLY_CLOSE, EARLY_CLOSE)
    close = datetime(2026, 11, 27, 18, tzinfo=timezone.utc)
    ready = replace(POLICY, planning_time=close, last_ready=EARLY_CLOSE)
    too_early = replace(ready, planning_time=close.replace(minute=0, hour=17))
    unavailable = replace(ready, last_ready=date(2026, 11, 25))
    assert plan_price_sessions(scope, _calendar(), ready, ()).windows[
        0
    ].sessions == (EARLY_CLOSE,)
    for policy in (too_early, unavailable):
        plan = plan_price_sessions(scope, _calendar(), policy, ())
        assert plan.deferred == (EARLY_CLOSE,)
        assert not plan.windows


@pytest.mark.parametrize("mic", VENUES)
def test_calendar_cutoff_blocks_december(mic: str) -> None:
    calendar = _calendar(mic)
    assert load_sessions(calendar)[-1].day == END
    scope = PriceScope(VENUES[mic][0], mic, DECEMBER, DECEMBER)
    result = plan_price_sessions(scope, calendar, POLICY, ())
    assert result.status is PlanStatus.CALENDAR_BLOCKED
    assert result.calendar_blocked == (DECEMBER, DECEMBER)
    assert not result.windows


@pytest.mark.parametrize(
    "kind", ["absent", "checksum", "identity", "missing_file"]
)
def test_missing_or_invalid_calendar_blocks(kind: str) -> None:
    calendar = _calendar()
    invalid = {
        "absent": None,
        "checksum": replace(
            calendar, dates=replace(calendar.dates, sha256="0" * 64)
        ),
        "identity": replace(calendar, sources=_calendar("XNYS").sources),
        "missing_file": replace(
            calendar,
            exceptions=replace(calendar.exceptions, path=ROOT / "missing"),
        ),
    }
    result = plan_price_sessions(
        PriceScope("AAPL", "XNAS", FIRST, LAST), invalid[kind], POLICY, ()
    )
    assert result.status is PlanStatus.CALENDAR_BLOCKED
    assert not result.windows


@pytest.mark.parametrize(
    "days, issue, duplicates, unexpected",
    [
        ((FIRST, FIRST), None, (FIRST,), ()),
        ((HOLIDAY, FIRST), None, (), (HOLIDAY,)),
        ((), "EMPTY_CAPTURE", (), ()),
    ],
)
def test_complete_receipt_does_not_prove_coverage(
    tmp_path: Path,
    days: tuple[date, ...],
    issue: str | None,
    duplicates: tuple[date, ...],
    unexpected: tuple[date, ...],
) -> None:
    archive = tmp_path / "raw.sqlite"
    _capture(archive, days)
    (capture,) = _synthetic_plan(archive).captures
    assert capture.receipt.status is RawRunStatus.COMPLETE
    assert capture.issue == issue and not capture.covered
    assert capture.duplicates == duplicates
    assert capture.unexpected == unexpected
    assert sum(count for _, count in capture.counts) == len(days)


@pytest.mark.parametrize(
    "symbol, adjusted, reason",
    [
        ("MSFT", False, "REQUEST_SCOPE_MISMATCH"),
        ("AAPL", True, "INVALID_DAILY_PAYLOAD"),
    ],
)
def test_profile_conflicts_cannot_supply_coverage(
    tmp_path: Path,
    symbol: str,
    adjusted: bool,
    reason: str,
) -> None:
    archive = tmp_path / "raw.sqlite"
    _capture(archive, (FIRST,), symbol=symbol, adjusted=adjusted)
    result = _synthetic_plan(archive)
    assert result.captures[0].issue == reason
    assert not result.captures[0].covered


@pytest.mark.parametrize("http_status, pending", [(403, False), (200, True)])
def test_failed_and_interrupted_traversals_retain_ledger(
    tmp_path: Path,
    http_status: int,
    pending: bool,
) -> None:
    archive = tmp_path / "raw.sqlite"
    _capture(archive, (FIRST,), status=http_status, pending=pending)
    (run,) = read_raw_archive(archive)
    assert run.receipt.status is RawRunStatus.FAILED
    assert run.batch is None
    (page,) = run.receipt.pending
    assert (page.original_url is not None) is pending
    assert run.receipt.error_code == (
        "page_limit" if pending else "http_error"
    )
    assert _synthetic_plan(archive).missing == (FIRST, MIDDLE, LAST)


def test_incomplete_capture_and_uncommitted_run_are_distinct(
    tmp_path: Path,
) -> None:
    path = tmp_path / "raw.sqlite"
    store = SqliteRawStore(path)
    assert read_raw_archive(path) == ()
    request = validated_request()
    acquirer = Acquirer(
        ScriptedTransport([json_response({"status": "OK", "results": []})]),
        clock=FakeClock(),
    )
    result = acquirer.acquire(request)
    assert read_raw_archive(path) == ()
    receipt = capture_raw(
        replace(result, pending=(result.attempts[0].page,)), store
    )
    assert receipt.status is RawRunStatus.INCOMPLETE
    (run,) = read_raw_archive(path)
    assert run.receipt == receipt and run.batch is None


def test_checksum_failure_blocks_without_rewriting(tmp_path: Path) -> None:
    archive = tmp_path / "raw.sqlite"
    _capture(archive, (FIRST,))
    with sqlite3.connect(archive) as connection:
        connection.execute("DROP TRIGGER raw_payloads_no_update")
        connection.execute("UPDATE raw_payloads SET sha256 = ?", ("0" * 64,))
    before = sha256(archive.read_bytes()).digest()
    plan = _synthetic_plan(archive)
    assert plan.status is PlanStatus.ARCHIVE_BLOCKED
    assert plan.blocked_archives == (archive,) and not plan.windows
    assert sha256(archive.read_bytes()).digest() == before


def test_reader_rejects_missing_archive_and_sidecars(tmp_path: Path) -> None:
    archive = tmp_path / "raw.sqlite"
    with pytest.raises(RawStorageError):
        read_raw_archive(archive)
    assert not archive.exists()
    _capture(archive, (FIRST,))
    archive.with_name("raw.sqlite-wal").touch()
    with pytest.raises(RawStorageError):
        read_raw_archive(archive)


def test_separate_windows_and_page_and_entitlement_limits(
    tmp_path: Path,
) -> None:
    archive = tmp_path / "raw.sqlite"
    _capture(archive, (MIDDLE,))
    plan = _synthetic_plan(archive)
    assert tuple(window.sessions for window in plan.windows) == (
        (FIRST,),
        (LAST,),
    )
    budget = _synthetic_plan(archive, replace(POLICY, page_budget=1))
    assert budget.windows == plan.windows[:1] and budget.budget_deferred == (
        LAST,
    )
    entitled = _synthetic_plan(
        archive, replace(POLICY, entitlement_end=MIDDLE)
    )
    assert entitled.windows == plan.windows[
        :1
    ] and entitled.entitlement_blocked == (LAST,)


def test_planning_preserves_raw_only_archive(tmp_path: Path) -> None:
    archive = tmp_path / "raw.sqlite"
    _capture(archive, (FIRST, MIDDLE, LAST))
    before = archive.read_bytes()
    assert not _synthetic_plan(archive).missing
    assert archive.read_bytes() == before
    with sqlite3.connect(
        archive.as_uri() + "?mode=ro", uri=True
    ) as connection:
        tables = connection.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'table'"
        ).fetchall()
    assert {name for (name,) in tables} == {
        "raw_ingestion_runs",
        "raw_attempts",
        "raw_payloads",
    }


@pytest.mark.parametrize(
    "utc_instant, expected",
    [
        (datetime(2026, 12, 7, 2, tzinfo=timezone.utc), date(2026, 12, 7)),
        (datetime(2027, 7, 12, 1, tzinfo=timezone.utc), date(2027, 7, 12)),
        (datetime(2026, 7, 6, 4, tzinfo=timezone.utc), date(2026, 7, 6)),
    ],
)
def test_daily_date_uses_eastern_dst_offset(
    utc_instant: datetime, expected: date
) -> None:
    assert _bar_day(int(utc_instant.timestamp()) * 1000) == expected


@pytest.mark.parametrize(
    "timestamp", [None, True, "1796608800000", 1796608800000.0]
)
def test_daily_date_rejects_non_integer_timestamp(timestamp: object) -> None:
    with pytest.raises(ValueError, match="invalid daily timestamp"):
        _bar_day(timestamp)


@pytest.mark.parametrize(
    "instant",
    [
        datetime(2026, 12, 5, 2, tzinfo=timezone.utc),
        datetime(2026, 12, 7, 1, tzinfo=timezone.utc),
        datetime(2027, 7, 12, 2, tzinfo=timezone.utc),
    ],
)
def test_daily_date_rejects_unsupported_anchors(instant: datetime) -> None:
    with pytest.raises(ValueError):
        _bar_day(int(instant.timestamp()) * 1000)


def test_daily_date_rejects_nonzero_subsecond_at_overnight_anchor() -> None:
    instant = datetime(2026, 12, 7, 2, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="overnight daily timestamp"):
        _bar_day(int(instant.timestamp()) * 1000 + 1)
