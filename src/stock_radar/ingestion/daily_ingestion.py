"""Command-line entry point for the bounded daily ingestion services."""

from argparse import ArgumentParser, Namespace
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

import stock_radar.ingestion.daily_price_runner as daily
from stock_radar.ingestion.contracts.http_requests import HttpRequest
from stock_radar.ingestion.contracts.http_responses import HttpResponse
from stock_radar.ingestion.contracts.provider_config import ProviderConfig
from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.contracts.raw_capture import RawCaptureError
from stock_radar.ingestion.contracts.security_master import (
    IdentityEvidence,
    SecurityMaster,
)
from stock_radar.ingestion.normalization.sec.admission import (
    SecAdmissionProof,
    normalize_archived_sec_row,
)
from stock_radar.ingestion.persistence.decoding import decode_observation
from stock_radar.ingestion.persistence.sqlite_store import SqliteCanonicalStore
from stock_radar.ingestion.price_session_coverage import (
    CalendarApproval,
    CalendarArtifact,
    CaptureCoverage,
    PlanningPolicy,
    MASSIVE_OVERNIGHT_FIRST_TRADE_DATE,
    MASSIVE_OVERNIGHT_START,
    PriceScope,
    PricePlan,
    load_sessions,
)
from stock_radar.ingestion.raw_capture.sqlite_store import (
    SqliteRawStore,
    read_raw_archive,
    read_sec_inventory_archive,
)
from stock_radar.ingestion.raw_capture.sec_admission import (
    SecAdmissionSelection,
)
from stock_radar.ingestion.sec_evidence_plan import (
    FilingRegime,
    SecTarget,
    SecEvidencePlan,
    SecEvidencePolicy,
    plan_sec_issuer_evidence,
)

from stock_radar.ingestion.sec_issuer_resolution import (
    SecMappingArchive,
    approved_sec_mapping,
    resolve_sec_issuer,
)
from stock_radar.ingestion.ticker_selection import (
    TickerSelection,
    normalize_tickers,
    resolve_tickers,
)

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = ROOT / ".validation-evidence"
DATABASE = ROOT / "data/stock_radar.sqlite"
RAW = EVIDENCE / "aapl-december-2026-canary.sqlite"
EASTERN = ZoneInfo("America/New_York")
START, END = date(2026, 12, 1), date(2026, 12, 31)
ROSTER = {
    "XNAS": "AAPL AMZN COST MSFT",
    "XNYS": "CAT JPM NEE PG UNH XOM",
    "ARCX": "SPY",
}
ISSUERS = dict(
    zip(
        "AAPL AMZN CAT COST JPM MSFT NEE PG UNH".split(),
        "0000320193 0001018724 0000018230 0000909832 0000019617 0000789019 0000753308 0000080424 0000731766".split(),
        strict=True,
    )
)
CALENDAR_FILES = {
    "regular-sessions-v1.txt": "60de6b17b471d14f751f2ffaa951c3b2a6e0d0b6c00f518383985e114f3d8845",
    "exceptions-v1.csv": "29bf286f7f6f2b06c7e4902d5e92fb1df9306aef1bb99ed96acc186f639da719",
    "sources.tsv": "cef741c3747ddf975443ff15b4c8cb7b46e67d908a54819b1719ed4e3e1ac9ad",
}


def _calendar(mic: str) -> CalendarApproval:
    folder = EVIDENCE / "december-2026-calendars-v1"
    return CalendarApproval(
        mic,
        "december-2026-v1",
        START,
        END,
        *(
            CalendarArtifact(folder / name, sha)
            for name, sha in CALENDAR_FILES.items()
        ),
    )


_SESSIONS_HASH = (
    "66e4415743da675048c1d71e4ef8c463e010e44f85c3286a0d6ae6caa6393656"
)


def _historical_calendar(mic: str) -> CalendarApproval:
    folder, prefix, sources, exceptions = _calendar_artifacts(mic)
    return CalendarApproval(
        mic,
        "historical-v1",
        date(2025, 12, 1),
        date(2026, 11, 30),
        CalendarArtifact(folder / f"{prefix}-sessions-v1.txt", _SESSIONS_HASH),
        CalendarArtifact(folder / f"{prefix}-exceptions-v1.csv", exceptions),
        CalendarArtifact(folder / "sources.tsv", sources),
    )


def _calendar_artifacts(mic: str) -> tuple[Path, str, str, str]:
    if mic == "XNAS":
        folder = EVIDENCE / "aapl-basic-one-year-v1"
        prefix = "xnas-one-year"
        sources = (
            "148a527918d4b72d6ce5abd54dcf34ca154c29e491f01ae4c36bea9dc947e7c9"
        )
        exceptions = (
            "ba43f69b5380e6c2e8291ee270f43a20dc9e7dd96f4da1c58c841c7143f42a7e"
        )
    else:
        folder = EVIDENCE / "nyse-one-year-calendars-v1"
        prefix = mic.lower()
        sources = (
            "d6efb1ac54add4aeaf15566c261f50020ddddd2e24e18db595b39148e6b5cab6"
        )
        exceptions = (
            "1adff36332c397a07bc206ec75a558acc2f9417bbfa9cc06f457a64f828085b3"
        )
    return folder, prefix, sources, exceptions


def _inputs(
    now: datetime,
    raw: Path,
    budget: int,
    ready_through: date | None,
    rate: int,
    *,
    start: date = START,
) -> daily.DailyInputs:
    local_day = now.astimezone(EASTERN).date()
    if not START <= local_day <= END + timedelta(days=1):
        raise ValueError("a current approved exchange calendar is required")
    policy_day = min(END, local_day - timedelta(days=1))
    last_ready = min(policy_day, ready_through or policy_day)
    targets = tuple(
        daily.DailyTarget(
            PriceScope(symbol, mic, start, min(local_day, END)), _calendar(mic)
        )
        for mic, symbols in ROSTER.items()
        for symbol in symbols.split()
    )
    policy = PlanningPolicy(now, last_ready, START, END, budget, budget)
    return daily.DailyInputs(targets, policy, raw, rate, single_session=True)


def _emit(value: object) -> None:
    print(json.dumps(value, sort_keys=True, default=str), flush=True)


def _manifest(plan: daily.DailyPlan) -> dict[str, object]:
    urls = [
        f"https://api.massive.com/v2/aggs/ticker/{w.window.symbol}/range/1/day/"
        f"{w.window.start}/{w.window.end}?adjusted=false&sort=asc&limit=5000"
        for w in plan.work
    ]
    manifest = dict(
        urls=urls,
        rate=plan.inputs.account_rate,
        approved_through=str(plan.inputs.policy.last_ready),
        uncertain=plan.uncertain_attempt,
        destination=str(plan.inputs.destination),
    )
    if plan.inputs.shared_selection:
        manifest.update(_selection_manifest(plan.inputs))
    return manifest


def _selection_manifest(inputs: daily.DailyInputs) -> dict[str, object]:
    return dict(
        selection=[
            (
                t.scope.symbol,
                t.scope.mic,
                str(t.scope.start),
                str(t.scope.through),
            )
            for t in inputs.targets
        ],
        provider=Provider.MASSIVE.value,
        scope=Scope.MARKET_PRICES.value,
        single_session=inputs.single_session,
        attempt_budget=inputs.policy.request_budget,
        page_budget=inputs.policy.page_budget,
    )


def _fingerprint(plan: daily.DailyPlan) -> str:
    return sha256(
        json.dumps(_manifest(plan), sort_keys=True).encode()
    ).hexdigest()


def _canonical_rows(database: Path, kind: str) -> tuple[str, ...]:
    with closing(
        sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        return tuple(
            row[0]
            for row in db.execute(
                "SELECT observation_json FROM canonical_observations "
                "JOIN canonical_revisions USING (revision_id) WHERE record_type = ?",
                (kind,),
            )
        )


def _assertions(database: Path) -> tuple[SecurityMaster, ...]:
    from stock_radar.ingestion.validation_runner import _read_manifest

    records = (
        decode_observation(row)[0]
        for row in _canonical_rows(database, "security_master")
    )
    historical = EVIDENCE / "aapl-2026-01-16/AAPL-2026-01-16.identity.json"
    _, approved = _read_manifest(historical)
    return (
        *approved,
        *(row for row in records if isinstance(row, SecurityMaster)),
    )


def _price_status(plan: daily.DailyPlan, database: Path) -> None:
    admitted = {
        (r["source_symbol"], r["trading_date"])
        for data in _canonical_rows(database, "price_bar")
        for r in (json.loads(data)["candidate"],)
    }
    for target, view in _target_views(plan):
        _emit(_symbol_status(target, view, admitted, plan.inputs.policy))


def _target_views(
    plan: daily.DailyPlan,
) -> tuple[tuple[daily.DailyTarget, PricePlan], ...]:
    targets = sorted(plan.inputs.targets, key=lambda t: t.scope.symbol)
    return tuple(zip(targets, plan.coverage, strict=True))


def _symbol_status(
    target: daily.DailyTarget,
    view: PricePlan,
    admitted: set[tuple[str, str]],
    policy: PlanningPolicy,
) -> dict[str, object]:
    symbol = target.scope.symbol
    present = _present_sessions(target.scope, view)
    return dict(
        symbol=symbol,
        raw_present=present,
        raw_missing=view.missing,
        not_ready=view.deferred,
        raw_failed=[
            (c.receipt.request_id, c.issue or c.receipt.error_code)
            for c in view.captures
            if c.issue
        ],
        canonical_admitted=[
            day for day in present if (symbol, day) in admitted
        ],
        raw_only=[day for day in present if (symbol, day) not in admitted],
        latest_eligible=_latest_session(target, policy),
    )


def _present_sessions(scope: PriceScope, view: PricePlan) -> list[str]:
    return sorted(
        {
            day.isoformat()
            for capture in view.captures
            for day in capture.covered
            if scope.start <= day <= scope.through
        }
    )


def _latest_session(
    target: daily.DailyTarget, policy: PlanningPolicy
) -> date | None:
    return max(
        (
            s.day
            for s in load_sessions(target.calendar)
            if target.scope.start
            <= s.day
            <= min(target.scope.through, policy.last_ready)
            and s.closed_by(policy.planning_time)
        ),
        default=None,
    )


def _sec_archives() -> tuple[Path, ...]:
    return (
        *sorted(EVIDENCE.glob("sec*.sqlite")),
        EVIDENCE / "sec-aapl-g7l0vvp1/raw.sqlite",
    )


def _sec_plan(now: datetime) -> None:
    for symbol, cik in ISSUERS.items():
        start = _sec_start(cik)
        policy = SecEvidencePolicy(
            start,
            now.astimezone(EASTERN).date(),
            now,
            timedelta(days=1),
            timedelta(days=30),
        )
        plan = plan_sec_issuer_evidence(cik, policy, _sec_archives())
        _emit(_sec_status(symbol, cik, plan))


def _sec_start(cik: str) -> date:
    return date(2025, 10, 31) if cik == ISSUERS["AAPL"] else date(2024, 12, 1)


def _sec_status(
    symbol: str, cik: str, plan: SecEvidencePlan
) -> dict[str, object]:
    return dict(
        sec=symbol,
        status=plan.status,
        discovery=[
            dict(reason=d.reason, url=_sec_url(cik, d.scope.value))
            for d in plan.discovery
        ],
        missing_documents=[d.url for d in plan.missing_documents],
        unresolved_accessions=plan.unresolved_accessions,
        history_pages=[p.url for p in plan.pending_history],
    )


def _sec_url(cik: str, scope: str) -> str:
    folder = "submissions" if scope == "filings" else "api/xbrl/companyfacts"
    return f"https://data.sec.gov/{folder}/CIK{cik}.json"


def _replay(
    plan: daily.DailyPlan,
    database: Path,
    assertions: tuple[SecurityMaster, ...],
) -> None:
    _reject_conflicting_captures(plan)
    for target, view in _target_views(plan):
        for capture in view.captures:
            if not capture.covered or capture.missing:
                continue
            _replay_capture(
                target,
                capture,
                database,
                assertions,
                bounded_slice=plan.inputs.shared_selection,
            )


def _reject_conflicting_captures(plan: daily.DailyPlan) -> None:
    for _, view in _target_views(plan):
        by_day: dict[date, list[CaptureCoverage]] = {}
        for capture in view.captures:
            for day in capture.covered:
                by_day.setdefault(day, []).append(capture)
        for day, captures in by_day.items():
            if len(captures) > 1:
                _require_consistent_captures(day, captures)


def _require_consistent_captures(
    day: date, captures: list[CaptureCoverage]
) -> None:
    runs = tuple(
        next(r for r in read_raw_archive(c.archive) if r.receipt == c.receipt)
        for c in captures
    )
    kinds = (
        daily.compare_daily_revision(day, runs[:index], run)
        for index, run in enumerate(runs[1:], start=1)
    )
    if any(
        kind
        not in (
            daily.RevisionKind.IDENTICAL_BYTES,
            daily.RevisionKind.ENVELOPE_ONLY,
        )
        for kind in kinds
    ):
        raise daily.DailyExecutionError(
            f"conflicting archived price observations for {day}"
        )


def _replay_capture(
    target: daily.DailyTarget,
    capture: CaptureCoverage,
    database: Path,
    assertions: tuple[SecurityMaster, ...],
    *,
    bounded_slice: bool = False,
) -> None:
    receipt = daily.admit_daily_capture(
        target,
        capture.archive,
        capture.receipt.run_id,
        capture.receipt.request_id,
        database,
        assertions,
        bounded_slice=bounded_slice,
    )
    persisted = len(receipt.assessment_ids) if receipt else 0
    quarantined = receipt.quarantine_count if receipt else 0
    _emit(
        dict(
            replay=target.scope.symbol,
            dates=capture.covered,
            canonical=persisted,
            quarantined=quarantined,
            identity_blocked=len(capture.covered) - persisted - quarantined,
        )
    )


def _sec_replay(
    selection_path: Path,
    database: Path,
    archives: tuple[Path, ...],
    allowed_ciks: frozenset[str] | None = None,
) -> None:
    fields = json.loads(selection_path.read_text())
    if fields["cik"] not in (
        ISSUERS.values() if allowed_ciks is None else allowed_ciks
    ):
        raise ValueError("SEC selection outside approved issuer cohort")
    fields["start"] = date.fromisoformat(fields["start"])
    fields["end"] = date.fromisoformat(fields["end"])
    if fields["end"] < date(2026, 12, 9) or fields["start"] > _sec_start(
        fields["cik"]
    ):
        raise ValueError("SEC selection would narrow the approved cutoff")
    if fields.get("fact_branch"):
        fields["fact_branch"] = tuple(fields["fact_branch"])
    _commit_sec_selection(SecAdmissionSelection(**fields), database, archives)


def _commit_sec_selection(
    selection: SecAdmissionSelection,
    database: Path,
    archives: tuple[Path, ...],
) -> None:
    with daily._execution_lock(database):
        row = normalize_archived_sec_row(selection, archives or (database,))
        if archives:
            _import_sec_proof(database, row.proof, archives)
        store = SqliteCanonicalStore(database)
        receipt = store.commit_archived_sec(
            "sec-daily-" + row.proof.fingerprint, row.proof
        )
        for key in receipt.assessment_ids:
            if store.read_assessment(key).sec_admission != row.proof:
                raise ValueError("SEC proof readback differs")
        _emit(
            dict(
                sec_replay=selection.accession,
                admitted=len(receipt.assessment_ids),
                quarantined=receipt.quarantine_count,
            )
        )


def _import_sec_proof(
    database: Path, proof: SecAdmissionProof, archives: tuple[Path, ...]
) -> None:
    evidence = json.loads(proof.evidence_json)
    remaining = {
        item["payload_id"]
        for item in (evidence["source"], *evidence["filing_inventory"])
    }
    raw = SqliteRawStore(database)
    for archive in archives:
        for entry in read_sec_inventory_archive(archive):
            matched = remaining.intersection(entry.run.receipt.raw_payload_ids)
            if matched:
                receipt = entry.run.receipt
                raw.import_verified_run(
                    archive, receipt.run_id, receipt.request_id
                )
                remaining -= matched
    if remaining:
        raise daily.DailyExecutionError("SEC proof source imports incomplete")


def _execute(plan: daily.DailyPlan, args: Namespace) -> daily.DailyResult:
    if (
        not args.ready_through
        or not args.run_id
        or not args.approve
        or args.approve != _fingerprint(plan)
    ):
        raise ValueError(
            "execution requires explicit readiness, run ID and exact manifest digest"
        )
    config = ProviderConfig(
        Provider.MASSIVE,
        plan.inputs.account_rate,
        api_key=os.environ.get("MASSIVE_API_KEY"),
        max_attempts=1,
    )
    return daily.execute_daily(
        plan,
        daily.ExecutionApproval(plan, args.run_id, args.acknowledge_uncertain),
        config,
    )


class _FixtureTransport:
    def send(self, request: HttpRequest, timeout: float) -> HttpResponse:
        symbol = request.page.identifier
        day = date.fromisoformat(
            request.page.url.split("?")[0].rsplit("/", 1)[1]
        )
        t = _fixture_timestamp(day)
        body = dict(
            ticker=symbol,
            adjusted=False,
            status="OK",
            resultsCount=1,
            results=[
                dict(t=int(t.timestamp()) * 1000, o=10, h=12, l=9, c=11, v=100)
            ],
        )
        return HttpResponse(
            200,
            (("Content-Type", "application/json"),),
            json.dumps(body).encode(),
        )


def _fixture_timestamp(day: date) -> datetime:
    if day < MASSIVE_OVERNIGHT_FIRST_TRADE_DATE:
        return datetime.combine(day, time.min, EASTERN)
    return datetime.combine(
        day - timedelta(days=1), MASSIVE_OVERNIGHT_START, EASTERN
    )


def _dry_run(path: Path) -> None:
    day = date(2026, 12, 10)
    now = datetime(2026, 12, 11, 6, tzinfo=timezone.utc)
    inputs = _dry_inputs(path, day, now)
    plan = daily.plan_daily(inputs)
    config = ProviderConfig(
        Provider.MASSIVE, 5, api_key="fixture", max_attempts=1
    )
    result = daily.execute_daily(
        plan,
        daily.ExecutionApproval(plan, "dry-run"),
        config,
        transport_factory=_FixtureTransport,
        clock=_FixtureClock(now),
    )
    _dry_replay(path, inputs, result, day)


def _dry_inputs(path: Path, day: date, now: datetime) -> daily.DailyInputs:
    """Build a one-session synthetic demo, never historical calendar proof."""
    folder = path / "synthetic-calendar"
    folder.mkdir(parents=True, exist_ok=True)

    def artifact(name: str, body: str) -> CalendarArtifact:
        file = folder / name
        file.write_text(body, encoding="utf-8")
        return CalendarArtifact(file, sha256(file.read_bytes()).hexdigest())

    dates = artifact("sessions.txt", f"{day}\n")
    exceptions = artifact(
        "exceptions.csv", "session_date,status,regular_close_eastern\n"
    )
    targets: list[daily.DailyTarget] = []
    for mic, symbols in ROSTER.items():
        host = "www.nasdaqtrader.com" if mic == "XNAS" else "www.nyse.com"
        sources = artifact(
            f"{mic}-sources.tsv",
            "source_url\tclassification\n"
            f"https://{host}/SYNTHETIC_OFFLINE_FIXTURE\tsynthetic_not_verified\n",
        )
        calendar = CalendarApproval(
            mic, "synthetic-offline-v1", day, day, dates, exceptions, sources
        )
        targets.extend(
            daily.DailyTarget(PriceScope(symbol, mic, day, day), calendar)
            for symbol in symbols.split()
        )
    policy = PlanningPolicy(now, day, day, day, 11, 11)
    return daily.DailyInputs(
        tuple(targets), policy, path / "raw.sqlite", 5, single_session=True
    )


def _dry_replay(
    path: Path, inputs: daily.DailyInputs, result: daily.DailyResult, day: date
) -> None:
    database = path / "canonical.sqlite"
    SqliteCanonicalStore(database)
    assertion = _fixture_assignment(day)
    replay = daily.plan_daily(inputs)
    _replay(replay, database, (assertion,))
    _replay(replay, database, (assertion,))
    _emit(
        dict(
            label="SYNTHETIC_OFFLINE_INGESTION_DEMO",
            mocked_attempts=result.http_attempts,
            missing_after=len(replay.work),
            outcomes=[r.status for r in result.results],
            canonical=len(_canonical_rows(database, "price_bar")),
            central_raw_runs=len(read_raw_archive(database)),
        )
    )


def _fixture_assignment(day: date) -> SecurityMaster:
    ev = IdentityEvidence("fixture", "fixture-aapl", "v1", "fixture", day, day)
    return SecurityMaster(
        "fixture-aapl",
        Provider.MASSIVE,
        "AAPL",
        "fixture-aapl",
        ev,
        "XNAS",
        "USD",
        day,
        day,
    )


class _FixtureClock:
    def __init__(self, now: datetime) -> None:
        self.instant = now
        self.seconds = 0.0

    def monotonic(self) -> float:
        return self.seconds

    def now(self) -> datetime:
        return self.instant + timedelta(seconds=self.seconds)

    def sleep(self, seconds: float) -> None:
        self.seconds += seconds


def _parser() -> ArgumentParser:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument(
        "mode", choices=("plan", "replay", "execute", "dry-run")
    )
    _add_selection_options(parser)
    parser.add_argument("--ready-through", type=date.fromisoformat)
    parser.add_argument("--budget", type=int, default=11)
    parser.add_argument("--rate", type=int, choices=range(1, 6), default=5)
    parser.add_argument("--run-id")
    parser.add_argument("--approve")
    parser.add_argument("--acknowledge-uncertain")
    parser.add_argument(
        "--sec-selection", type=Path, action="append", default=[]
    )
    parser.add_argument(
        "--sec-archive", type=Path, action="append", default=[]
    )
    return parser


def _add_selection_options(parser: ArgumentParser) -> None:
    parser.add_argument("--ticker", nargs="+")
    parser.add_argument("--ticker-file", type=Path)
    parser.add_argument("--historical", action="store_true")
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument("--end", type=date.fromisoformat)
    parser.add_argument("--venue", choices=tuple(ROSTER))
    parser.add_argument(
        "--reference-archive", type=Path, action="append", default=[]
    )
    parser.add_argument(
        "--price-archive", type=Path, action="append", default=[]
    )


def _operate(args: Namespace, now: datetime) -> int:
    if args.ticker or args.ticker_file is not None:
        return _operate_selected(args, now)
    if _has_selection_options(args):
        raise ValueError(
            "ticker selection required for explicit scope options"
        )
    return _operate_cohort(args, now)


def _operate_cohort(args: Namespace, now: datetime) -> int:
    plan = daily.plan_daily(
        _inputs(now, RAW, args.budget, args.ready_through, args.rate)
    )
    _report_plan(plan)
    if plan.blocked:
        return 2
    if args.mode == "plan":
        _price_status(plan, DATABASE)
        _sec_plan(now)
        return 0
    if args.mode == "execute":
        return _execute_and_replay(plan, args)
    _replay(plan, DATABASE, _assertions(DATABASE))
    for selection in args.sec_selection:
        _sec_replay(selection, DATABASE, tuple(args.sec_archive))
    return 0


def _has_selection_options(args: Namespace) -> bool:
    return any(
        (
            args.historical,
            args.start,
            args.end,
            args.venue,
            args.reference_archive,
            args.price_archive,
        )
    )


def _selected_inputs(
    args: Namespace,
    now: datetime,
) -> tuple[daily.DailyInputs, tuple[TickerSelection, ...]]:
    local_day = now.astimezone(EASTERN).date()
    start, end = _selected_bounds(args, local_day)
    selected = _resolve_selection(args, min(end, local_day))
    targets = tuple(_selected_target(item, start, end) for item in selected)
    ready = min(local_day - timedelta(days=1), args.ready_through or end, end)
    policy = PlanningPolicy(now, ready, start, end, args.budget, args.budget)
    raw = EVIDENCE / "ticker-driven-prices.sqlite"
    return (
        daily.DailyInputs(
            targets,
            policy,
            raw,
            args.rate,
            not args.historical,
            _reusable_prices(args.price_archive),
            True,
        ),
        selected,
    )


def _resolve_selection(
    args: Namespace, through: date
) -> tuple[TickerSelection, ...]:
    paths = (*EVIDENCE.glob("*reference*.sqlite"), *args.reference_archive)
    roster = {
        symbol: mic
        for mic, group in ROSTER.items()
        for symbol in group.split()
    }
    selected = resolve_tickers(
        normalize_tickers(args.ticker or [], args.ticker_file),
        roster,
        paths,
        through,
        args.venue,
    )
    for item in selected:
        if item.status == "REFERENCE_CONFLICT_RAW_ONLY":
            raise ValueError(
                f"{item.symbol}: conflicting reference identities"
            )
    return selected


def _selected_bounds(args: Namespace, local_day: date) -> tuple[date, date]:
    if args.historical:
        if args.start is None or args.end is None:
            raise ValueError("historical planning requires both dates")
        if args.end >= local_day:
            raise ValueError(
                "historical end must precede the current Eastern date"
            )
        return args.start, args.end
    if args.start or args.end:
        raise ValueError("explicit dates require historical mode")
    if not START <= local_day <= END + timedelta(days=1):
        raise ValueError("a current approved exchange calendar is required")
    return START, min(END, local_day)


def _selected_target(
    item: TickerSelection, start: date, end: date
) -> daily.DailyTarget:
    cal = (
        _historical_calendar(item.mic) if end < START else _calendar(item.mic)
    )
    return daily.DailyTarget(
        PriceScope(item.symbol, item.mic, start, end), cal
    )


def _reusable_prices(extra: list[Path]) -> tuple[Path, ...]:
    paths = (
        RAW,
        EVIDENCE / "aapl-one-year-raw-only-v1/raw.sqlite",
        *EVIDENCE.glob("one-year-cohort-raw-v1/*/raw.sqlite"),
        *EVIDENCE.glob("*-acceptance-history.sqlite"),
        *EVIDENCE.glob("*-acceptance-daily.sqlite"),
    )
    return tuple(
        sorted(
            {p.resolve() for p in paths if p.is_file()}
            | {p.resolve() for p in extra}
        )
    )


def _operate_selected(args: Namespace, now: datetime) -> int:
    inputs, selected = _selected_inputs(args, now)
    plan = daily.plan_daily(inputs)
    _report_plan(plan)
    if plan.blocked:
        return 2
    _reject_conflicting_captures(plan)
    issuers = _selected_sec_plan(selected, inputs.policy, args)
    if args.mode == "plan":
        _price_status(plan, DATABASE)
        return 0
    if args.mode == "execute":
        return _execute_and_replay(plan, args, selected)
    _replay(plan, DATABASE, _usable_assertions(selected))
    for selection in args.sec_selection:
        _sec_replay(selection, DATABASE, tuple(args.sec_archive), issuers)
    return 0


def _usable_assertions(
    selected: tuple[TickerSelection, ...]
) -> tuple[SecurityMaster, ...]:
    conflicts = {
        x.symbol for x in selected if x.status == "REFERENCE_CONFLICT_RAW_ONLY"
    }
    return tuple(
        a for a in _assertions(DATABASE) if a.source_symbol not in conflicts
    )


def _selected_sec_plan(
    selected: tuple[TickerSelection, ...],
    policy: PlanningPolicy,
    args: Namespace,
) -> frozenset[str]:
    archives = (
        *_sec_archives(),
        *EVIDENCE.glob("*-acceptance-sec.sqlite"),
        *args.sec_archive,
    )
    issuers = set()
    for item in selected:
        cik, reason = _selected_cik(item, policy.planning_time)
        _report_ticker_identity(item, reason)
        if cik is not None:
            _plan_selected_issuer(
                item.symbol, cik, policy, archives, args.historical
            )
            issuers.add(cik)
    return frozenset(issuers)


def _report_ticker_identity(item: TickerSelection, reason: str) -> None:
    _emit(
        dict(
            ticker=item.symbol,
            identity=item.status,
            mic=item.mic,
            reference_payloads=item.reference_payloads,
            sec_identity=reason,
        )
    )


def _plan_selected_issuer(
    symbol: str,
    cik: str,
    policy: PlanningPolicy,
    archives: tuple[Path, ...],
    historical: bool,
) -> None:
    end = policy.entitlement_end if historical else policy.last_ready
    if end < policy.entitlement_start:
        return
    sec_policy = SecEvidencePolicy(
        policy.entitlement_start,
        end,
        policy.planning_time,
        timedelta(days=1),
        timedelta(days=30),
    )
    plan = plan_sec_issuer_evidence(cik, sec_policy, archives)
    _emit(_sec_status(symbol, cik, plan))


def _selected_cik(
    item: TickerSelection, now: datetime
) -> tuple[str | None, str]:
    if item.symbol == "SPY" or item.security_type == "ETF":
        return None, "FUND_PERIODIC_FORMS_OUT_OF_SCOPE"
    if item.symbol == "XOM" or item.status == "REFERENCE_CONFLICT_RAW_ONLY":
        return None, "ISSUER_TRANSITION_UNRESOLVED"
    if item.symbol not in ISSUERS and item.security_type != "CS":
        return None, "VERIFIED_EQUITY_REFERENCE_REQUIRED"
    target = SecTarget(item.symbol, FilingRegime.CORPORATE_PERIODIC)
    issuer = resolve_sec_issuer(
        target,
        (_selection_mapping(),),
        as_of=now,
        max_age=timedelta(days=30),
        verified_equity=item.security_type == "CS",
    )
    expected = item.cik or ISSUERS.get(item.symbol)
    if issuer.cik and expected and issuer.cik != expected:
        return None, "CONFLICTING_CIKS"
    return issuer.cik, issuer.status


def _selection_mapping() -> SecMappingArchive:
    return approved_sec_mapping(EVIDENCE)


def _report_plan(plan: daily.DailyPlan) -> None:
    _emit(
        dict(
            manifest=_manifest(plan),
            approval=_fingerprint(plan),
            blocked=plan.blocked,
            deferred=len(plan.budget_deferred),
        )
    )


def _execute_and_replay(
    plan: daily.DailyPlan,
    args: Namespace,
    selected: tuple[TickerSelection, ...] = (),
) -> int:
    _reject_conflicting_captures(plan)
    assertions = _usable_assertions(selected)
    result = _execute(plan, args)
    _report_execution(result)
    refreshed = daily.plan_daily(plan.inputs)
    if refreshed.blocked:
        raise daily.DailyExecutionError("post-acquisition plan blocked")
    _replay(refreshed, DATABASE, assertions)
    if not selected:
        _sec_plan(plan.inputs.policy.planning_time)
    return int(any(r.status == "FAILED" for r in result.results))


def _report_execution(result: daily.DailyResult) -> None:
    outcomes = [
        (
            r.work.window.symbol,
            r.work.window.start,
            r.status,
            r.reason,
            r.http_status,
        )
        for r in result.results
    ]
    _emit(dict(http_attempts=result.http_attempts, outcomes=outcomes))


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.mode == "dry-run":
            with TemporaryDirectory(prefix="stock-radar-dry-run-") as path:
                _dry_run(Path(path).resolve())
            return 0
        return _operate(args, datetime.now(timezone.utc))
    except (
        ValueError,
        OSError,
        KeyError,
        TypeError,
        RawCaptureError,
        sqlite3.Error,
        daily.DailyExecutionError,
    ) as error:
        _emit(dict(status="BLOCKED", reason=str(error)))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
