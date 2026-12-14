"""Sector/Macro availability and explicit benchmark scope."""

from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
import socket

import pytest

from stock_radar.agents.harness.contracts import (
    ContractError,
    Role,
    RunManifest,
)
from stock_radar.agents.harness.evidence import (
    IdentityStatus,
    PitStatus,
    TargetVerification,
)
from stock_radar.agents.sector_macro.retrieval import (
    AvailabilityReason,
    AvailabilityStatus,
    BroadMarketApproval,
    EvidenceCategory,
    SectorMacroRequest,
    SectorMacroEvidence,
    SectorMacroRetrieval,
    retrieve_sector_macro,
)
from stock_radar.agents.tools import gateway
from stock_radar.agents.tools.contracts import PriceArgs, ReadRows, ToolId
from test_technical_retrieval import _price, _source
from test_tool_gateway import AAPL, DAY, DB, CUTOFF, clock, running

SPY = "stock-radar-etf-BBG001S72SM3"
CIK = "0000884394"
PREVIOUS = DAY - timedelta(days=1)
PROXY = EvidenceCategory.BROAD_MARKET_PROXY


def _scope(
    historical: bool = False, security: str = SPY
) -> tuple[RunManifest, TargetVerification]:
    issuer = CIK if security == SPY else "0000320193"
    state = running(historical=historical, cik=issuer, security=security)
    assert state.target is not None
    policy = replace(
        state.policy,
        allowed_roles=(Role.SECTOR_MACRO,),
        max_critic_revisions=0,
    )
    return replace(state.manifest, policy=policy), state.target


def _forbid(*args: object, **kwargs: object) -> None:
    raise AssertionError("unexpected read or network call")


def _request(
    *, benchmark: str = "SPY", minimum: int = 1
) -> SectorMacroRequest:
    return SectorMacroRequest(
        (PROXY,),
        benchmark,
        PriceArgs(DAY - timedelta(days=2), DAY),
        minimum_sessions=minimum,
    )


def _approved(
    manifest: RunManifest,
    target: TargetVerification,
    request: SectorMacroRequest,
) -> SectorMacroRetrieval:
    return retrieve_sector_macro(
        manifest,
        target,
        request,
        approval=BroadMarketApproval(manifest, target, request),
        clock=clock,
    )


def test_without_approved_sources_returns_typed_inventory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway, "_read_tool", _forbid)
    manifest, target = _scope(security=AAPL)
    result = retrieve_sector_macro(
        manifest, target, SectorMacroRequest(), clock=clock
    )
    assert result.execution.tool_calls == 0
    assert result.evidence.status is AvailabilityStatus.UNAVAILABLE
    reasons = {
        item.category: item.reason for item in result.evidence.categories
    }
    assert reasons[PROXY] is AvailabilityReason.PROXY_NOT_REQUESTED
    missing = set(SectorMacroRequest().categories) - {PROXY}
    assert len(reasons) == 4
    assert all(
        reasons[category] is AvailabilityReason.NO_APPROVED_SOURCE
        for category in missing
    )


@pytest.mark.parametrize(
    "benchmark,reason",
    [
        ("QQQ", AvailabilityReason.UNKNOWN_BENCHMARK),
        ("SPY", AvailabilityReason.NOT_APPROVED),
    ],
)
def test_unknown_or_unapproved_benchmark_cannot_read(
    benchmark: str,
    reason: AvailabilityReason,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway, "_read_tool", _forbid)
    manifest, target = _scope()
    result = retrieve_sector_macro(
        manifest, target, _request(benchmark=benchmark), clock=clock
    )
    assert result.evidence.categories[0].reason is reason
    assert result.execution.tool_calls == 0


def test_archive_retains_real_partial_spy_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket.socket, "connect", _forbid)
    manifest, target = _scope()
    request = replace(_request(), categories=SectorMacroRequest().categories)
    before = sha256(DB.read_bytes()).digest()
    result = _approved(manifest, target, request)
    _assert_partial_spy(result.evidence)
    assert sha256(DB.read_bytes()).digest() == before


def _assert_partial_spy(evidence: SectorMacroEvidence) -> None:
    assert evidence.status is AvailabilityStatus.PARTIAL
    assert evidence.categories[0].reason is AvailabilityReason.MISSING_SESSIONS
    assert all(
        item.status is AvailabilityStatus.UNAVAILABLE
        for item in evidence.categories[1:]
    )
    proxy = evidence.proxy
    assert proxy is not None and proxy.target.ticker == "SPY"
    assert proxy.role is Role.SECTOR_MACRO
    assert len(proxy.coverage.missing_sessions) == 2
    (row,) = evidence.observations
    assert row.reference.pit_status is PitStatus.PIT_UNKNOWN
    assert row.reference.known_at is None and evidence.scope.descriptive_only


def test_admitted_but_insufficient_prices_preserve_coverage() -> None:
    manifest, target = _scope()
    request = _request(minimum=2)
    result = _approved(manifest, target, request)
    assert result.evidence.status is AvailabilityStatus.UNAVAILABLE
    assert (
        result.evidence.categories[0].reason
        is AvailabilityReason.INSUFFICIENT_HISTORY
    )
    assert len(result.evidence.observations) == 1


def _available_fixture(
    monkeypatch: pytest.MonkeyPatch, *, future: bool = False
) -> None:
    row = replace(_price(DAY), ticker="SPY", exchange="ARCX", security_id=SPY)
    source = _source(
        "spy", CUTOFF + timedelta(seconds=1) if future else CUTOFF
    )
    response = ReadRows((row,), (source,), (DAY,))
    monkeypatch.setattr(gateway, "_read_tool", lambda *args: response)


def test_verified_historical_proxy_is_available_and_reproducible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _available_fixture(monkeypatch)
    manifest, target = _scope(True)
    request = SectorMacroRequest(
        (PROXY,), "SPY", PriceArgs(DAY, DAY, revision_id="revision")
    )
    result = _approved(manifest, target, request)
    assert result.evidence.status is AvailabilityStatus.AVAILABLE
    assert (
        result.evidence.scope.cutoff == CUTOFF
        and result.execution.tool_calls == 1
    )
    (row,) = result.evidence.observations
    assert row.reference.known_at == CUTOFF
    assert (
        row.provenance.binding_id and row.reference.revision_id == "revision"
    )
    assert (
        result.evidence.to_json()
        == _approved(manifest, target, request).evidence.to_json()
    )


@pytest.mark.parametrize("future_evidence", [False, True])
def test_historical_unknown_or_future_evidence_is_excluded(
    monkeypatch: pytest.MonkeyPatch,
    future_evidence: bool,
) -> None:
    if future_evidence:
        _available_fixture(monkeypatch, future=True)
    manifest, target = _scope(True)
    request = SectorMacroRequest((PROXY,), "SPY", PriceArgs(DAY, DAY))
    result = _approved(manifest, target, request)
    assert result.evidence.status is AvailabilityStatus.PIT_INELIGIBLE
    assert not result.evidence.observations


@pytest.mark.parametrize("mutation", ["run", "window", "policy", "target"])
def test_exact_approval_does_not_cross_scope(
    monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    monkeypatch.setattr(gateway, "_read_tool", _forbid)
    manifest, target = _scope()
    request = _request()
    approval = BroadMarketApproval(manifest, target, request)
    manifest, target, request = _change_scope(
        manifest, target, request, mutation
    )
    result = retrieve_sector_macro(
        manifest, target, request, approval=approval, clock=clock
    )
    assert (
        result.evidence.categories[0].reason is AvailabilityReason.NOT_APPROVED
    )
    assert (
        not result.evidence.observations and result.execution.tool_calls == 0
    )


def _change_scope(
    manifest: RunManifest,
    target: TargetVerification,
    request: SectorMacroRequest,
    mutation: str,
) -> tuple[RunManifest, TargetVerification, SectorMacroRequest]:
    if mutation == "run":
        manifest = replace(
            manifest, request=replace(manifest.request, run_id="different")
        )
    if mutation == "window":
        request = replace(request, window=PriceArgs(DAY, DAY))
    if mutation == "policy":
        manifest = replace(
            manifest, policy=replace(manifest.policy, max_tokens=21)
        )
    if mutation == "target":
        target = replace(target, identity_date=PREVIOUS)
    return manifest, target, request


def test_unverified_target_cannot_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway, "_read_tool", _forbid)
    manifest, target = _scope()
    wrong = replace(target, identity_status=IdentityStatus.UNRESOLVED)
    request = _request()
    result = retrieve_sector_macro(
        manifest,
        wrong,
        request,
        approval=BroadMarketApproval(manifest, wrong, request),
        clock=clock,
    )
    assert (
        result.evidence.categories[0].reason
        is AvailabilityReason.IDENTITY_UNVERIFIED
    )
    assert result.execution.tool_calls == 0


def test_gateway_allowlist_is_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway, "_read_tool", _forbid)
    manifest, target = _scope()
    manifest = replace(
        manifest,
        policy=replace(
            manifest.policy,
            allowed_tool_ids=(ToolId.IDENTITY_PROVENANCE.value,),
        ),
    )
    request = _request()
    result = _approved(manifest, target, request)
    assert (
        result.evidence.categories[0].reason
        is AvailabilityReason.ACCESS_DENIED
    )
    assert result.execution.tool_calls == 0


def test_equity_receipt_cannot_be_substituted_for_spy() -> None:
    manifest, target = _scope(security=AAPL)
    request = _request()
    result = _approved(manifest, target, request)
    assert result.evidence.status is AvailabilityStatus.UNAVAILABLE
    assert result.evidence.proxy is None and not result.evidence.observations


def test_competing_revisions_are_excluded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest, target = _scope(True)
    price = replace(
        _price(DAY), ticker="SPY", exchange="ARCX", security_id=SPY
    )
    source = _source("spy", CUTOFF)
    response = ReadRows(
        (price, price),
        (source, replace(source, revision_id="competing")),
        (DAY,),
    )
    monkeypatch.setattr(gateway, "_read_tool", lambda *args: response)
    request = SectorMacroRequest((PROXY,), "SPY", PriceArgs(DAY, DAY))
    result = _approved(manifest, target, request)
    assert (
        result.evidence.categories[0].reason
        is AvailabilityReason.INVALID_EVIDENCE
    )
    assert not result.evidence.observations


def test_benchmark_without_bounded_window_is_rejected() -> None:
    with pytest.raises(ContractError):
        SectorMacroRequest((PROXY,), "SPY")
