"""Public synthetic fixtures test the research path; real executions are separate."""

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone, time
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

import pytest

from stock_radar.agents.evaluation.historical import (
    execute_historical,
    HistoricalOutcomeReader,
)
from stock_radar.agents.evaluation.historical_contracts import (
    HistoricalRequest,
)
from stock_radar.agents.harness.contracts import Experiment
from stock_radar.agents.tools.historical import HistoricalResearchGateway
from stock_radar.ingestion.persistence.price_relational import _CREATE
from stock_radar.ingestion.persistence.research_preparation import reconcile
from stock_radar.ingestion.policy.research_timing import HOLIDAYS
from stock_radar.ingestion.policy.research_eligibility import (
    HistoricalPolicy,
    ResearchEvidenceError,
)

CUTOFF = datetime(2026, 12, 7, 21, 30, tzinfo=timezone.utc)


@pytest.fixture
def historical_db(tmp_path: Path) -> Path:
    path = tmp_path / "history.sqlite"
    days = [date(2026, 11, 1) + timedelta(days=i) for i in range(61)]
    days = [
        day
        for day in days
        if day.weekday() < 5 and day.isoformat() not in HOLIDAYS
    ]
    bars = [
        dict(
            o=100 + i,
            h=102 + i,
            l=99 + i,
            c=101 + i,
            v=1000000,
            t=int(datetime.combine(day, time(5), timezone.utc).timestamp())
            * 1000,
        )
        for i, day in enumerate(days)
    ]
    facts = [
        {
            "start": "2024-01-01",
            "end": "2024-12-31",
            "val": 2,
            "accn": "old",
            "filed": "2025-11-01",
            "form": "10-K",
        },
        {
            "start": "2024-01-01",
            "end": "2024-12-31",
            "val": 3,
            "accn": "amended",
            "filed": "2025-12-04",
            "form": "10-K/A",
        },
    ]
    body = json.dumps(
        {
            "ticker": "AAPL",
            "share_class_figi": "TESTFIGI",
            "cik": "0000320193",
            "primary_exchange": "XNAS",
            "type": "CS",
            "name": "Synthetic unit-test company",
            "results": bars,
            "facts": {
                "us-gaap": {
                    "EarningsPerShareDiluted": {"units": {"USD/shares": facts}}
                }
            },
        }
    ).encode()
    with sqlite3.connect(path) as c:
        c.execute(
            "CREATE TABLE canonical_observations(observation_id TEXT PRIMARY KEY)"
        )
        c.execute(
            "CREATE TABLE canonical_revisions(revision_id TEXT PRIMARY KEY)"
        )
        c.execute(
            "CREATE TABLE raw_payloads(raw_payload_id TEXT PRIMARY KEY,sha256 TEXT,body BLOB)"
        )
        c.execute(
            "INSERT INTO raw_payloads VALUES (?,?,?)",
            ("raw", sha256(body).hexdigest(), body),
        )
        c.execute(_CREATE)
        for i, (day, bar) in enumerate(zip(days, bars, strict=True)):
            c.execute(
                "INSERT INTO stock_prices(storage_id,ticker,session_date,open,high,low,close,volume,raw_payload_id,identity_status,adjustment_status,provider,source_timestamp_ms,source_record_key,source_revision_fingerprint,record_index,retrieved_at,pit_status) VALUES (?,?,?,?,?,?,?,?,?,'unresolved','unadjusted','massive',?,?,?,?,?,'pit_unknown')",
                (
                    str(i),
                    "AAPL",
                    day.isoformat(),
                    str(bar["o"]),
                    str(bar["h"]),
                    str(bar["l"]),
                    str(bar["c"]),
                    bar["v"],
                    "raw",
                    bar["t"],
                    str(i),
                    str(i),
                    i,
                    "2027-01-05T00:00:00+00:00",
                ),
            )
        c.execute(
            "CREATE TABLE sec_filings(observation_id TEXT PRIMARY KEY,issuer_cik TEXT,accession_number TEXT,filing_date TEXT,pit_status TEXT,available_at TEXT,raw_payload_id TEXT)"
        )
        c.execute(
            "INSERT INTO sec_filings VALUES ('filing','0000320193','old','2025-11-01','pit_unknown',NULL,'raw')"
        )
        c.execute(
            "CREATE TABLE financial_facts(observation_id TEXT PRIMARY KEY,issuer_cik TEXT,accession_number TEXT,filing_date TEXT,pit_status TEXT,available_at TEXT,raw_payload_id TEXT,taxonomy TEXT,concept TEXT,unit TEXT,period_kind TEXT,period_type TEXT,period_start TEXT,period_end TEXT,revision_id TEXT,value TEXT)"
        )
        for row in facts:
            c.execute(
                "INSERT INTO financial_facts VALUES (?,'0000320193',?,?,'pit_unknown',NULL,'raw','us-gaap','EarningsPerShareDiluted','USD/shares','duration','annual','2024-01-01','2024-12-31',?,?)",
                (
                    row["accn"],
                    row["accn"],
                    row["filed"],
                    row["accn"],
                    str(row["val"]),
                ),
            )
    reconcile(path)
    return path


def request(**kwargs) -> HistoricalRequest:
    return HistoricalRequest("AAPL", CUTOFF, **kwargs)


@pytest.mark.parametrize("architecture", list(Experiment))
def test_real_path_uses_selected_inputs_and_preserves_freeze_boundary(
    historical_db: Path, architecture: Experiment
) -> None:
    result = execute_historical(
        historical_db, request(architecture=architecture)
    )
    assert result["status"] == "complete"
    assert result["label"] == "HISTORICAL_RESEARCH_ASSUMED_PIT"
    assert result["certified"] is False
    assert result["decision"]["action"] == (
        "HOLD" if architecture is Experiment.E4 else "BUY"
    )
    assert result["evaluation"]["status"] == "SCORED"
    assert result["evaluation"]["entry"]["timestamp"] > CUTOFF.isoformat()
    assert (
        result["evaluation"]["decision_digest"] == result["decision"]["digest"]
    )
    assert result["evaluation"]["market_return"] != "0.088"
    events = [row["stage"] for row in result["audit"]["events"]]
    assert events.index("final_validation_and_freeze") < events.index(
        "independent_outcome_evaluation"
    )
    if architecture is Experiment.E2:
        assert len(result["audit"]["model_calls"]) == 1
    if architecture is Experiment.E3:
        assert result["critic"]["eligible"] is False
    if architecture is Experiment.E4:
        assert result["critic"]["revision_count"] == 1


def test_unknown_future_missing_and_unresolved_observations_are_excluded(
    historical_db: Path,
) -> None:
    with sqlite3.connect(historical_db) as c:
        c.execute(
            "UPDATE stock_prices SET research_pit_status='PIT_UNKNOWN' WHERE storage_id='0'"
        )
        c.execute(
            "UPDATE stock_prices SET research_available_at=NULL WHERE storage_id='1'"
        )
        c.execute(
            "UPDATE stock_prices SET research_identity_status='IDENTITY_UNKNOWN' WHERE storage_id='2'"
        )
        c.execute(
            "UPDATE stock_prices SET research_available_at='2027-01-01T14:30:00+00:00' WHERE storage_id='3'"
        )
        c.execute(
            "UPDATE financial_facts SET research_available_at='2027-01-01T14:30:00+00:00' WHERE observation_id='amended'"
        )
    gateway = HistoricalResearchGateway(
        historical_db, "AAPL", CUTOFF, HistoricalPolicy.RESEARCH
    )
    bundle = gateway.load()
    assert not {"0", "1", "2", "3"} & {
        row["storage_id"] for row in bundle.snapshot["prices"]
    }
    assert bundle.snapshot["financial_facts"] == []
    assert all(
        row["research_available_at"] <= CUTOFF.isoformat()
        for row in bundle.snapshot["prices"]
    )
    with pytest.raises(PermissionError):
        gateway.read("outcomes")


def test_strict_mode_cannot_certify_a_research_annotation(
    historical_db: Path,
) -> None:
    with sqlite3.connect(historical_db) as c:
        c.execute("UPDATE stock_prices SET research_pit_status='PIT_VERIFIED'")
    result = execute_historical(
        historical_db, request(policy=HistoricalPolicy.STRICT)
    )
    assert result["decision"]["action"] == "ABSTAIN"
    assert result["decision"]["reason"] == "no_eligible_historical_prices"
    assert result["audit"]["model_calls"] == []
    assert result["evaluation"]["status"] == "ABSTAINED"


def test_conflicting_financial_revisions_fail_closed(
    historical_db: Path,
) -> None:
    with sqlite3.connect(historical_db) as c:
        c.execute("UPDATE financial_facts SET research_valid_to=NULL")
    result = execute_historical(historical_db, request())
    assert result["status"] == "failed"
    assert result["decision"]["action"] == "ABSTAIN"
    assert result["decision"]["reason"] == "conflicting_financial_revisions"


def test_conflicting_price_revisions_fail_closed(historical_db: Path) -> None:
    with sqlite3.connect(historical_db) as c:
        columns = [
            row[1] for row in c.execute("PRAGMA table_info(stock_prices)")
        ]
        c.row_factory = sqlite3.Row
        row = dict(
            c.execute(
                "SELECT * FROM stock_prices WHERE storage_id='0'"
            ).fetchone()
        )
        row.update(
            storage_id="conflict",
            close="100",
            source_revision_fingerprint="different",
        )
        c.execute(
            "INSERT INTO stock_prices VALUES ("
            + ",".join("?" for _ in columns)
            + ")",
            tuple(row[key] for key in columns),
        )
    result = execute_historical(historical_db, request())
    assert result["decision"]["reason"] == "conflicting_price_revisions"


def test_cash_exposure_risk_cannot_be_overridden_by_interpretation(
    historical_db: Path,
) -> None:
    result = execute_historical(historical_db, request(quantity=100000))
    assert result["risk"]["status"] == "veto"
    assert "single_position" in result["risk"]["violations"]
    assert result["decision"]["action"] == "ABSTAIN"
    assert result["decision"]["quantity"] == 0
    assert result["critic"]["eligible"] is False


def test_missing_fundamentals_and_forward_window_are_distinct(
    historical_db: Path,
) -> None:
    missing_outcome = execute_historical(
        historical_db,
        replace(
            request(architecture=Experiment.E3),
            cutoff=datetime(2026, 12, 30, 21, 30, tzinfo=timezone.utc),
        ),
    )
    assert missing_outcome["decision"]["action"] == "BUY"
    assert missing_outcome["evaluation"]["status"] == "MISSING_FORWARD_WINDOW"
    with sqlite3.connect(historical_db) as c:
        c.execute("DELETE FROM financial_facts")
    missing_facts = execute_historical(historical_db, request())
    assert (
        missing_facts["decision"]["reason"] == "missing_eligible_fundamentals"
    )
    assert missing_facts["evaluation"]["status"] == "ABSTAINED"


def test_invalid_model_responses_fail_without_fabricated_claims(
    historical_db: Path,
) -> None:
    class InvalidModel:
        def generate(self, model_request, timeout_ms):
            return '{"role":"fundamental","choice":"SUPPORT","claim_ids":["invented"],"reason":"uncertain"}'

    result = execute_historical(historical_db, request(), model=InvalidModel())
    assert result["status"] == "failed"
    assert result["decision"]["action"] == "ABSTAIN"
    assert result["decision"]["reason"] == "model_failure_or_invalid_response"


def test_evaluator_rejects_unfrozen_and_changed_decisions(
    historical_db: Path,
) -> None:
    from stock_radar.agents.evaluation.historical_workflow import (
        run_historical_decision,
    )

    req = request(architecture=Experiment.E3)
    gateway = HistoricalResearchGateway(
        historical_db, req.ticker, req.cutoff, req.policy
    )
    frozen = run_historical_decision(gateway, req)
    evaluator = HistoricalOutcomeReader(historical_db)
    with pytest.raises(TypeError):
        evaluator.evaluate({"action": "BUY"})
    with pytest.raises(ValueError, match="digest"):
        evaluator.evaluate(replace(frozen, quantity=999))
    result = evaluator.evaluate(frozen)
    buy = Decimal(result["entry"]["raw_open"]) * (1 + req.slippage)
    sell = Decimal(result["exit"]["raw_close"]) * (1 - req.slippage)
    assert (
        Decimal(result["net_return"])
        == ((sell - buy) * req.quantity - 2 * req.fee) / req.capital
    )


def test_future_observations_change_scores_but_never_decision_inputs(
    historical_db: Path,
) -> None:
    selected = request(architecture=Experiment.E3)
    first = execute_historical(historical_db, selected)
    with sqlite3.connect(historical_db) as c:
        raw = json.loads(
            c.execute(
                "SELECT body FROM raw_payloads WHERE raw_payload_id='raw'"
            ).fetchone()[0]
        )
        for identity, index, close, high in c.execute(
            "SELECT storage_id,record_index,close,high FROM stock_prices WHERE session_date>'2026-12-07'"
        ).fetchall():
            changed_close = str(Decimal(close) * 2)
            changed_high = str(Decimal(high) * 2)
            c.execute(
                "UPDATE stock_prices SET close=?,high=? WHERE storage_id=?",
                (changed_close, changed_high, identity),
            )
            raw["results"][index]["c"] = float(changed_close)
            raw["results"][index]["h"] = float(changed_high)
        body = json.dumps(raw).encode()
        c.execute(
            "UPDATE raw_payloads SET body=?,sha256=? WHERE raw_payload_id='raw'",
            (body, sha256(body).hexdigest()),
        )
    second = execute_historical(historical_db, selected)
    assert second["decision"]["digest"] == first["decision"]["digest"]
    assert (
        second["evaluation"]["market_return"]
        != first["evaluation"]["market_return"]
    )


def test_source_value_mismatch_cannot_enter_agent_context(
    historical_db: Path,
) -> None:
    with sqlite3.connect(historical_db) as c:
        c.execute(
            "UPDATE financial_facts SET value='999999' WHERE observation_id='amended'"
        )
    result = execute_historical(historical_db, request())
    assert result["status"] == "failed"
    assert (
        result["decision"]["reason"] == "historical_financial_source_mismatch"
    )
    assert result["audit"]["model_calls"] == []
