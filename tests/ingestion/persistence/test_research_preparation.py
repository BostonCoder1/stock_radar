"""Preparation preserves original values and is idempotent."""

from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import pytest
from stock_radar.ingestion.persistence.research_preparation import reconcile


def test_preparation_is_idempotent_and_preserves_values(
    recovered: Path,
) -> None:
    assert reconcile(recovered)["changed_rows"] == 0
    with sqlite3.connect(recovered) as c:
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not c.execute("PRAGMA foreign_key_check").fetchall()
        assert (
            c.execute(
                "SELECT count(*) FROM stock_prices WHERE pit_status='pit_unknown' AND research_pit_status='PIT_ASSUMED'"
            ).fetchone()[0]
            == 8
        )
        assert c.execute(
            "SELECT close FROM stock_prices ORDER BY session_date"
        ).fetchall() == [(str(100 + i),) for i in range(8)]
