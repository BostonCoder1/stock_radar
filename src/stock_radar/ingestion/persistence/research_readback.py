"""Read-only historical research snapshots and temporal financial selection."""

from __future__ import annotations
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from stock_radar.ingestion.policy.research_eligibility import (
    HistoricalPolicy,
    LABEL,
    Record,
    ResearchEvidenceError,
    select_rows,
)
from stock_radar.ingestion.policy.research_timing import POLICY


def research_snapshot(
    database: Path,
    ticker: str,
    cutoff: datetime,
    *,
    allow_assumed: bool = False,
) -> Record:
    """One read-only snapshot under an explicit policy; never certifies research."""
    if cutoff.tzinfo is None:
        raise ValueError("timezone-aware decision cutoff required")
    cutoff = cutoff.astimezone(timezone.utc)
    cutoff_text = cutoff.isoformat()
    policy = (
        HistoricalPolicy.RESEARCH if allow_assumed else HistoricalPolicy.STRICT
    )
    with sqlite3.connect(
        database.resolve().as_uri() + "?mode=ro", uri=True
    ) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        candidates = [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM stock_prices WHERE research_ticker=? ORDER BY session_date,storage_id",
                (ticker,),
            )
        ]
        prices = select_rows(candidates, cutoff, policy)
        securities = {row["research_security_id"] for row in prices}
        issuers = {
            row["research_issuer_cik"]
            for row in prices
            if row.get("research_issuer_cik")
        }
        if len(securities) > 1 or len(issuers) > 1:
            raise ResearchEvidenceError("conflicting_identity_mappings")
        facts = []
        if len(issuers) == 1:
            issuer = next(iter(issuers))
            candidates = [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM financial_facts WHERE issuer_cik=? AND research_valid_from<=? AND (research_valid_to IS NULL OR ?<research_valid_to) ORDER BY period_end,concept",
                    (issuer, cutoff_text, cutoff_text),
                )
            ]
            if connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='research_supplemental_facts'"
            ).fetchone():
                for row in connection.execute(
                    "SELECT s.*,f.research_security_id,f.research_ticker,f.research_issuer_cik,f.research_identity_status FROM research_supplemental_facts s JOIN sec_filings f ON f.observation_id=s.filing_observation_id WHERE s.issuer_cik=? AND s.research_valid_from<=? AND (s.research_valid_to IS NULL OR ?<s.research_valid_to)",
                    (issuer, cutoff_text, cutoff_text),
                ):
                    candidates.append(dict(row))
            facts = select_rows(
                (
                    row
                    for row in candidates
                    if row.get("research_security_id") in securities
                    and row.get("research_ticker") == ticker
                ),
                cutoff,
                policy,
                financial=True,
            )
    return {
        "ticker": ticker,
        "cutoff": cutoff_text,
        "mode": LABEL if allow_assumed else "VERIFIED_ONLY",
        "policy": POLICY,
        "prices": prices,
        "financial_facts": facts,
        "limitations": [
            "Research identity continuity and next-session availability are assumptions, not certified publication evidence.",
            "Unadjusted prices and observed-session horizons require cautious interpretation.",
        ],
    }
