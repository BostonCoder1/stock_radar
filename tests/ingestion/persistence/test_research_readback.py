"""Historical readback enforces explicit eligibility and temporal cutoffs."""

from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import pytest
from stock_radar.ingestion.persistence.research_readback import (
    research_snapshot,
)


def test_assumptions_require_explicit_opt_in_and_revisions_respect_cutoff(
    recovered: Path,
) -> None:
    cutoff = datetime(2025, 12, 3, 22, tzinfo=timezone.utc)
    strict = research_snapshot(recovered, "AAPL", cutoff)
    assert strict["prices"] == [] and strict["financial_facts"] == []
    before = research_snapshot(recovered, "AAPL", cutoff, allow_assumed=True)
    assert [r["value"] for r in before["financial_facts"]] == ["2"]
    after = research_snapshot(
        recovered,
        "AAPL",
        datetime(2025, 12, 5, 22, tzinfo=timezone.utc),
        allow_assumed=True,
    )
    assert [r["value"] for r in after["financial_facts"]] == ["3"]
    assert len({r["session_date"] for r in after["prices"]}) == len(
        after["prices"]
    )
