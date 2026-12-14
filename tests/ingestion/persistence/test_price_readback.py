"""Exercise price access without using the live provider or writing production state."""

from dataclasses import replace
from datetime import date, datetime, timezone
from hashlib import sha256
from pathlib import Path
import shutil
import sqlite3

import pytest

from acquisition_helpers import (
    FakeClock,
    ScriptedTransport,
    json_response,
    validated_request,
)
from stock_radar.ingestion.acquisition.workflow import Acquirer
from stock_radar.ingestion.raw_capture.sqlite_store import SqliteRawStore
from stock_radar.ingestion.raw_capture.workflow import capture_raw
from stock_radar.ingestion.contracts.raw_capture import RawIntegrityError
import stock_radar.ingestion.persistence.price_readback as reader

START, YEAR, END = date(2025, 12, 1), date(2026, 11, 30), date(2026, 12, 10)
RESEARCH = reader.PriceAccessPolicy.VERIFIED_RAW_RESEARCH
CANONICAL = reader.PriceAccessPolicy.CANONICAL_ONLY
COHORT = "AAPL AMZN CAT COST JPM MSFT NEE PG UNH XOM SPY".split()

pytestmark = pytest.mark.skipif(
    not reader.RAW.is_file() or not reader.DATABASE.is_file(),
    reason="requires existing private Stock Radar acceptance archives",
)


@pytest.mark.parametrize("symbol", COHORT)
def test_research_whole_year_and_incremental(symbol: str) -> None:
    year = reader.read_prices(symbol, START, YEAR, RESEARCH)
    result = reader.read_prices(symbol, START, END, RESEARCH)
    assert year.session_count == 251 and result.session_count == 259
    assert result.policy is RESEARCH and not result.missing_sessions
    assert [r.session for r in result.observations] == list(
        result.expected_sessions
    )
    assert all(
        not r.canonical_admitted
        and r.available_at is None
        and r.pit_status == "PIT_UNKNOWN"
        and len(r.source.sha256) == 64
        for r in result.observations
    )


def test_canonical_only_and_idempotent_read() -> None:
    before = sha256(reader.DATABASE.read_bytes()).digest()
    prices = reader.read_prices("AAPL", START, END, CANONICAL)
    assert prices == reader.read_prices("AAPL", START, END, CANONICAL)
    assert prices.session_count == 3 and len(prices.missing_sessions) == 256
    assert all(
        r.canonical_admitted and r.security_id for r in prices.observations
    )
    assert sha256(reader.DATABASE.read_bytes()).digest() == before


def test_cutoff_and_rolling_window() -> None:
    cutoff = date(2026, 12, 9)
    prices = reader.read_prices("AAPL", START, END, RESEARCH, as_of=cutoff)
    assert (
        prices.session_count == 258
        and prices.observations[-1].session == cutoff
    )
    trailing = prices.trailing_sessions(3)
    assert trailing.session_count == 3 and len(trailing.close_returns()) == 2
    assert trailing.as_of == cutoff and trailing.policy is RESEARCH


def test_no_phantom_sessions_and_fail_closed_pit() -> None:
    holiday = date(2025, 12, 25)
    result = reader.read_prices("AAPL", holiday, holiday, RESEARCH)
    assert not (result.observations or result.missing_sessions)
    assert not reader.read_prices(
        "AAPL", END, END, RESEARCH, as_of=YEAR
    ).observations
    with pytest.raises(reader.PriceAccessError, match="publication"):
        reader.read_prices("AAPL", START, END, RESEARCH, require_pit=True)
    with pytest.raises(reader.PriceAccessError, match="range"):
        reader.read_prices("AAPL", END, START, RESEARCH)
    with pytest.raises(reader.PriceAccessError, match="universe"):
        reader.read_prices("UNKNOWN", START, END, RESEARCH)


def test_xom_returns_and_spy_classification() -> None:
    xom = reader.read_prices("XOM", START, END, RESEARCH)
    assert xom.identity_boundaries == (date(2026, 7, 1), date(2026, 7, 2))
    assert all(
        r.symbol == "XOM" and r.security_id is None for r in xom.observations
    )
    with pytest.raises(reader.PriceAccessError, match="transition"):
        xom.close_returns()
    assert len(xom.close_returns(split_identity_boundaries=True)) == 256
    spy = reader.read_prices("SPY", END, END, RESEARCH)
    assert spy.security_type == "ETF" and spy.exchange == "ARCX"
    assert any(
        "1993-01-22" in item and "2009-02-24" in item
        for item in spy.limitations
    )


def test_missing_and_overlapping_archives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (path, _) = reader._archives("AAPL")
    monkeypatch.setattr(reader, "_archives", lambda _: (path,))
    result = reader.read_prices("AAPL", END, END, RESEARCH)
    assert result.missing_sessions == (END,) and not result.observations
    monkeypatch.setattr(reader, "_archives", lambda _: (path, path))
    with pytest.raises(
        reader.PriceAccessError, match="duplicate or conflicting"
    ):
        reader.read_prices("AAPL", START, START, RESEARCH)


def test_corrupt_sha_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, _ = reader._archives("AAPL")
    damaged = tmp_path / "damaged.sqlite"
    shutil.copyfile(source, damaged)
    with sqlite3.connect(damaged) as db:
        (ddl,) = db.execute(
            "select sql from sqlite_master where name='raw_payloads_no_update'"
        ).fetchone()
        db.execute("drop trigger raw_payloads_no_update")
        db.execute("update raw_payloads set sha256 = ?", ("0" * 64,))
        db.execute(ddl)
    monkeypatch.setattr(reader, "_archives", lambda _: (damaged,))
    with pytest.raises(RawIntegrityError):
        reader.read_prices("AAPL", START, START, RESEARCH)


def test_research_leaves_archives_and_canonical_store_intact() -> None:
    files = (reader.DATABASE, *reader._archives("AAPL"))
    checksums = [sha256(p.read_bytes()).digest() for p in files]
    reader.read_prices("AAPL", START, END, RESEARCH)
    assert checksums == [sha256(p.read_bytes()).digest() for p in files]
    with sqlite3.connect(
        reader.DATABASE.resolve().as_uri() + "?mode=ro", uri=True
    ) as db:
        assert db.execute("pragma integrity_check").fetchall() == [("ok",)]
        assert not db.execute("pragma foreign_key_check").fetchall()
        counts = dict(
            db.execute(
                "select record_type,count(*) from canonical_revisions group by 1"
            )
        )
        assert (
            counts["filing_record"] == 41 and counts["financial_fact"] >= 265
        )


def _capture_revision(path: Path, close: int) -> None:
    request = validated_request()
    approved = replace(request.request, start_date=START, end_date=START)
    timestamp = (
        int(datetime(2025, 12, 1, 5, tzinfo=timezone.utc).timestamp()) * 1000
    )
    response = json_response(
        dict(
            status="OK",
            ticker="AAPL",
            adjusted=False,
            results=[dict(t=timestamp, o=10, h=14, l=8, c=close, v=100)],
        )
    )
    result = Acquirer(
        ScriptedTransport([response]), clock=FakeClock()
    ).acquire(replace(request, request=approved))
    assert result.complete
    capture_raw(result, SqliteRawStore(path))


def test_conflicting_ohlcv_revisions_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = tmp_path / "first.sqlite"
    second = tmp_path / "second.sqlite"
    _capture_revision(first, 11)
    _capture_revision(second, 12)
    monkeypatch.setattr(reader, "_archives", lambda _: (first, second))
    with pytest.raises(reader.PriceAccessError, match="conflicting bar"):
        reader.read_prices("AAPL", START, START, RESEARCH)


@pytest.mark.parametrize("symbol", COHORT)
def test_canonical_cohort_returns_only_committed_counts(symbol: str) -> None:
    expected = {"AAPL": 3, "XOM": 0}.get(symbol, 2)
    result = reader.read_prices(symbol, START, END, CANONICAL)
    assert result.session_count == expected
    assert len(result.missing_sessions) == 259 - expected


def test_physical_price_filters_preserve_approved_binding() -> None:
    aapl, msft = reader.read_price_batch(
        ("AAPL", "MSFT"), START, END, CANONICAL
    )
    assert aapl.symbol == "AAPL" and msft.symbol == "MSFT"
    admitted = aapl.observations[0]
    selected = reader.read_prices(
        "AAPL",
        START,
        END,
        CANONICAL,
        security_id=admitted.security_id,
        revision_id=admitted.revision_id,
    )
    assert selected.observations == (admitted,)
    assert selected.observations[0].observation_id
    assert selected.observations[0].quality_provenance
    with pytest.raises(reader.PriceAccessError, match="unadjusted"):
        reader.read_prices(
            "AAPL", START, END, CANONICAL, adjustment_status="adjusted"
        )
