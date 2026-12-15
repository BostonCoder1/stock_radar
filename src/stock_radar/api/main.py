"""Local, read-only data API and bounded Stock Radar experiment runner."""

from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from threading import Lock
from uuid import uuid4
from typing import cast

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from stock_radar.api.dependencies import (
    DATABASE,
    EVIDENCE_DIR,
    PROJECT_ROOT,
    database_counts,
    read_connection,
)
from stock_radar.api.schemas import (
    ExperimentSummary,
    HistoricalExecutionRequest,
    FundamentalRecord,
    PriceRecord,
    QualityReport,
    ResearchRunAccepted,
    ResearchRunRequest,
    RunRecord,
    RunMode,
    RunScenario,
    StockRecord,
)
from stock_radar.agents.harness.model import is_ollama_model, is_openai_model
from stock_radar.ingestion.persistence.financial_readback import (
    read_financial_facts,
)


app = FastAPI(title="Stock Radar API", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
    allow_methods=["GET", "POST", "PUT"],
    allow_headers=["Content-Type", "Authorization"],
)


@app.exception_handler(FileNotFoundError)
async def missing_database(
    request: object, error: FileNotFoundError
) -> JSONResponse:
    """Keep fixture runs available when private historical data is absent."""
    return JSONResponse(
        status_code=503,
        content={
            "detail": "Historical database unavailable; controlled experiments remain available."
        },
    )


_runs: dict[str, RunRecord] = {}
_runs_lock = Lock()
_TICKER_CIK = {"AAPL": "0000320193"}
_SCENARIOS = {
    "accept": "accept",
    "critic_inconclusive": "abstain",
    "critic_challenge": "challenge",
}
_POC_LABEL = "HISTORICAL OBSERVATIONS — SIMULATED AVAILABILITY"


def _poc_metadata(connection: sqlite3.Connection) -> dict[str, str]:
    try:
        rows = connection.execute(
            "SELECT key, value FROM poc_metadata"
        ).fetchall()
    except sqlite3.Error:
        return {}
    return {str(row[0]): str(row[1]) for row in rows}


@app.get("/v1/health")
def health() -> dict[str, object]:
    """Return API and configured local database availability."""
    try:
        counts = database_counts()
    except (OSError, ValueError, sqlite3.Error):
        return {"status": "degraded", "database": "unavailable"}
    return {"status": "ok", "database": "read_only", "counts": counts}


@app.get("/v1/stocks", response_model=list[StockRecord])
def stocks() -> list[StockRecord]:
    """List tickers with stored prices and their identity coverage."""
    with closing(read_connection()) as connection:
        poc = _poc_metadata(connection)
        if poc:
            rows = connection.execute(
                "SELECT p.ticker, coalesce(b.security_id,min(p.security_id)) AS security_id, b.issuer_cik AS issuer_cik, "
                "count(*) AS rows, min(p.session_date) AS first, max(p.session_date) AS last, "
                "sum(a.storage_id IS NOT NULL) AS eligible, "
                "CASE WHEN b.ticker IS NULL THEN group_concat(DISTINCT p.identity_status) "
                "ELSE 'provisional' END AS identity_status "
                "FROM stock_prices p LEFT JOIN poc_security_bindings b ON b.ticker=p.ticker "
                "LEFT JOIN poc_price_availability a ON a.storage_id=p.storage_id "
                "GROUP BY p.ticker ORDER BY p.ticker"
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT ticker, min(security_id) AS security_id, count(*) AS rows, "
                "min(session_date) AS first, max(session_date) AS last, "
                "sum(pit_status='pit_eligible') AS eligible, "
                "group_concat(DISTINCT identity_status) AS identity_status "
                "FROM stock_prices GROUP BY ticker ORDER BY ticker"
            ).fetchall()
    result = []
    for row in rows:
        cik = row["issuer_cik"] if poc else None
        cik = cik or _TICKER_CIK.get(row["ticker"])
        facts = read_financial_facts(DATABASE, cik) if cik else ()
        result.append(
            StockRecord(
                ticker=row["ticker"],
                security_id=row["security_id"],
                price_rows=row["rows"],
                first_session=row["first"],
                last_session=row["last"],
                pit_eligible_rows=row["eligible"] or 0,
                fundamental_rows=len(facts),
                identity_status=row["identity_status"],
                data_label=_POC_LABEL if poc else None,
            )
        )
    return result


def _poc_issuer(connection: sqlite3.Connection, ticker: str) -> str | None:
    try:
        row = connection.execute(
            "SELECT issuer_cik FROM poc_security_bindings WHERE ticker=?",
            (ticker,),
        ).fetchone()
    except sqlite3.Error:
        return None
    return str(row[0]) if row and row[0] else None


@app.get("/v1/stocks/{ticker}/prices")
def prices(
    ticker: str, limit: int = Query(default=500, ge=1, le=1000)
) -> dict[str, object]:
    """Return stored raw and canonical bars with identity and PIT state."""
    symbol = _ticker(ticker)
    with closing(read_connection()) as connection:
        poc = _poc_metadata(connection)
        if poc:
            rows = connection.execute(
                "SELECT p.ticker, p.session_date, p.open, p.high, p.low, p.close, p.volume, p.vwap, "
                "p.transaction_count, p.provider, CASE WHEN b.ticker IS NULL THEN p.identity_status ELSE 'provisional' END AS identity_status, "
                "coalesce(b.security_id,p.security_id) AS security_id, p.exchange_mic, p.currency, p.adjustment_status, "
                "p.source_timestamp_ms, p.source_record_key, p.source_revision_fingerprint, p.revision_id, p.raw_payload_id, "
                "p.record_index, p.retrieved_at, CASE WHEN a.storage_id IS NULL THEN p.pit_status ELSE 'simulated_pit_eligible' END AS pit_status, "
                "a.available_at, a.classification AS availability_classification, ? AS data_label "
                "FROM stock_prices p LEFT JOIN poc_security_bindings b ON b.ticker=p.ticker "
                "LEFT JOIN poc_price_availability a ON a.storage_id=p.storage_id WHERE p.ticker=? "
                "ORDER BY p.session_date DESC, p.retrieved_at DESC LIMIT ?",
                (_POC_LABEL, symbol, limit),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT ticker, session_date, open, high, low, close, volume, vwap, "
                "transaction_count, provider, identity_status, security_id, "
                "exchange_mic, currency, adjustment_status, source_timestamp_ms, "
                "source_record_key, source_revision_fingerprint, revision_id, "
                "raw_payload_id, record_index, retrieved_at, pit_status, available_at, "
                "NULL AS availability_classification, NULL AS data_label "
                "FROM stock_prices WHERE ticker=? "
                "ORDER BY session_date DESC, retrieved_at DESC LIMIT ?",
                (symbol, limit),
            ).fetchall()
    records = [
        PriceRecord(**dict(row)).model_dump(mode="json")
        for row in reversed(rows)
    ]
    return {
        "ticker": symbol,
        "source": "stock_prices",
        "records": records,
        "data_mode": "historical_poc" if poc else "descriptive_only",
        "data_label": _POC_LABEL if poc else None,
        "limitations": (
            [
                "Provisional identity and simulated post-close availability are assumptions, not verified evidence.",
                "POC eligibility is descriptive and cannot authorize certified historical decisions.",
                "Prices are unadjusted. Same-session revisions are ordered by retrieval time.",
            ]
            if poc
            else [
                "Unresolved rows are descriptive only; certified readers require canonical identity and PIT evidence.",
                "Prices are unadjusted. Same-session revisions are ordered by retrieval time.",
            ]
        ),
    }


@app.get("/v1/stocks/{ticker}/fundamentals")
def fundamentals(ticker: str) -> dict[str, object]:
    """Read source-linked financial facts only for the verified AAPL issuer path."""
    symbol = _ticker(ticker)
    with closing(read_connection()) as connection:
        poc = _poc_metadata(connection)
        cik = _poc_issuer(connection, symbol) if poc else None
    cik = cik or _TICKER_CIK.get(symbol)
    if cik is None:
        return {
            "ticker": symbol,
            "status": "unavailable",
            "reason": "No supported issuer-to-security financial join is stored for this ticker.",
        }
    if poc:
        with closing(read_connection()) as connection:
            rows = connection.execute(
                "SELECT f.canonical_metric, f.concept, f.value, f.unit, f.fiscal_year, "
                "f.fiscal_period, f.period_kind, f.period_start, f.period_end, f.filing_date, "
                "f.accession_number, f.revision_id, f.pit_status, a.available_at, a.accepted_at, "
                "a.valid_from, a.valid_to, a.classification "
                "FROM financial_facts f LEFT JOIN poc_financial_availability a "
                "ON a.observation_id=f.observation_id WHERE f.issuer_cik=? "
                "ORDER BY f.period_end DESC, f.concept, f.accession_number",
                (cik,),
            ).fetchall()
        records = [
            FundamentalRecord(
                metric=row["canonical_metric"] or row["concept"],
                value=row["value"],
                unit=row["unit"],
                fiscal_year=row["fiscal_year"],
                fiscal_period=row["fiscal_period"],
                period_kind=row["period_kind"],
                period_start=row["period_start"],
                period_end=row["period_end"],
                filing_date=row["filing_date"],
                accession_number=row["accession_number"],
                revision_id=row["revision_id"],
                pit_status=(
                    "simulated_pit_eligible"
                    if row["available_at"]
                    else row["pit_status"]
                ),
                available_at=row["available_at"],
                accepted_at=row["accepted_at"],
                valid_from=row["valid_from"],
                valid_to=row["valid_to"],
                availability_classification=row["classification"],
                data_label=_POC_LABEL,
            ).model_dump(mode="json")
            for row in rows
        ]
    else:
        financial_rows = read_financial_facts(DATABASE, cik)
        records = [
            FundamentalRecord(
                metric=row.canonical_metric or row.concept,
                value=str(row.value),
                unit=row.unit,
                fiscal_year=row.fiscal_year,
                fiscal_period=row.fiscal_period,
                period_kind=row.period_kind,
                period_start=row.period_start,
                period_end=row.period_end,
                filing_date=row.filing_date,
                accession_number=row.accession_number,
                revision_id=row.revision_id,
                pit_status=row.pit_status,
                available_at=row.available_at,
            ).model_dump(mode="json")
            for row in financial_rows
        ]
    return {
        "ticker": symbol,
        "issuer_cik": cik,
        "status": "historical_poc" if poc else "descriptive_only",
        "records": records,
        "data_label": _POC_LABEL if poc else None,
        "limitations": (
            [
                "SEC acceptance is used as an availability proxy; public dissemination is not independently verified.",
                "Derived validity intervals are POC assumptions and are not certified PIT assessments.",
            ]
            if poc
            else [
                "Facts retain PIT_UNKNOWN and null availability; no as-of eligibility is inferred."
            ]
        ),
    }


@app.get("/v1/stocks/{ticker}/fundamentals/as-of")
def fundamentals_as_of(
    ticker: str, decision_timestamp: datetime
) -> dict[str, object]:
    """Select POC financial periods available by an explicit UTC cutoff."""
    symbol = _ticker(ticker)
    if decision_timestamp.tzinfo is None:
        raise HTTPException(
            status_code=422, detail="Timezone-aware cutoff required"
        )
    cutoff = decision_timestamp.astimezone(timezone.utc).isoformat()
    with closing(read_connection()) as connection:
        if not _poc_metadata(connection):
            raise HTTPException(
                status_code=409,
                detail="POC availability policy is not configured",
            )
        cik = _poc_issuer(connection, symbol)
        if cik is None:
            return _empty_as_of(
                symbol,
                cutoff,
                "No issuer mapping is configured for this ticker.",
            )
        history, latest = _select_poc_facts(connection, cik, cutoff)
    return {
        "ticker": symbol,
        "issuer_cik": cik,
        "decision_timestamp": cutoff,
        "data_label": _POC_LABEL,
        "availability_policy": "sec_acceptance_proxy",
        "period_history": history,
        "latest_by_metric_and_basis": latest,
        "status": "available" if latest else "unavailable",
        "reason": (
            None
            if latest
            else "No linked fact has simulated availability at or before the cutoff."
        ),
    }


def _empty_as_of(ticker: str, cutoff: str, reason: str) -> dict[str, object]:
    return {
        "ticker": ticker,
        "decision_timestamp": cutoff,
        "data_label": _POC_LABEL,
        "period_history": [],
        "latest_by_metric_and_basis": [],
        "status": "unavailable",
        "reason": reason,
    }


def _select_poc_facts(
    connection: sqlite3.Connection, cik: str, cutoff: str
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    rows = connection.execute(
        _POC_ASOF_SQL, (cik, cutoff, cutoff, cutoff)
    ).fetchall()
    history = [_fact_row(row) for row in rows]
    latest = [row for row in history if row.pop("_latest_rank") == 1]
    for row in history:
        row.pop("_latest_rank", None)
    return history, latest


def _fact_row(row: sqlite3.Row) -> dict[str, object]:
    return {key: row[key] for key in row.keys()}


_POC_ASOF_SQL = """
WITH eligible AS (
 SELECT f.observation_id, f.canonical_metric, f.concept,
        coalesce(f.canonical_metric, f.concept) AS metric, f.taxonomy,
        f.value, f.unit, f.period_kind, f.period_type, f.fiscal_year,
        f.fiscal_period, f.period_start, f.period_end, f.filing_date,
        f.accession_number, f.revision_id, a.accepted_at, a.available_at,
        a.valid_from, a.valid_to,
        a.classification AS availability_classification,
        row_number() OVER (
          PARTITION BY f.issuer_cik, f.taxonomy, f.concept, f.unit,
            f.period_kind, f.period_type, f.fiscal_year, f.fiscal_period,
            f.period_start, f.period_end
          ORDER BY a.valid_from DESC, f.revision_id DESC
        ) AS revision_rank
 FROM financial_facts f JOIN poc_financial_availability a
   ON a.observation_id=f.observation_id
 WHERE f.issuer_cik=? AND a.available_at IS NOT NULL
   AND a.available_at<=? AND a.valid_from<=?
   AND (a.valid_to IS NULL OR ?<a.valid_to)
), periods AS (
 SELECT * FROM eligible WHERE revision_rank=1
), snapshots AS (
 SELECT periods.*,
   row_number() OVER (
     PARTITION BY coalesce(canonical_metric, concept), taxonomy, unit,
       period_kind, period_type
     ORDER BY period_end DESC, period_start DESC, valid_from DESC
   ) AS _latest_rank
 FROM periods
)
SELECT * FROM snapshots ORDER BY period_end DESC, concept
"""


@app.get("/v1/stocks/{ticker}/technical")
def technical(ticker: str) -> dict[str, object]:
    """Describe returns across observed dates without claiming calendar coverage."""
    symbol = _ticker(ticker)
    with closing(read_connection()) as connection:
        poc = _poc_metadata(connection)
        canonical_dates = connection.execute(
            "SELECT count(DISTINCT session_date) FROM stock_prices "
            "WHERE ticker=? AND observation_id IS NOT NULL",
            (symbol,),
        ).fetchone()[0]
        closes = [
            float(row[0])
            for row in connection.execute(
                "SELECT close FROM (SELECT session_date, close, row_number() OVER "
                "(PARTITION BY session_date ORDER BY retrieved_at DESC, storage_id DESC) AS rank "
                "FROM stock_prices WHERE ticker=?) WHERE rank=1 ORDER BY session_date",
                (symbol,),
            )
        ]
    if len(closes) < 21:
        return {
            "ticker": symbol,
            "status": "insufficient_history",
            "canonical_sessions": canonical_dates,
            "observed_dates": len(closes),
            "five_session_return": None,
            "twenty_session_return": None,
            "reason": "At least 21 canonical sessions are required for five- and twenty-session returns.",
            "data_mode": "historical_poc" if poc else "descriptive_only",
            "data_label": _POC_LABEL if poc else None,
            "limitations": [
                "Returns require 6 or 21 stored observation dates.",
                "No certified exchange-session completeness is asserted.",
                "The series is unadjusted and descriptive, not certified agent evidence.",
            ],
        }
    return {
        "ticker": symbol,
        "status": "historical_poc" if poc else "descriptive_only",
        "canonical_sessions": canonical_dates,
        "observed_dates": len(closes),
        "five_observation_return": closes[-1] / closes[-6] - 1,
        "twenty_observation_return": closes[-1] / closes[-21] - 1,
        "five_session_return": closes[-1] / closes[-6] - 1,
        "twenty_session_return": closes[-1] / closes[-21] - 1,
        "data_mode": "historical_poc" if poc else "descriptive_only",
        "data_label": _POC_LABEL if poc else None,
        "limitations": [
            "Returns are computed over stored observation dates, not a certified session calendar.",
            "The latest retrieved revision is selected per date.",
            "The series is unadjusted and descriptive, not certified agent evidence.",
        ],
    }


@app.get("/v1/data-quality", response_model=QualityReport)
def data_quality() -> QualityReport:
    """Summarize global stored counts and known temporal limitations."""
    counts = database_counts()
    with closing(read_connection()) as connection:
        poc = _poc_metadata(connection)
        stored, canonical, unresolved, eligible, unknown = connection.execute(
            "SELECT count(*), sum(observation_id IS NOT NULL), "
            "sum(identity_status='unresolved'), "
            "sum(pit_status='pit_eligible'), sum(pit_status='pit_unknown') "
            "FROM stock_prices"
        ).fetchone()
        simulated = (
            connection.execute(
                "SELECT count(*) FROM poc_price_availability"
            ).fetchone()[0]
            if poc
            else 0
        )
    return QualityReport(
        database_status="poc_read_only" if poc else "read_only",
        raw_payload_count=counts["raw_payloads"],
        stored_price_count=stored or 0,
        canonical_price_count=canonical or 0,
        unresolved_price_count=unresolved or 0,
        filing_count=counts["sec_filings"],
        financial_fact_count=counts["financial_facts"],
        pit_eligible_price_count=eligible or 0,
        pit_unknown_price_count=unknown or 0,
        data_mode="historical_poc" if poc else "descriptive_only",
        data_label=_POC_LABEL if poc else None,
        simulated_pit_eligible_price_count=simulated,
        limitations=[
            "Historical identity and publication availability remain unverified where evidence is absent.",
            "Simulated availability is research-only and cannot authorize certified historical decisions.",
            "Issuer-to-security joins are provided only where a configured issuer mapping exists.",
        ],
    )


@app.get("/v1/poc/assumptions")
def poc_assumptions() -> dict[str, object]:
    """Expose the explicit assumptions that govern the operational POC copy."""
    with closing(read_connection()) as connection:
        metadata = _poc_metadata(connection)
    if not metadata:
        raise HTTPException(
            status_code=404, detail="POC database is not configured"
        )
    return {
        "label": metadata.get("label", _POC_LABEL),
        "assumptions": metadata,
    }


@app.get("/v1/experiments", response_model=list[ExperimentSummary])
def experiments() -> list[ExperimentSummary]:
    """List available recorded experiment artifacts without modifying them."""
    files = sorted(EVIDENCE_DIR.glob("*_*.json"))
    return [
        ExperimentSummary.model_validate(_artifact_summary(path))
        for path in files
        if path.name not in {"accept_comparison.json"}
    ]


@app.get("/v1/experiments/{artifact_id}")
def experiment(artifact_id: str) -> dict[str, object]:
    """Read one allowlisted experiment artifact by its local filename stem."""
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", artifact_id):
        raise HTTPException(
            status_code=400, detail="Invalid artifact identifier"
        )
    path = EVIDENCE_DIR / f"{artifact_id}.json"
    if not path.is_file() or path.parent != EVIDENCE_DIR:
        raise HTTPException(
            status_code=404, detail="Experiment artifact not found"
        )
    return cast(dict[str, object], json.loads(path.read_text()))


@app.post(
    "/v1/research/runs", response_model=ResearchRunAccepted, status_code=202
)
def create_run(
    request: ResearchRunRequest, background: BackgroundTasks
) -> ResearchRunAccepted:
    """Start one bounded existing CLI execution using a trusted local scenario."""
    if request.decision_policy.value == "research-v1" and (
        request.experiment.value not in {"E3", "E4"}
        or request.scenario is RunScenario.CRITIC_INCONCLUSIVE
    ):
        raise HTTPException(
            status_code=422,
            detail="Research decision policy supports E3/E4 acceptance and E4 challenge",
        )
    if request.ticker != "AAPL":
        raise HTTPException(
            status_code=422,
            detail="Available controlled scenarios target AAPL only",
        )
    if (
        request.scenario is not RunScenario.ACCEPT
        and request.experiment.value != "E4"
    ):
        raise HTTPException(
            status_code=422,
            detail="Critic scenarios are available only for E4",
        )
    if (
        request.experiment.value == "E1"
        and request.mode is not RunMode.FIXTURE
    ):
        raise HTTPException(
            status_code=422,
            detail="E1 is deterministic and does not use a model",
        )
    if request.mode is RunMode.OPENAI and not os.environ.get("OPENAI_API_KEY"):
        raise HTTPException(
            status_code=409,
            detail="OPENAI_API_KEY is not configured on the backend",
        )
    if request.mode is not RunMode.FIXTURE and not request.model:
        raise HTTPException(
            status_code=422,
            detail="Select a pinned model identifier for model execution",
        )
    if request.mode is RunMode.OPENAI and not is_openai_model(
        request.model or ""
    ):
        raise HTTPException(
            status_code=422, detail="Use a supported GPT model identifier"
        )
    if request.mode is RunMode.OLLAMA and not is_ollama_model(
        request.model or ""
    ):
        raise HTTPException(
            status_code=422,
            detail="Use an Ollama model tag such as llama3.1:8b",
        )
    run_id = uuid4().hex
    record = RunRecord(
        run_id=run_id,
        status="queued",
        ticker=request.ticker,
        experiment=request.experiment,
        mode=request.mode,
        scenario=request.scenario,
        model=request.model,
        decision_policy=request.decision_policy,
        submitted_at=datetime.now(timezone.utc),
    )
    with _runs_lock:
        for existing in _runs.values():
            if _is_duplicate(existing, request):
                return ResearchRunAccepted(
                    run_id=existing.run_id,
                    status=existing.status,
                    mode=existing.mode,
                    scenario=existing.scenario,
                    experiment=existing.experiment,
                )
        _runs[run_id] = record
    background.add_task(_execute_run, run_id, request)
    return ResearchRunAccepted(
        run_id=run_id,
        status="queued",
        mode=request.mode,
        scenario=request.scenario,
        experiment=request.experiment,
    )


@app.get("/v1/research/runs/{run_id}", response_model=RunRecord)
def get_run(run_id: str) -> RunRecord:
    """Poll the actual status and result of a backend experiment execution."""
    with _runs_lock:
        result = _runs.get(run_id)
    if result is None:
        raise HTTPException(
            status_code=404, detail="Run not found in this server process"
        )
    return result


@app.get("/v1/research/runs/{run_id}/findings")
def get_findings(run_id: str) -> dict[str, object]:
    """Return actual specialist handoffs and Critic audit when completed."""
    record = _run_record(run_id)
    result = record.result or {}
    executions = result.get("executions", [])
    rows = executions if isinstance(executions, list) else []
    return {
        "run_id": run_id,
        "status": record.status,
        "findings": [
            row.get("handoffs", row.get("finding"))
            for row in rows
            if isinstance(row, dict)
        ],
        "critic": [
            row.get("revision")
            for row in rows
            if isinstance(row, dict) and row.get("revision") is not None
        ],
    }


@app.get("/v1/research/runs/{run_id}/decision")
def get_decision(run_id: str) -> dict[str, object]:
    """Return the frozen validated decision, risk assessment, and gate."""
    record = _run_record(run_id)
    executions = (record.result or {}).get("executions", [])
    rows = executions if isinstance(executions, list) else []
    decision = (
        rows[0].get("decision") if rows and isinstance(rows[0], dict) else None
    )
    return {"run_id": run_id, "status": record.status, "decision": decision}


@app.get("/v1/history")
def history() -> list[RunRecord]:
    """Return process-local executions newest first."""
    with _runs_lock:
        return sorted(
            _runs.values(), key=lambda row: row.submitted_at, reverse=True
        )


def _execute_run(run_id: str, request: ResearchRunRequest) -> None:
    with _runs_lock:
        _runs[run_id] = _runs[run_id].model_copy(update={"status": "running"})
    command = [
        sys.executable,
        "-m",
        "stock_radar",
        request.experiment.value,
        "--scenario",
        f"stock_radar_scenario:{_SCENARIOS[request.scenario.value]}",
        "--mode",
        request.mode.value,
        "--timeout-ms",
        "60000",
        "--max-output-tokens",
        "1024",
        "--audit",
    ]
    if request.decision_policy.value == "research-v1":
        command[2] = "stock_radar.pipelines.decision_policy"
        command[command.index("--scenario") + 1] = (
            "policy_scenarios:challenge"
            if request.scenario is RunScenario.CRITIC_CHALLENGE
            else "policy_scenarios:strong_both"
        )
        command.extend(["--policy", "research-v1"])
    if request.model:
        command.extend(["--model", request.model])
    environment = os.environ.copy()
    source = PROJECT_ROOT / "src"
    fixtures = PROJECT_ROOT / "tests/agents"
    environment["PYTHONPATH"] = os.pathsep.join((str(source), str(fixtures)))
    try:
        completed = subprocess.run(
            command,
            cwd=PROJECT_ROOT,
            env=environment,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        result = json.loads(completed.stdout) if completed.stdout else None
        failure = (
            None
            if completed.returncode in (0, 1) and result
            else _safe_error(completed.stderr)
        )
        status = (
            str(result.get("status", "incomplete")) if result else "failed"
        )
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as error:
        result, failure, status = None, type(error).__name__, "failed"
    with _runs_lock:
        _runs[run_id] = _runs[run_id].model_copy(
            update={"status": status, "result": result, "error": failure}
        )


def _safe_error(stderr: str) -> str:
    return stderr.strip()[-1000:] or "Execution failed without a diagnostic"


def _is_duplicate(record: RunRecord, request: ResearchRunRequest) -> bool:
    return (
        record.status in {"queued", "running"}
        and (record.ticker, record.experiment, record.mode, record.scenario)
        == (request.ticker, request.experiment, request.mode, request.scenario)
        and record.decision_policy == request.decision_policy
        and record.model == request.model
    )


def _run_record(run_id: str) -> RunRecord:
    with _runs_lock:
        result = _runs.get(run_id)
    if result is None:
        raise HTTPException(
            status_code=404, detail="Run not found in this server process"
        )
    return result


def _ticker(value: str) -> str:
    symbol = value.upper()
    if not re.fullmatch(r"[A-Z]{1,5}", symbol):
        raise HTTPException(status_code=400, detail="Invalid ticker")
    return symbol


def _artifact_summary(path: Path) -> dict[str, object]:
    try:
        artifact = json.loads(path.read_text())
        execution = artifact.get("execution", artifact)
        rows = execution.get("executions", [])
        scores = execution.get("scores", [])
        summaries = [score.get("summary", {}) for score in scores]
        revisions = [
            row.get("revision", {}).get("audit", {}).get("revision_count")
            for row in rows
        ]
        return {
            "id": path.stem,
            "status": execution.get("status", "recorded"),
            "scenario": execution.get("scenario"),
            "arms": [row.get("decision", {}).get("arm") for row in rows],
            "actions": [
                row.get("decision", {}).get("explanation", {}).get("action")
                for row in rows
            ],
            "risks": [
                row.get("decision", {}).get("risk", {}).get("status")
                for row in rows
            ],
            "gates": [
                row.get("decision", {}).get("gate", {}).get("status")
                for row in rows
            ],
            "coverage": [
                summary.get("coverage_rate") for summary in summaries
            ],
            "returns": [
                summary.get("cumulative_return") for summary in summaries
            ],
            "critic_revisions": revisions,
        }
    except (OSError, ValueError, TypeError):
        return {"id": path.stem, "status": "unreadable"}


@app.get("/v1/research/history/{ticker}")
def historical_research_inputs(
    ticker: str, decision_timestamp: datetime, allow_assumed: bool = False
) -> dict[str, object]:
    """Explicit research-policy evidence; never authorizes a certified decision."""
    from stock_radar.ingestion.persistence.research_calculations import (
        research_inputs,
    )

    symbol = _ticker(ticker)
    if decision_timestamp.tzinfo is None:
        raise HTTPException(
            status_code=422, detail="Timezone-aware cutoff required"
        )
    if not DATABASE.is_file():
        raise HTTPException(
            status_code=503, detail="Historical research database unavailable"
        )
    try:
        return research_inputs(
            DATABASE, symbol, decision_timestamp, allow_assumed=allow_assumed
        )
    except sqlite3.OperationalError as error:
        raise HTTPException(
            status_code=409,
            detail="Research metadata must be reconciled before readback",
        ) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.post("/v1/research/historical-runs")
def execute_historical_research(
    request: "HistoricalExecutionRequest",
) -> dict[str, object]:
    """Run labeled research on original SQLite; controlled fixtures stay separate."""
    from decimal import Decimal
    from stock_radar.agents.evaluation.historical import execute_historical
    from stock_radar.agents.evaluation.historical_contracts import (
        HistoricalRequest,
    )
    from stock_radar.agents.harness.contracts import Experiment
    from stock_radar.ingestion.policy.research_eligibility import (
        HistoricalPolicy,
    )

    if not DATABASE.is_file():
        raise HTTPException(
            status_code=503, detail="Original historical database unavailable"
        )
    try:
        selected = HistoricalRequest(
            request.ticker,
            request.decision_timestamp,
            Experiment(request.architecture.value),
            HistoricalPolicy(request.eligibility_policy),
            quantity=request.quantity,
            capital=Decimal(request.capital),
            horizon=request.horizon,
            mode=request.mode,
            model=request.model,
        )
        return execute_historical(DATABASE, selected)
    except sqlite3.OperationalError as error:
        raise HTTPException(
            status_code=409,
            detail="Reconciled historical research metadata is unavailable",
        ) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error

# Optional, isolated paper trading. No existing research or experiment route changes.
from stock_radar.trading.api import create_router as _trading_router

app.include_router(_trading_router())
