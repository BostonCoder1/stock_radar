"""Exercise daily authorization, acquisition and restart using offline fixtures."""

from dataclasses import replace
from datetime import date, datetime, time, timezone
import fcntl
import json
from hashlib import sha256
from pathlib import Path
import sqlite3
from typing import Never
from zoneinfo import ZoneInfo

import pytest
from acquisition_helpers import (
    FakeClock,
    ScriptedTransport,
    json_response,
    validated_request,
)
from test_price_session_coverage import (
    DECEMBER,
    EARLY_CLOSE,
    END,
    FIRST,
    HOLIDAY,
    LAST,
    MIDDLE,
    POLICY,
    START,
    VENUES,
    WEEKEND,
    _archive,
    _calendar,
    _stamp,
)

from stock_radar.ingestion import daily_price_runner as runner
from stock_radar.ingestion import daily_ingestion as operational
from stock_radar.ingestion.contracts.security_master import (
    IdentityEvidence,
    SecurityMaster,
)
from stock_radar.ingestion.persistence.sqlite_store import SqliteCanonicalStore
from stock_radar.ingestion.acquisition.workflow import Acquirer
from stock_radar.ingestion.adapters.massive_adapter import MassiveAdapter
from stock_radar.ingestion.contracts.http_requests import PageRequest
from stock_radar.ingestion.contracts.http_responses import HttpResponse
from stock_radar.ingestion.contracts.ingestion_requests import ValidatedInput
from stock_radar.ingestion.contracts.provider_config import ProviderConfig
from stock_radar.ingestion.contracts.provider_types import Provider
from stock_radar.ingestion.contracts.raw_capture import (
    RawRunStatus,
    RawStorageError,
)
from stock_radar.ingestion.price_session_coverage import (
    CalendarApproval,
    CalendarArtifact,
    CaptureCoverage,
    PriceScope,
)
from stock_radar.ingestion.raw_capture.sqlite_store import (
    ArchivedRawRun,
    SqliteRawStore,
    read_raw_archive,
)
from stock_radar.ingestion.raw_capture.workflow import capture_raw
from stock_radar.ingestion.transport.http_transport import TransportError

DECEMBER_FIXTURE_DAYS = (
    1,
    2,
    3,
    4,
    7,
    8,
    9,
    10,
    11,
    14,
    15,
    16,
    17,
    18,
    21,
    22,
    23,
    24,
    28,
    29,
    30,
    31,
)

CONFIG = ProviderConfig(
    Provider.MASSIVE, 20, api_key="test-only-key", max_attempts=1
)


def _inputs(path: Path, *symbols: str) -> runner.DailyInputs:
    targets = tuple(
        runner.DailyTarget(
            PriceScope(symbol, "XNAS", FIRST, LAST), _calendar()
        )
        for symbol in symbols or ("AAPL",)
    )
    path.mkdir(mode=0o700, exist_ok=True)
    return runner.DailyInputs(targets, POLICY, path / "daily.sqlite", 3)


def _response(
    symbol: str, days: tuple[date, ...] = (FIRST, MIDDLE, LAST)
) -> HttpResponse:
    return json_response(
        {
            "ticker": symbol,
            "adjusted": False,
            "status": "OK",
            "results": [
                {"t": _stamp(day), "o": 1, "h": 2, "l": 1, "c": 2, "v": 10}
                for day in days
            ],
        }
    )


def _execute(
    plan: runner.DailyPlan,
    identifier: str,
    transport: ScriptedTransport,
    clock: FakeClock | None = None,
) -> runner.DailyResult:
    approval = runner.ExecutionApproval(
        plan, identifier, plan.uncertain_attempt
    )
    return runner.execute_daily(
        plan,
        approval,
        CONFIG,
        transport_factory=lambda: transport,
        clock=clock or FakeClock(),
    )


def _never_transport() -> Never:
    pytest.fail(
        "transport was constructed before authorization or for a no-op"
    )


def test_cohort_plan_has_no_work_or_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inputs = _inputs(tmp_path)
    targets = tuple(
        runner.DailyTarget(
            PriceScope(symbol, mic, START, END),
            _calendar(mic),
            (_archive(symbol),),
        )
        for mic, symbols in VENUES.items()
        for symbol in symbols
    )
    monkeypatch.setattr(runner, "UrllibTransport", _never_transport)
    plan = runner.plan_daily(replace(inputs, targets=targets))
    assert not (plan.work or plan.blocked)
    assert len(plan.coverage) == 11
    assert sum(len(view.captures[0].covered) for view in plan.coverage) == 2761
    assert tuple(tmp_path.iterdir()) == ()


@pytest.mark.parametrize("day", [WEEKEND, HOLIDAY, DECEMBER, EARLY_CLOSE])
def test_exchange_calendar_readiness_and_bounds(
    tmp_path: Path, day: date
) -> None:
    inputs = _inputs(tmp_path)
    target = replace(
        inputs.targets[0], scope=PriceScope("AAPL", "XNAS", day, day)
    )
    inputs = replace(inputs, targets=(target,))
    plan = runner.plan_daily(inputs)
    if day == DECEMBER:
        assert plan.blocked == ("AAPL:CALENDAR_BLOCKED",)
    elif day == EARLY_CLOSE:
        close = datetime(2026, 11, 27, 18, tzinfo=timezone.utc)
        ready = replace(inputs.policy, planning_time=close, last_ready=day)
        assert runner.plan_daily(replace(inputs, policy=ready)).work[
            0
        ].window.sessions == (day,)
        deferred = replace(ready, last_ready=date(2026, 11, 25))
        assert runner.plan_daily(replace(inputs, policy=deferred)).coverage[
            0
        ].deferred == (day,)
    else:
        assert not (plan.work or plan.blocked)


def test_invalid_calendar_and_entitlement_are_auditable(
    tmp_path: Path,
) -> None:
    inputs = _inputs(tmp_path)
    target = inputs.targets[0]
    calendar = replace(
        target.calendar,
        dates=replace(target.calendar.dates, path=tmp_path / "missing"),
    )
    bad = replace(inputs, targets=(replace(target, calendar=calendar),))
    assert runner.plan_daily(bad).blocked == ("AAPL:CALENDAR_BLOCKED",)
    policy = replace(POLICY, entitlement_end=FIRST, last_ready=FIRST)
    plan = runner.plan_daily(replace(inputs, policy=policy))
    assert plan.work[0].window.sessions == (FIRST,)
    assert plan.coverage[0].entitlement_blocked == (MIDDLE, LAST)
    assert plan.coverage[0].deferred == (MIDDLE, LAST)


@pytest.mark.parametrize(
    "field", ["last_ready", "entitlement_start", "entitlement_end"]
)
def test_readiness_and_entitlement_inputs_are_required(field: str) -> None:
    parameters = vars(POLICY).copy()
    del parameters[field]
    with pytest.raises(TypeError):
        type(POLICY)(**parameters)


@pytest.mark.parametrize(
    "change", ["absent", "symbols", "dates", "budget", "forged", "retry"]
)
def test_approval_mismatch_blocks_before_transport(
    tmp_path: Path, change: str
) -> None:
    inputs = _inputs(tmp_path)
    plan = runner.plan_daily(inputs)
    other = _different_plan(inputs, plan, change)
    approval = (
        None
        if change == "absent"
        else runner.ExecutionApproval(other, "run-1")
    )
    config = replace(CONFIG, max_attempts=2) if change == "retry" else CONFIG
    candidate = other if change == "forged" else plan
    with pytest.raises(runner.DailyExecutionError):
        runner.execute_daily(
            candidate, approval, config, transport_factory=_never_transport
        )
    assert tuple(tmp_path.iterdir()) == ()


def _different_plan(
    inputs: runner.DailyInputs, plan: runner.DailyPlan, change: str
) -> runner.DailyPlan:
    if change == "symbols":
        return runner.plan_daily(_inputs(inputs.destination.parent, "MSFT"))
    if change == "dates":
        target = inputs.targets[0]
        targets = (
            replace(target, scope=replace(target.scope, through=MIDDLE)),
        )
        return runner.plan_daily(replace(inputs, targets=targets))
    if change == "budget":
        return runner.plan_daily(
            replace(inputs, policy=replace(POLICY, page_budget=1))
        )
    if change == "forged":
        return replace(plan, work=(replace(plan.work[0], adjusted=True),))
    return plan


def test_endpoint_drift_blocks_before_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def wrong_page(
        self: MassiveAdapter, request: ValidatedInput
    ) -> tuple[PageRequest, ...]:
        return (
            PageRequest(
                "daily_bars",
                request.request.symbols[0],
                "https://invalid.test",
            ),
        )

    plan = runner.plan_daily(_inputs(tmp_path))
    monkeypatch.setattr(MassiveAdapter, "plan", wrong_page)
    with pytest.raises(runner.DailyExecutionError, match="endpoint"):
        runner.execute_daily(
            plan,
            runner.ExecutionApproval(plan, "run-1"),
            CONFIG,
            transport_factory=_never_transport,
        )


def test_shared_pacing_sequential_order_and_global_budget(
    tmp_path: Path,
) -> None:
    inputs = _inputs(tmp_path, "SPY", "MSFT", "AAPL")
    plan = runner.plan_daily(
        replace(inputs, policy=replace(POLICY, request_budget=2))
    )
    clock = FakeClock()
    transport = ScriptedTransport([_response("AAPL"), _response("MSFT")])
    result = _execute(plan, "run-1", transport, clock)
    assert [request.page.identifier for request in transport.requests] == [
        "AAPL",
        "MSFT",
    ]
    assert result.http_attempts == 2
    assert clock.sleeps == [20]
    assert [row.status for row in result.results] == [
        "RECONCILED",
        "RECONCILED",
        "DEFERRED",
    ]
    assert result.results[-1].reason == "PLAN_BUDGET"


@pytest.mark.parametrize("status", [302, 403, 429, 503])
def test_http_errors_stop_and_preserve_original_response(
    tmp_path: Path, status: int
) -> None:
    inputs = _inputs(tmp_path, "AAPL", "MSFT")
    response = json_response({"error": "denied"}, status)
    transport = ScriptedTransport([response])
    result = _execute(runner.plan_daily(inputs), "run-1", transport)
    (run,) = read_raw_archive(inputs.destination)
    assert run.receipt.status is RawRunStatus.FAILED and run.batch is None
    assert result.http_attempts == run.receipt.attempt_count == 1
    assert result.results[0].http_status == status
    assert [row.status for row in result.results] == ["FAILED", "DEFERRED"]
    assert result.results[1].reason == "EARLIER_WINDOW_FAILED"
    with sqlite3.connect(
        inputs.destination.as_uri() + "?mode=ro", uri=True
    ) as connection:
        assert connection.execute(
            "SELECT body, http_status FROM raw_payloads"
        ).fetchone() == (response.body, status)


def test_transport_failure_retains_attempt_without_response(
    tmp_path: Path,
) -> None:
    inputs = _inputs(tmp_path)
    result = _execute(
        runner.plan_daily(inputs),
        "run-1",
        ScriptedTransport([TransportError("synthetic failure")]),
    )
    (run,) = read_raw_archive(inputs.destination)
    assert run.receipt.status is RawRunStatus.FAILED
    assert run.receipt.attempt_count == result.http_attempts == 1
    assert not run.receipt.raw_payload_ids
    assert not runner.plan_daily(inputs).uncertain_attempt


def test_continuation_is_saved_without_requesting_next_page(
    tmp_path: Path,
) -> None:
    inputs = _inputs(tmp_path)
    response = json_response(
        {
            "ticker": "AAPL",
            "status": "OK",
            "adjusted": False,
            "results": [{"t": _stamp(FIRST)}],
            "next_url": f"https://api.massive.com/v2/aggs/ticker/AAPL/range/1/day/{FIRST}/{LAST}?cursor=more",
        }
    )
    result = _execute(
        runner.plan_daily(inputs), "run-1", ScriptedTransport([response])
    )
    (run,) = read_raw_archive(inputs.destination)
    assert result.http_attempts == 1
    assert result.results[0].reason == "page_limit"
    assert run.receipt.pending and run.receipt.raw_payload_ids


def test_restart_replans_only_missing_middle_and_preserves_history(
    tmp_path: Path,
) -> None:
    inputs = _inputs(tmp_path)
    initial = runner.plan_daily(inputs)
    partial = _execute(
        initial, "run-1", ScriptedTransport([_response("AAPL", (FIRST, LAST))])
    )
    assert partial.results[0].reason == "SESSION_RECONCILIATION_FAILED"
    retry = runner.plan_daily(inputs)
    assert retry.work[0].window.sessions == (MIDDLE,)
    transport = ScriptedTransport([_response("AAPL", (MIDDLE,))])
    assert _execute(retry, "run-2", transport).http_attempts == 1
    settled = runner.plan_daily(inputs)
    assert not settled.work and settled.coverage[0].latest_contiguous == LAST
    approval = runner.ExecutionApproval(settled, "run-3")
    no_op = runner.execute_daily(
        settled, approval, CONFIG, transport_factory=_never_transport
    )
    assert no_op.http_attempts == 0
    assert len(read_raw_archive(inputs.destination)) == 2


def test_committed_evidence_invalidates_previous_approval(
    tmp_path: Path,
) -> None:
    inputs = _inputs(tmp_path)
    initial = runner.plan_daily(inputs)
    _execute(initial, "run-1", ScriptedTransport([_response("AAPL")]))
    approval = runner.ExecutionApproval(initial, "run-2")
    with pytest.raises(runner.DailyExecutionError, match="changed"):
        runner.execute_daily(
            initial, approval, CONFIG, transport_factory=_never_transport
        )


def test_partial_batch_and_explicit_retry_after_http_failure(
    tmp_path: Path,
) -> None:
    inputs = _inputs(tmp_path, "AAPL", "MSFT")
    responses = [_response("AAPL"), json_response({"error": "denied"}, 403)]
    outcome = _execute(
        runner.plan_daily(inputs), "run-1", ScriptedTransport(responses)
    )
    assert [row.status for row in outcome.results] == ["RECONCILED", "FAILED"]
    retry = runner.plan_daily(inputs)
    assert [work.window.symbol for work in retry.work] == ["MSFT"]
    approval = runner.ExecutionApproval(retry, "run-1")
    with pytest.raises(runner.DailyExecutionError, match="already exists"):
        runner.execute_daily(
            retry, approval, CONFIG, transport_factory=_never_transport
        )
    assert (
        _execute(
            retry, "run-2", ScriptedTransport([_response("MSFT")])
        ).http_attempts
        == 1
    )
    assert not runner.plan_daily(inputs).work


def _capture_failure(result: object, store: SqliteRawStore) -> Never:
    raise RawStorageError("synthetic pre-commit failure")


def test_uncommitted_attempt_requires_new_acknowledged_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = _inputs(tmp_path)
    retry = _create_uncertain_attempt(inputs, monkeypatch)
    with pytest.raises(runner.DailyExecutionError, match="acknowledgment"):
        runner.execute_daily(
            retry,
            runner.ExecutionApproval(retry, "run-2"),
            CONFIG,
            transport_factory=_never_transport,
        )
    with pytest.raises(runner.DailyExecutionError, match="fresh"):
        _execute(retry, "run-1", ScriptedTransport([]))
    transport = ScriptedTransport([_response("AAPL")])
    assert _execute(retry, "run-2", transport).http_attempts == 1


def _create_uncertain_attempt(
    inputs: runner.DailyInputs, monkeypatch: pytest.MonkeyPatch
) -> runner.DailyPlan:
    with monkeypatch.context() as patch:
        patch.setattr(runner, "capture_raw", _capture_failure)
        transport = ScriptedTransport([_response("AAPL")])
        result = _execute(runner.plan_daily(inputs), "run-1", transport)
    assert result.http_attempts == 1
    assert result.results[0].reason == "CAPTURE_NOT_CONFIRMED"
    assert read_raw_archive(inputs.destination) == ()
    retry = runner.plan_daily(inputs)
    assert retry.uncertain_attempt and retry.work
    return retry


def test_lock_rejects_concurrent_execute(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)
    plan = runner.plan_daily(inputs)
    path = inputs.destination.with_suffix(".sqlite.execution")
    path.touch(mode=0o600)
    with path.open("r+b") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        approval = runner.ExecutionApproval(plan, "run-1")
        with pytest.raises(
            runner.DailyExecutionError, match="another daily execution"
        ):
            runner.execute_daily(
                plan, approval, CONFIG, transport_factory=_never_transport
            )
    assert not inputs.destination.exists()


def test_corrupt_history_and_unowned_destination_fail_closed(
    tmp_path: Path,
) -> None:
    inputs = _inputs(tmp_path)
    corrupt = tmp_path / "corrupt.sqlite"
    corrupt.write_bytes(b"not sqlite")
    target = replace(inputs.targets[0], historical=(corrupt,))
    assert runner.plan_daily(replace(inputs, targets=(target,))).blocked == (
        "AAPL:ARCHIVE_BLOCKED",
    )
    SqliteRawStore(inputs.destination)
    assert runner.plan_daily(inputs).blocked == (
        "existing destination was not initialized by the daily runner",
    )


def test_success_stores_only_raw_and_keeps_credentials_out_of_report(
    tmp_path: Path,
) -> None:
    inputs = _inputs(tmp_path)
    result = _execute(
        runner.plan_daily(inputs),
        "run-1",
        ScriptedTransport([_response("AAPL")]),
    )
    assert result.results[0].work.identity == "UNVERIFIED_IDENTITY"
    assert "test-only-key" not in repr(result)
    assert "test-only-key" not in repr(runner.plan_daily(inputs))
    with sqlite3.connect(
        inputs.destination.as_uri() + "?mode=ro", uri=True
    ) as connection:
        tables = connection.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'table'"
        ).fetchall()
    assert {name for (name,) in tables} == {
        "raw_ingestion_runs",
        "raw_attempts",
        "raw_payloads",
    }


def _revision_archive(path: Path, response: HttpResponse) -> ArchivedRawRun:
    acquisition = Acquirer(ScriptedTransport([response]), clock=FakeClock())
    validated = validated_request(attempts=1)
    request = replace(validated.request, end_date=LAST)
    result = acquisition.acquire(replace(validated, request=request))
    capture_raw(result, SqliteRawStore(path))
    (run,) = read_raw_archive(path)
    return run


def _edit_response(
    response: HttpResponse, old: bytes, new: bytes
) -> HttpResponse:
    assert old in response.body
    return replace(response, body=response.body.replace(old, new))


@pytest.mark.parametrize(
    "kind",
    [
        runner.RevisionKind.IDENTICAL_BYTES,
        runner.RevisionKind.ENVELOPE_ONLY,
        runner.RevisionKind.OHLCV_CHANGED,
        runner.RevisionKind.TIMESTAMP_CHANGED,
    ],
)
def test_revision_comparison_is_exact_and_deterministic(
    tmp_path: Path, kind: runner.RevisionKind
) -> None:
    raw = _response("AAPL", (FIRST,))
    precise = _edit_response(raw, b'"c": 2', b'"c": 2.00000000000000000001')
    incoming = {
        runner.RevisionKind.IDENTICAL_BYTES: precise,
        runner.RevisionKind.ENVELOPE_ONLY: replace(
            precise, body=b" " + precise.body
        ),
        runner.RevisionKind.OHLCV_CHANGED: _edit_response(
            precise, b"00001", b"00002"
        ),
        runner.RevisionKind.TIMESTAMP_CHANGED: _edit_response(
            precise,
            str(_stamp(FIRST)).encode(),
            str(_stamp(FIRST) + 1000).encode(),
        ),
    }
    prior = _revision_archive(tmp_path / "prior.sqlite", precise)
    current = _revision_archive(tmp_path / "current.sqlite", incoming[kind])
    assert runner.compare_daily_revision(FIRST, (prior,), current) is kind


def test_older_value_reappears(tmp_path: Path) -> None:
    raw = _response("AAPL", (FIRST,))
    original = _revision_archive(tmp_path / "first.sqlite", raw)
    changed_response = _edit_response(raw, b'"c": 2', b'"c": 3')
    changed = _revision_archive(tmp_path / "second.sqlite", changed_response)
    repeated = _revision_archive(tmp_path / "third.sqlite", raw)
    result = runner.compare_daily_revision(
        FIRST, (original, changed), repeated
    )
    assert result is runner.RevisionKind.PRIOR_VALUE_REAPPEARED


def test_failed_refresh_preserves_previous_coverage(tmp_path: Path) -> None:
    paths = (tmp_path / "first.sqlite", tmp_path / "failed.sqlite")
    original = _revision_archive(paths[0], _response("AAPL", (FIRST,)))
    failed = _revision_archive(
        paths[1], json_response({"error": "denied"}, 403)
    )
    assert (
        runner.compare_daily_revision(FIRST, (original,), failed)
        is runner.RevisionKind.FAILED_CAPTURE
    )
    target = runner.DailyTarget(
        PriceScope("AAPL", "XNAS", FIRST, FIRST), _calendar(), paths
    )
    plan = runner.plan_daily(replace(_inputs(tmp_path), targets=(target,)))
    assert not plan.work and plan.coverage[0].highest_verified == FIRST


def test_daily_store_cannot_reassign_symbol_venue(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)
    _execute(
        runner.plan_daily(inputs),
        "run-1",
        ScriptedTransport([_response("AAPL")]),
    )
    target = replace(
        inputs.targets[0], scope=PriceScope("AAPL", "XNYS", FIRST, LAST)
    )
    plan = runner.plan_daily(replace(inputs, targets=(target,)))
    assert plan.blocked == (
        "destination evidence is outside the approved roster",
    )


def test_committed_receipt_resolves_interrupted_intent(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)
    _execute(
        runner.plan_daily(inputs),
        "run-1",
        ScriptedTransport([_response("AAPL")]),
    )
    state = inputs.destination.with_suffix(".sqlite.execution")
    state.write_bytes(b'["run-1", "daily-XNAS-1"]')
    plan = runner.plan_daily(inputs)
    assert not plan.work and plan.uncertain_attempt is None


def test_plan_splits_gaps_at_verified_sessions(tmp_path: Path) -> None:
    prior = tmp_path / "prior.sqlite"
    _revision_archive(prior, _response("AAPL", (MIDDLE,)))
    inputs = _inputs(tmp_path)
    target = replace(inputs.targets[0], historical=(prior,))
    plan = runner.plan_daily(replace(inputs, targets=(target,)))
    assert tuple(item.window.sessions for item in plan.work) == (
        (FIRST,),
        (LAST,),
    )


def test_truncated_response_retains_partial_bytes(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)
    response = replace(
        _response("AAPL"), body=b'{"partial":', body_complete=False
    )
    outcome = _execute(
        runner.plan_daily(inputs), "run-1", ScriptedTransport([response])
    )
    (run,) = read_raw_archive(inputs.destination)
    assert outcome.results[0].status == "FAILED" and run.batch is None
    capture = outcome.results[0].capture
    assert run.receipt.raw_payload_ids and capture is not None
    assert not capture.covered
    with sqlite3.connect(
        inputs.destination.as_uri() + "?mode=ro", uri=True
    ) as connection:
        assert connection.execute(
            "SELECT body, body_complete FROM raw_payloads"
        ).fetchone() == (response.body, 0)


def _december_inputs(path: Path, start: int, end: int) -> runner.DailyInputs:
    inputs = _inputs(path)
    approval = _december_calendar(path)
    first, last = date(2026, 12, start), date(2026, 12, end)
    target = runner.DailyTarget(
        PriceScope("AAPL", "XNAS", first, last), approval
    )
    policy = replace(
        POLICY,
        planning_time=datetime(2027, 1, 2, tzinfo=timezone.utc),
        last_ready=last,
        entitlement_start=first,
        entitlement_end=last,
    )
    return replace(inputs, targets=(target,), policy=policy)


def _december_calendar(path: Path) -> CalendarApproval:
    dates = "".join(f"2026-12-{day:02}\n" for day in DECEMBER_FIXTURE_DAYS)
    exceptions = (
        "session_date,status,regular_close_eastern\n"
        "2026-12-24,early_close,13:00\n2026-12-25,closed,\n"
    )
    sources = "source_url\nhttps://www.nasdaq.net/PublicPages/assets/MyMID/Trade_Calendar_2026.pdf\n"
    return CalendarApproval(
        "XNAS",
        "december-fixture",
        date(2026, 12, 1),
        date(2026, 12, 31),
        _write_artifact(path / "dates.txt", dates),
        _write_artifact(path / "exceptions.csv", exceptions),
        _write_artifact(path / "sources.tsv", sources),
    )


def _write_artifact(path: Path, content: str) -> CalendarArtifact:
    data = content.encode("ascii")
    path.write_bytes(data)
    return CalendarArtifact(path, sha256(data).hexdigest())


def _timestamp_response(*timestamps: tuple[int, int]) -> HttpResponse:
    return json_response(
        {
            "ticker": "AAPL",
            "adjusted": False,
            "status": "OK",
            "results": [
                _timestamped_bar(day, hour) for day, hour in timestamps
            ],
        }
    )


def _timestamped_bar(day: int, hour: int) -> dict[str, int]:
    eastern = ZoneInfo("America/New_York")
    instant = datetime.combine(date(2026, 12, day), time(hour), eastern)
    return {
        "t": int(instant.timestamp()) * 1000,
        "o": 1,
        "h": 2,
        "l": 1,
        "c": 2,
        "v": 10,
    }


@pytest.mark.parametrize(
    "session, source",
    [
        (1, (1, 0)),
        (4, (4, 0)),
        (7, (6, 21)),
        (8, (7, 21)),
        (11, (10, 21)),
        (24, (23, 21)),
    ],
)
def test_daily_runner_reconciles_documented_timestamp(
    tmp_path: Path,
    session: int,
    source: tuple[int, int],
) -> None:
    inputs = _december_inputs(tmp_path, session, session)
    response = _timestamp_response(source)
    result = _execute(
        runner.plan_daily(inputs), "december", ScriptedTransport([response])
    )
    (item,) = result.results
    assert item.status == "RECONCILED", item.capture
    assert item.work.identity == "UNVERIFIED_IDENTITY"
    assert item.capture and item.capture.covered == (date(2026, 12, session),)
    (run,) = read_raw_archive(inputs.destination)
    assert (
        run.batch is not None
        and run.batch.payloads[0].response.body == response.body
    )
    assert not runner.plan_daily(inputs).work


@pytest.mark.parametrize(
    "start, end, sources, failure",
    [
        (7, 7, ((7, 21),), "incomplete"),
        (7, 7, ((6, 22),), "SESSION_RECONCILIATION_FAILED"),
        (7, 7, ((7, 0),), "SESSION_RECONCILIATION_FAILED"),
        (11, 14, ((11, 21),), "SESSION_RECONCILIATION_FAILED"),
        (11, 14, ((12, 21),), "SESSION_RECONCILIATION_FAILED"),
        (24, 28, ((24, 21),), "SESSION_RECONCILIATION_FAILED"),
    ],
)
def test_daily_runner_rejects_bad_timestamp_or_session(
    tmp_path: Path,
    start: int,
    end: int,
    sources: tuple[tuple[int, int], ...],
    failure: str,
) -> None:
    inputs = _december_inputs(tmp_path, start, end)
    transport = ScriptedTransport([_timestamp_response(*sources)])
    report = _execute(runner.plan_daily(inputs), "december", transport)
    (item,) = report.results
    assert item.reason == failure and item.capture
    assert not item.capture.covered
    if sources == ((24, 21),):
        assert item.capture.unexpected == (date(2026, 12, 25),)


@pytest.mark.parametrize(
    "sources, duplicate, missing",
    [
        (((6, 21), (6, 21), (7, 21)), (7,), ()),
        (((7, 21),), (), (7,)),
    ],
)
def test_overnight_dates_preserve_duplicate_and_missing_evidence(
    tmp_path: Path,
    sources: tuple[tuple[int, int], ...],
    duplicate: tuple[int, ...],
    missing: tuple[int, ...],
) -> None:
    inputs = _december_inputs(tmp_path, 7, 8)
    transport = ScriptedTransport([_timestamp_response(*sources)])
    report = _execute(runner.plan_daily(inputs), "december", transport)
    (item,) = report.results
    assert item.reason == "SESSION_RECONCILIATION_FAILED"
    assert item.capture is not None
    assert item.capture.duplicates == tuple(
        date(2026, 12, day) for day in duplicate
    )
    assert item.capture.missing == tuple(
        date(2026, 12, day) for day in missing
    )


def _one_day_assignment() -> SecurityMaster:
    evidence = IdentityEvidence(
        "fixture", "aapl-day", "v1", "fixture-aapl", FIRST, FIRST
    )
    return SecurityMaster(
        "aapl-share",
        Provider.MASSIVE,
        "AAPL",
        "aapl-listing",
        evidence,
        "XNAS",
        "USD",
        FIRST,
        FIRST,
    )


def _execute_admission_capture(inputs: runner.DailyInputs) -> CaptureCoverage:
    plan = runner.plan_daily(inputs)
    result = _execute(
        plan, "daily-central", ScriptedTransport([_response("AAPL")])
    )
    assert result.http_attempts == 1 and not runner.plan_daily(inputs).work
    capture = result.results[0].capture
    assert capture is not None
    return capture


def _admission_args(
    inputs: runner.DailyInputs, run_id: str, request_id: str, database: Path
) -> tuple[runner.DailyTarget, Path, str, str, Path]:
    return inputs.targets[0], inputs.destination, run_id, request_id, database


def test_daily_capture_admission_replays_without_network(
    tmp_path: Path,
) -> None:
    inputs = _inputs(tmp_path)
    run = _execute_admission_capture(inputs).receipt
    database = tmp_path / "central.sqlite"
    store = SqliteCanonicalStore(database)
    args = _admission_args(inputs, run.run_id, run.request_id, database)
    assert runner.admit_daily_capture(*args, ()) is None
    assert len(read_raw_archive(database)) == 1
    assertions = (_one_day_assignment(),)
    receipt = runner.admit_daily_capture(*args, assertions)
    assert receipt is not None
    assert runner.admit_daily_capture(*args, assertions) == receipt
    (assessment_id,) = receipt.assessment_ids
    stored = store.read_assessment(assessment_id)
    assert stored.disposition.available_at is None
    assert stored.disposition.classification.value == "pit_unknown"
    assert len(read_raw_archive(database)) == 1


def test_daily_admission_rejects_capture_outside_approved_window(
    tmp_path: Path,
) -> None:
    inputs = _inputs(tmp_path)
    run = _execute_admission_capture(inputs).receipt
    database = tmp_path / "central.sqlite"
    SqliteCanonicalStore(database)
    target = replace(
        inputs.targets[0], scope=PriceScope("AAPL", "XNAS", MIDDLE, LAST)
    )
    with pytest.raises(
        runner.DailyExecutionError, match="outside approved price scope"
    ):
        runner.admit_daily_capture(
            target,
            inputs.destination,
            run.run_id,
            run.request_id,
            database,
            (),
        )
    assert read_raw_archive(database) == ()


def test_operational_daily_cohort_dry_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    operational._dry_run(tmp_path.resolve())
    records = [
        json.loads(line) for line in capsys.readouterr().out.splitlines()
    ]
    report = records[-1]
    assert report["mocked_attempts"] == report["central_raw_runs"] == 11
    assert report["missing_after"] == 0 and report["canonical"] == 1
    assert report["outcomes"] == ["RECONCILED"] * 11
    assert sum(row["identity_blocked"] for row in records[:-1]) == 20
    with sqlite3.connect(tmp_path / "canonical.sqlite") as connection:
        assert connection.execute("pragma integrity_check").fetchall() == [
            ("ok",)
        ]
        assert not connection.execute("pragma foreign_key_check").fetchall()


def test_operational_missed_sessions_have_individual_requests(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 14, 15, tzinfo=timezone.utc)
    inputs = operational._inputs(
        now,
        tmp_path.resolve() / "raw.sqlite",
        22,
        None,
        5,
        start=date(2026, 12, 10),
    )
    plan = runner.plan_daily(inputs)
    assert not plan.blocked and len(plan.work) == 22
    assert {item.window.sessions for item in plan.work} == {
        (date(2026, 12, 10),),
        (date(2026, 12, 11),),
    }
