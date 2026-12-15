"""Technical coverage through the existing graph and canonical gateway."""

from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import socket

import pytest

from stock_radar.agents.harness.contracts import ContractError
from stock_radar.agents.harness.evidence import PitStatus
from stock_radar.agents.harness.state import StopReason
from stock_radar.agents.technical.retrieval import (
    CoverageStatus,
    PriceRetrieval,
    TechnicalPriceRequest,
    retrieve_prices,
)
from stock_radar.agents.tools import gateway
from stock_radar.agents.tools.contracts import (
    ErrorCode,
    Limitation,
    PriceArgs,
    PriceRow,
    Provenance,
    ReadTarget,
    ReadRows,
)
from test_tool_gateway import AAPL, CUTOFF, DAY, DB, DIGEST, clock, running

CIK = "0000320193"
PREVIOUS = DAY - timedelta(days=1)


def _run(
    window: PriceArgs,
    minimum: int = 1,
    historical: bool = False,
) -> PriceRetrieval:
    planned = running(historical=historical, cik=CIK, security=AAPL)
    assert planned.target is not None
    return retrieve_prices(
        planned.manifest,
        planned.target,
        TechnicalPriceRequest(window, minimum),
        clock=clock,
    )


def _forbid_network(*args: object, **kwargs: object) -> None:
    raise AssertionError("unexpected network access")


@pytest.mark.local_evidence
def test_production_archive_reports_only_admitted_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket.socket, "connect", _forbid_network)
    before = sha256(DB.read_bytes()).digest()
    window = PriceArgs(DAY - timedelta(days=2), DAY)
    result = _run(window)
    bundle = result.bundle
    assert bundle.status is CoverageStatus.BLOCKED
    assert bundle.error is ErrorCode.IDENTITY_UNRESOLVED
    assert bundle.observations == ()
    assert result.execution.tool_calls == 1
    assert sha256(DB.read_bytes()).digest() == before


@pytest.mark.local_evidence
def test_production_strict_and_future_windows_are_ineligible() -> None:
    result = _run(PriceArgs(DAY, DAY), historical=True)
    assert result.bundle.status is CoverageStatus.BLOCKED
    assert result.bundle.error is ErrorCode.IDENTITY_UNRESOLVED
    assert result.bundle.observations == ()
    future = DAY + timedelta(days=1)
    assert (
        _run(PriceArgs(future, future), historical=True).bundle.status
        is CoverageStatus.PIT_INELIGIBLE
    )


def _price(
    day: date, *, ticker: str = "AAPL", adjustment: str = "unadjusted"
) -> PriceRow:
    amount = Decimal("101.2345678901")
    return PriceRow(
        day,
        ticker,
        "XNAS",
        AAPL,
        amount,
        amount,
        amount,
        amount,
        Decimal("29"),
        adjustment,
        1760000000000,
    )


def _source(
    key: str, known: datetime | None, revision: str = "revision"
) -> Provenance:
    return Provenance(
        "massive",
        key,
        revision,
        "payload-" + key,
        DIGEST,
        "source-run",
        "request",
        1,
        "0",
        "record-" + key,
        "fingerprint-" + key,
        "pit_eligible" if known else "pit_unknown",
        known,
        binding_id="binding-" + key,
    )


def _read_rows(monkeypatch: pytest.MonkeyPatch, response: ReadRows) -> None:
    monkeypatch.setattr(gateway, "_read_tool", lambda *args: response)


def _bind_synthetic_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        gateway,
        "verified_target",
        lambda database, target: ReadTarget(
            CIK, AAPL, "AAPL", "XNAS", DAY, "fixture-aapl-binding"
        ),
    )


def test_eligible_fixture_is_ordered_exact_and_repeatable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _bind_synthetic_identity(monkeypatch)
    rows = (_price(DAY), _price(PREVIOUS))
    sources = (_source("last", CUTOFF), _source("first", CUTOFF))
    _read_rows(monkeypatch, ReadRows(rows, sources, (PREVIOUS, DAY)))
    window = PriceArgs(PREVIOUS, DAY, revision_id="revision")
    result = _run(window, minimum=2, historical=True)
    assert result.bundle.status is CoverageStatus.COMPLETE
    assert [
        row.provenance.observation_id for row in result.bundle.observations
    ] == ["first", "last"]
    row = result.bundle.observations[0]
    assert dict(row.observation.fields)["close"] == Decimal("101.2345678901")
    assert row.reference.known_at == CUTOFF
    assert result.bundle.to_json() == _run(window, 2, True).bundle.to_json()


@pytest.mark.parametrize("known", [None, CUTOFF + timedelta(seconds=1)])
def test_synthetic_unknown_and_future_publication_are_ineligible(
    monkeypatch: pytest.MonkeyPatch,
    known: datetime | None,
) -> None:
    _bind_synthetic_identity(monkeypatch)
    _read_rows(
        monkeypatch, ReadRows((_price(DAY),), (_source("one", known),), (DAY,))
    )
    result = _run(PriceArgs(DAY, DAY), historical=True)
    assert result.bundle.status is CoverageStatus.PIT_INELIGIBLE
    assert not result.bundle.observations


@pytest.mark.parametrize(
    "defect",
    [
        "duplicate",
        "reassigned",
        "adjusted",
        "revision",
        "coverage",
        "record_limit",
    ],
)
def test_invalid_canonical_records_do_not_reach_technical_output(
    monkeypatch: pytest.MonkeyPatch,
    defect: str,
) -> None:
    _bind_synthetic_identity(monkeypatch)
    window, data = _bad_result(defect)
    _read_rows(monkeypatch, data)
    result = _run(window, historical=True)
    assert result.bundle.status is CoverageStatus.BLOCKED
    assert not result.bundle.observations and result.bundle.evidence is None


def _bad_result(defect: str) -> tuple[PriceArgs, ReadRows]:
    window = PriceArgs(PREVIOUS, DAY, revision_id="revision")
    bar = _price(DAY)
    values = {
        "reassigned": replace(bar, ticker="OTHER"),
        "adjusted": replace(bar, adjustment="adjusted"),
    }
    if defect in ("duplicate", "record_limit"):
        return _two_rows(window, bar, defect)
    revision = "other" if defect == "revision" else "revision"
    expected = (PREVIOUS,) if defect == "coverage" else (DAY,)
    return window, ReadRows(
        (values.get(defect, bar),),
        (_source("one", CUTOFF, revision),),
        expected,
    )


def _two_rows(
    window: PriceArgs, bar: PriceRow, defect: str
) -> tuple[PriceArgs, ReadRows]:
    date_second = DAY if defect == "duplicate" else PREVIOUS
    rows = (bar, _price(date_second))
    refs = (_source("one", CUTOFF), _source("two", CUTOFF))
    missing = (PREVIOUS,) if defect == "duplicate" else ()
    return replace(
        window, limit=1 if defect == "record_limit" else 25
    ), ReadRows(rows, refs, (PREVIOUS, DAY), missing)


def test_unauthorized_tool_is_blocked_before_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    planned = running(cik=CIK, security=AAPL)
    assert planned.target is not None
    policy = replace(planned.policy, allowed_tool_ids=())
    manifest = replace(planned.manifest, policy=policy)
    monkeypatch.setattr(gateway, "_read_tool", _forbid_network)
    result = retrieve_prices(
        manifest,
        planned.target,
        TechnicalPriceRequest(PriceArgs(DAY, DAY)),
        clock=clock,
    )
    assert result.bundle.status is CoverageStatus.BLOCKED
    assert result.bundle.error is ErrorCode.PERMISSION_DENIED
    assert result.execution.tool_calls == 0


def test_request_rejects_unsupported_or_unbounded_scope() -> None:
    with pytest.raises(ContractError):
        PriceArgs(DAY, DAY, adjustment="adjusted")
    with pytest.raises(ContractError):
        PriceArgs(DAY, DAY + timedelta(days=367))
    with pytest.raises(ContractError):
        PriceArgs(DAY, DAY, limit=1000)
    with pytest.raises(ContractError):
        TechnicalPriceRequest(PriceArgs(DAY, DAY, limit=1), 2)


def test_archive_requires_security_identity() -> None:
    state = running(cik=CIK)
    assert state.target is not None
    result = retrieve_prices(
        state.manifest,
        state.target,
        TechnicalPriceRequest(PriceArgs(DAY, DAY)),
        clock=clock,
    )
    assert result.bundle.status is CoverageStatus.BLOCKED
    assert (
        result.execution.result.stop_reason is StopReason.IDENTITY_UNRESOLVED
    )
    assert result.execution.tool_calls == 0


def test_deadline_blocks_read(monkeypatch: pytest.MonkeyPatch) -> None:
    state = running(cik=CIK, security=AAPL)
    assert state.target is not None
    ticks = iter((0,))
    deadline = state.policy.max_wall_ms * 1_000_000
    monkeypatch.setattr(gateway, "_read_tool", _forbid_network)
    result = retrieve_prices(
        state.manifest,
        state.target,
        TechnicalPriceRequest(PriceArgs(DAY, DAY)),
        clock=lambda: next(ticks, deadline),
    )
    assert result.bundle.status is CoverageStatus.BLOCKED
    assert result.execution.result.stop_reason is StopReason.TIMEOUT
    assert result.execution.tool_calls == 0
