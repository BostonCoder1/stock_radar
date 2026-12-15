"""Research calculations retain actual values and cannot certify decisions."""

from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import pytest
from stock_radar.ingestion.persistence.research_calculations import (
    research_inputs,
)


def test_inputs_are_actual_calculations_and_cannot_authorize_certified_actions(
    recovered: Path,
) -> None:
    result = research_inputs(
        recovered,
        "AAPL",
        datetime(2025, 12, 11, 22, tzinfo=timezone.utc),
        allow_assumed=True,
    )
    assert result["technical"]["observations"] == 8
    assert (
        abs(
            float(result["technical"]["five_observation_return"])
            - (107 / 102 - 1)
        )
        < 1e-12
    )
    assert result["fundamental_metrics"][0]["value"] == "3"
    assert result["certified_decision_authorized"] is False
    assert result["identity"]["research_pit_status"] == "PIT_ASSUMED"
    with pytest.raises(ValueError):
        research_inputs(recovered, "AAPL", datetime(2025, 12, 11))
