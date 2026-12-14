"""Offline long-window acquisition and session reconciliation."""

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import pytest
from acquisition_helpers import FakeClock, ScriptedTransport, json_response
from test_validation_runner import (
    _arguments,
    _assertion,
    _manifest,
    _scripted_config,
)
from stock_radar.ingestion import validation_runner as runner
from stock_radar.ingestion.acquisition.workflow import Acquirer
from stock_radar.ingestion.contracts.acquisition_policy import (
    AcquisitionPolicy,
)
from stock_radar.ingestion.contracts.acquisition_results import (
    AcquisitionResult,
)
from stock_radar.ingestion.contracts.http_responses import HttpResponse
from stock_radar.ingestion.normalization.massive_price_bars import (
    normalize_massive_price_bars,
)
from stock_radar.ingestion.policy.input_policy import validate_input
from stock_radar.ingestion.raw_capture.sqlite_store import SqliteRawStore
from stock_radar.ingestion.raw_capture.workflow import capture_raw


START = date(2021, 12, 1)
END = date(2026, 11, 30)
CONTINUATION = (
    "https://api.massive.com/v2/aggs/ticker/AAPL/range/1/day/"
    "2021-12-01/2026-11-30?cursor=fixture"
)


@dataclass(frozen=True)
class SessionDifferences:
    missing: tuple[date, ...]
    unexpected: tuple[date, ...]
    duplicates: tuple[date, ...]


def _reconcile(
    expected: tuple[date, ...], observed: tuple[date, ...]
) -> SessionDifferences:
    assert expected and len(set(expected)) == len(expected)
    counts = Counter(observed)
    return SessionDifferences(
        tuple(sorted(set(expected) - counts.keys())),
        tuple(sorted(counts.keys() - set(expected))),
        tuple(sorted(day for day, count in counts.items() if count > 1)),
    )


@pytest.fixture
def synthetic_sessions() -> tuple[date, ...]:
    """Weekday-only test grid, deliberately unrelated to exchange schedules."""
    weekdays = tuple(
        day
        for offset in range((END - START).days + 1)
        if (day := START + timedelta(days=offset)).weekday() < 5
    )
    return weekdays[:625] + weekdays[-625:]


def _plan(
    tmp_path: Path,
    symbol: str,
    start: date,
    end: date,
    assertions: tuple[dict[str, object], ...],
) -> runner.ValidationPlan:
    manifest = _manifest(tmp_path / "assertions.json", *assertions)
    args = _arguments(tmp_path, symbol, manifest=manifest)
    args.extend(("--start", start.isoformat(), "--end", end.isoformat()))
    return runner.preflight(runner._parser().parse_args(args))


@pytest.fixture
def historical_plan(tmp_path: Path) -> runner.ValidationPlan:
    assertion = _assertion("AAPL", START.isoformat(), END.isoformat())
    return _plan(tmp_path, "AAPL", START, END, (assertion,))


def _response(days: tuple[date, ...], **extra: object) -> HttpResponse:
    rows = [
        {"t": _stamp(day), "o": 10, "h": 11, "l": 10, "c": 11, "v": 1}
        for day in days
    ]
    return json_response(
        {"status": "OK", "resultsCount": len(rows), "results": rows, **extra}
    )


def _stamp(day: date) -> int:
    return int(datetime.combine(day, time(), timezone.utc).timestamp()) * 1000


def _acquire(
    plan: runner.ValidationPlan, *responses: HttpResponse
) -> tuple[AcquisitionResult, ScriptedTransport]:
    config = _scripted_config(plan)
    transport = ScriptedTransport(list(responses))
    request = validate_input(
        plan.securities[0].request, {config.provider: config}
    )
    policy = AcquisitionPolicy(max_pages=plan.pages)
    return Acquirer(transport, policy, FakeClock()).acquire(request), transport


def _observed(
    plan: runner.ValidationPlan, result: AcquisitionResult
) -> tuple[date, ...]:
    store = SqliteRawStore(plan.database)
    capture_raw(result, store)
    item = plan.securities[0]
    normalized = normalize_massive_price_bars(
        store, item.request.run_id, item.request.request_id, item.bindings
    )
    assert not normalized.issues
    return tuple(bar.trading_date for bar in normalized.bars)


@pytest.mark.parametrize("paginated", [False, True])
def test_five_year_scope_captures_1250_daily_bars(
    historical_plan: runner.ValidationPlan,
    synthetic_sessions: tuple[date, ...],
    paginated: bool,
) -> None:
    days = synthetic_sessions
    responses = (
        (_response(days[:625], next_url=CONTINUATION), _response(days[625:]))
        if paginated
        else (_response(days),)
    )
    result, transport = _acquire(historical_plan, *responses)
    url = transport.requests[0].page.url
    assert "/AAPL/range/1/day/2021-12-01/2026-11-30?" in url
    assert all(
        flag in url for flag in ("adjusted=false", "limit=5000", "sort=asc")
    )
    assert result.complete and result.page_count == len(responses)
    observed = _observed(historical_plan, result)
    assert len(observed) == 1250
    assert _reconcile(days, observed) == SessionDifferences((), (), ())


@pytest.mark.parametrize("position", [0, 624, -1])
def test_response_completion_does_not_prove_session_coverage(
    historical_plan: runner.ValidationPlan,
    synthetic_sessions: tuple[date, ...],
    position: int,
) -> None:
    missing = synthetic_sessions[position]
    remaining = tuple(day for day in synthetic_sessions if day != missing)
    result, _ = _acquire(historical_plan, _response(remaining))
    assert result.complete
    observed = _observed(historical_plan, result)
    assert _reconcile(synthetic_sessions, observed).missing == (missing,)


def test_detects_duplicate_daily_bars_within_page(
    historical_plan: runner.ValidationPlan,
) -> None:
    result, _ = _acquire(historical_plan, _response((START, START, END)))
    assert result.complete
    observed = _observed(historical_plan, result)
    assert _reconcile((START, END), observed) == SessionDifferences(
        (), (), (START,)
    )


@pytest.mark.parametrize(
    ("extra", "expected_error"),
    [
        ({"next_url": CONTINUATION}, "http_error"),
        ({"queryCount": 5000}, "incomplete"),
    ],
)
def test_incomplete_acquisition_preserves_raw_without_admission(
    historical_plan: runner.ValidationPlan,
    extra: dict[str, object],
    expected_error: str,
) -> None:
    responses = [_response((START,), **extra)]
    if "next_url" in extra:
        responses.append(json_response({"status": "ERROR"}, status=403))
    result, transport = _acquire(historical_plan, *responses)
    assert not result.complete and result.error is not None
    assert result.error.value == expected_error
    assert len(transport.requests) == len(responses)
    store = SqliteRawStore(historical_plan.database)
    receipt = capture_raw(result, store)
    assert receipt.status.value != "complete"
    assert len(receipt.raw_payload_ids) == len(responses)


def test_entitlement_denial_stops_after_one_attempt(
    historical_plan: runner.ValidationPlan,
) -> None:
    response = json_response({"status": "ERROR"}, status=403)
    transport = ScriptedTransport([response])
    (report,) = runner._run_validation(
        historical_plan,
        _scripted_config(historical_plan),
        transport,
        FakeClock(),
    )
    assert report["status"] == "FAIL" and report["reason"] == "http_error"
    assert (
        report["attempts"]
        == report["raw_payloads"]
        == len(transport.requests)
        == 1
    )


def test_dated_aliases_require_distinct_request_segments(
    tmp_path: Path,
) -> None:
    before = date(2023, 1, 3)
    after = before + timedelta(days=1)
    old = _assertion("OLD", START.isoformat(), before.isoformat())
    new = _assertion("NEW", after.isoformat(), END.isoformat())
    assert not _plan(tmp_path, "OLD", START, END, (old, new)).ready
    first = _plan(tmp_path, "OLD", START, before, (old, new))
    second = _plan(tmp_path, "NEW", after, END, (old, new))
    assert first.ready and second.ready
    assert (
        first.securities[0].bindings[0].security_id
        == second.securities[0].bindings[0].security_id
    )


def test_delisting_uses_last_supported_listing_date(tmp_path: Path) -> None:
    last = date(2023, 1, 3)
    assertion = _assertion("EXIT", START.isoformat(), last.isoformat())
    assert not _plan(tmp_path, "EXIT", START, END, (assertion,)).ready
    assert _plan(tmp_path, "EXIT", START, last, (assertion,)).ready
    assert _reconcile((START, last), (START, last)) == SessionDifferences(
        (), (), ()
    )
