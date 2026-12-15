"""Offline Decision readiness with real controller-issued specialist results."""

from dataclasses import asdict, replace
from datetime import timedelta
from decimal import Decimal
from functools import partial
from hashlib import sha256
import json
import socket

import pytest

from stock_radar.agents.decision import synthesis
from stock_radar.agents.decision.synthesis import (
    DecisionEvidenceRequest,
    DecisionReadiness,
    ReadinessReason,
    SpecialistHandoff,
    prepare_decision_evidence,
    synthesize_decision_evidence,
)
from stock_radar.agents.fundamental.contracts import (
    Concept,
    ConceptSelection,
    FundamentalQuery,
)
from stock_radar.agents.fundamental.interpretation import (
    PROMPT_ID as FUNDAMENTAL_PROMPT,
    InterpretationRequest,
    interpret_fundamentals,
)
from stock_radar.agents.fundamental.metrics import CALCULATOR_VERSION
from stock_radar.agents.harness.contracts import (
    Experiment,
    ResearchRunRequest,
    Role,
    RunManifest,
)
from stock_radar.agents.harness.bundles import MemoryLimits
from stock_radar.agents.harness.evidence import FindingStatus
from stock_radar.agents.harness.evidence import TargetVerification
from stock_radar.agents.harness.memory import WithinRunMemory
from stock_radar.agents.harness.model import ModelConfig, ModelRequest
from stock_radar.agents.harness.orchestration import (
    ModelStep,
    RunExecution,
    ToolStep,
    WorkflowScript,
    run_script,
)
from stock_radar.agents.harness.state import (
    EventKind,
    RunState,
    StepEvent,
    StopReason,
    advance,
    plan_run,
)
from stock_radar.agents.risk.contracts import (
    EvidenceStamp,
    RiskInputs,
    RiskStatus,
)
from stock_radar.agents.risk.findings import (
    RiskFinding,
    RiskFindingRequest,
    prepare_risk_finding,
)
from stock_radar.agents.technical.indicators import IndicatorId, VERSION
from stock_radar.agents.technical.interpretation import (
    PROMPT_ID as TECHNICAL_PROMPT,
    TechnicalInterpretationRequest,
    interpret_technical,
)
from stock_radar.agents.technical.retrieval import TechnicalPriceRequest
from stock_radar.agents.tools import gateway
from stock_radar.agents.tools.contracts import (
    PriceArgs,
    ReadRows,
    ReadTarget,
    ToolId,
    fingerprint,
)
from test_fundamental_retrieval import _eps_base
from test_risk_evaluation import CIK, _cert, _fixture, _tight_exposure_policy
from test_sector_context_analysis import _days, _pair, _reader
from test_sector_macro_interpretation import run_fixture as sector_fixture
from test_sector_macro_retrieval import SPY
from test_technical_retrieval import _source
from test_tool_gateway import AAPL, CUTOFF, DAY, clock, running


class _Model:
    def generate(self, request: ModelRequest, timeout_ms: int) -> str:
        payload = json.loads(request.prompt.split("\n", 1)[1])
        return json.dumps({"claims": payload["claim_options"][:1]})


def _offline(*args: object, **kwargs: object) -> None:
    pytest.fail("network connection attempted")


def _fixture_read_target(
    database: object, target: TargetVerification
) -> ReadTarget:
    """Keep specialist tests independent of local identity archives."""
    assert target.identity_date == DAY
    identifiers = {
        AAPL: ("AAPL", "XNAS", CIK),
        SPY: ("SPY", "ARCX", "0000884394"),
    }
    ticker, exchange, issuer_cik = identifiers[target.security_id]
    assert target.issuer_cik == issuer_cik
    binding_id = "evidence-v2." + sha256(ticker.encode("ascii")).hexdigest()
    return ReadTarget(
        issuer_cik, target.security_id, ticker, exchange, DAY, binding_id
    )


def _use_fixture_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gateway, "verified_target", _fixture_read_target)


def _manifest(
    state: RunState, role: Role, calculator: str, prompt: str
) -> RunManifest:
    manifest = state.manifest
    if _evaluation_manifest(manifest):
        return manifest
    policy = replace(
        manifest.policy,
        allowed_roles=(role, Role.TECHNICAL) if role is Role.RISK else (role,),
        max_critic_revisions=0,
        max_tokens=16000,
    )
    return replace(
        manifest,
        request=replace(manifest.request, run_id=role.value),
        policy=policy,
        calculator_version=calculator,
        prompt_id=prompt,
        model_id="fixture:local",
        seed=1,
    )


def _evaluation_manifest(manifest: RunManifest) -> bool:
    return (
        isinstance(manifest.request, ResearchRunRequest)
        and manifest.request.experiment_id in (Experiment.E3, Experiment.E4)
        and len(manifest.request.run_id) == 64
    )


def _decision_state(historical: bool = True) -> RunState:
    previous = running(historical=historical, cik=CIK, security=AAPL)
    manifest = _manifest(previous, Role.DECISION, "6a-v1", "none")
    planned = plan_run(
        manifest.request, manifest.policy, manifest, clock=clock
    )
    preflight = StepEvent(
        manifest.request.run_id, "preflight", 1, EventKind.PREFLIGHT
    )
    return advance(planned, preflight, target=previous.target, clock=clock)


def _financial_rows(availability: str, *args: object) -> ReadRows:
    known = {"unknown": None, "future": CUTOFF + timedelta(seconds=1)}.get(
        availability, CUTOFF
    )
    row = replace(
        _eps_base(),
        issuer_cik=CIK,
        pit_status="pit_eligible" if known else "pit_unknown",
        available_at=known,
        filing_observation_id=None,
    )
    source = replace(
        _source(row.observation_id, known, row.revision_id),
        provider="sec_edgar",
        source_record_key=row.source_record_key,
        source_revision_fingerprint=row.source_revision_fingerprint,
        raw_payload_id=row.raw_payload_id,
        binding_id=None,
    )
    return ReadRows((row,), (source,))


def _fundamental(
    monkeypatch: pytest.MonkeyPatch, state: RunState, availability: str
) -> SpecialistHandoff:
    _use_fixture_identity(monkeypatch)
    monkeypatch.setattr(
        gateway, "_read_tool", partial(_financial_rows, availability)
    )
    manifest = _manifest(
        state, Role.FUNDAMENTAL, CALCULATOR_VERSION, FUNDAMENTAL_PROMPT
    )
    query = FundamentalQuery(
        (ConceptSelection(Concept.DILUTED_EPS),), filings=()
    )
    request = InterpretationRequest(
        query, ModelConfig("fixture:local", FUNDAMENTAL_PROMPT, 1, 10, 256)
    )
    assert state.target is not None
    execution = interpret_fundamentals(
        manifest, state.target, request, _Model(), clock=clock
    )
    return SpecialistHandoff(Role.FUNDAMENTAL, execution)


def _technical(
    monkeypatch: pytest.MonkeyPatch, state: RunState
) -> SpecialistHandoff:
    _use_fixture_identity(monkeypatch)
    days = _days(6)
    monkeypatch.setattr(
        gateway,
        "_read_tool",
        _reader(days, isinstance(state.request, ResearchRunRequest), ""),
    )
    manifest = _manifest(state, Role.TECHNICAL, VERSION, TECHNICAL_PROMPT)
    window = TechnicalPriceRequest(
        PriceArgs(days[0], DAY, revision_id="revision")
    )
    request = TechnicalInterpretationRequest(
        window,
        _technical_config(manifest),
        (IndicatorId.RETURN5,),
    )
    assert state.target is not None
    result = interpret_technical(
        manifest, state.target, request, _Model(), clock=clock
    )
    return SpecialistHandoff(Role.TECHNICAL, result.execution)


def _technical_config(manifest: RunManifest) -> ModelConfig:
    return ModelConfig(
        manifest.model_id,
        TECHNICAL_PROMPT,
        1,
        manifest.policy.call_timeout_ms,
        256,
    )


def _certified_inputs(run: RunState, template: RiskInputs) -> RiskInputs:
    portfolio, market, sectors = (
        template.portfolio,
        template.market,
        template.sectors,
    )
    assert portfolio is not None and market is not None and sectors is not None
    refs = (
        sorted(run.references, key=lambda ref: ref.raw_payload_id or "")
        if _evaluation_manifest(run.manifest)
        else run.references
    )
    stamps = tuple(EvidenceStamp(ref, CUTOFF) for ref in refs)
    return replace(
        template,
        run_id=run.request.run_id,
        portfolio=replace(portfolio, stamp=stamps[0]),
        market=replace(market, stamp=stamps[1]),
        sectors=replace(sectors, stamp=stamps[2]),
    )


def _prepare_risk(
    received: list[RiskFinding],
    status: RiskStatus,
    run: RunState,
    memory: WithinRunMemory,
) -> ModelStep:
    _, policy, proposal, template = _fixture()
    if status is RiskStatus.VETO:
        policy = _tight_exposure_policy(policy)
    inputs = _certified_inputs(run, template)
    if status is RiskStatus.ABSTAIN:
        inputs = replace(inputs, portfolio=None)
    proposal = replace(proposal, run_id=run.request.run_id)
    if status is RiskStatus.ERROR:
        proposal = replace(proposal, quantity=Decimal(0))
    request = RiskFindingRequest(
        policy, proposal, inputs, _cert(run, policy, inputs)
    )
    result, step = prepare_risk_finding(run, request)
    received.append(result)
    return step


def _risk(
    monkeypatch: pytest.MonkeyPatch,
    state: RunState,
    status: RiskStatus,
    *,
    competing: bool = False
) -> SpecialistHandoff:
    _use_fixture_identity(monkeypatch)
    manifest = _manifest(state, Role.RISK, "5b-v1", "none")
    tool = _risk_tool(monkeypatch, state, competing)
    received: list[RiskFinding] = []
    assert state.target is not None
    execution = run_script(
        manifest,
        WorkflowScript(state.target, (tool,), None),
        clock=clock,
        model_preparer=partial(_prepare_risk, received, status),
    )
    return SpecialistHandoff(Role.RISK, execution, risk=received[0])


def _risk_tool(
    monkeypatch: pytest.MonkeyPatch, state: RunState, competing: bool
) -> ToolStep:
    days = _days(3)
    defect, revision = ("revision", "other") if competing else ("", "revision")
    monkeypatch.setattr(
        gateway,
        "_read_tool",
        _reader(days, isinstance(state.request, ResearchRunRequest), defect),
    )
    return ToolStep(
        Role.TECHNICAL,
        ToolId.CANONICAL_PRICES,
        PriceArgs(days[0], DAY, revision_id=revision),
    )


def _request(*handoffs: SpecialistHandoff) -> DecisionEvidenceRequest:
    policy = next(
        (row.risk.policy_digest for row in handoffs if row.risk), None
    )
    return DecisionEvidenceRequest(
        tuple((row.role, row.execution.result.manifest) for row in handoffs),
        handoffs,
        policy,
    )


def _required(
    monkeypatch: pytest.MonkeyPatch, state: RunState
) -> DecisionEvidenceRequest:
    return _request(
        _fundamental(
            monkeypatch,
            state,
            (
                "unknown"
                if not isinstance(state.request, ResearchRunRequest)
                else "known"
            ),
        ),
        _technical(monkeypatch, state),
        _risk(monkeypatch, state, RiskStatus.PASS),
    )


def test_four_specialists_keep_original_claims_and_benchmark_lineage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket.socket, "connect", _offline)
    state = _decision_state()
    request = _required(monkeypatch, state)
    target, proxy = _pair(monkeypatch, historical=True)
    sector = sector_fixture(target, proxy, _Model())
    sector_handoff = SpecialistHandoff(
        Role.SECTOR_MACRO, sector.execution, sector=sector
    )
    complete = _request(*request.handoffs, sector_handoff)
    result = synthesize_decision_evidence(state, complete)
    assert result.status is DecisionReadiness.READY, result.reasons
    assert result.bundle is not None and len(result.bundle.specialists) == 4
    comparison = result.bundle.specialists[2]
    assert comparison.comparisons[0].citation.proxy_ids
    assert comparison.provenance
    assert comparison.finding == sector.execution.result.findings[0]


def test_optional_absence_and_permutation_are_deterministic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _decision_state()
    request = _required(monkeypatch, state)
    first = synthesize_decision_evidence(state, request)
    second = synthesize_decision_evidence(
        state, _request(*reversed(request.handoffs))
    )
    assert first.status is DecisionReadiness.READY, first.reasons
    assert first.reasons == (ReadinessReason.SECTOR_MACRO_UNAVAILABLE,)
    assert first.to_json() == second.to_json()


@pytest.mark.parametrize(
    "risk, status, reason",
    [
        (
            RiskStatus.VETO,
            DecisionReadiness.BLOCKED,
            ReadinessReason.RISK_VETO,
        ),
        (
            RiskStatus.ABSTAIN,
            DecisionReadiness.INSUFFICIENT_EVIDENCE,
            ReadinessReason.RISK_UNAVAILABLE,
        ),
        (
            RiskStatus.ERROR,
            DecisionReadiness.ERROR,
            ReadinessReason.RISK_ERROR,
        ),
    ],
)
def test_hard_risk_outcome_controls_readiness(
    monkeypatch: pytest.MonkeyPatch,
    risk: RiskStatus,
    status: DecisionReadiness,
    reason: ReadinessReason,
) -> None:
    state = _decision_state()
    result = synthesize_decision_evidence(
        state, _request(_risk(monkeypatch, state, risk))
    )
    assert result.status is status and reason in result.reasons
    assert (
        result.bundle is not None and result.bundle.risk_assessment is not None
    )
    assert result.bundle.risk_assessment.status is risk


@pytest.mark.parametrize("availability", ["unknown", "future"])
def test_historical_ineligible_fundamental_does_not_enter_context(
    monkeypatch: pytest.MonkeyPatch, availability: str
) -> None:
    state = _decision_state()
    request = _request(_fundamental(monkeypatch, state, availability))
    result = synthesize_decision_evidence(state, request)
    assert result.status is DecisionReadiness.INSUFFICIENT_EVIDENCE
    assert result.bundle is not None
    (row,) = result.bundle.specialists
    assert row.finding is None and not row.references


def test_archive_with_findings_never_authorizes_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _decision_state(historical=False)
    result = synthesize_decision_evidence(state, _required(monkeypatch, state))
    assert result.status is DecisionReadiness.BLOCKED
    assert ReadinessReason.ARCHIVE_ONLY in result.reasons
    assert result.bundle is not None
    assert all(
        row.finding is None or row.finding.as_of is None
        for row in result.bundle.specialists
    )


@pytest.mark.parametrize(
    "defect",
    ["run", "manifest", "version", "duplicate", "unvalidated", "risk_policy"],
)
def test_wrong_approval_or_unvalidated_handoff_fails_closed(
    monkeypatch: pytest.MonkeyPatch, defect: str
) -> None:
    state = _decision_state()
    request = _request(_risk(monkeypatch, state, RiskStatus.PASS))
    result = synthesize_decision_evidence(state, _defect(request, defect))
    assert result.status is DecisionReadiness.ERROR and result.bundle is None


def _defect(
    request: DecisionEvidenceRequest, defect: str
) -> DecisionEvidenceRequest:
    (handoff,) = request.handoffs
    role, manifest = request.approved_manifests[0]
    if defect == "run":
        manifest = replace(
            manifest, request=replace(manifest.request, run_id="wrong")
        )
    elif defect == "manifest":
        manifest = replace(manifest, dataset_digest="b" * 64)
    elif defect == "version":
        manifest = replace(manifest, code_version="stale")
    elif defect == "duplicate":
        return replace(request, handoffs=(handoff, handoff))
    elif defect == "unvalidated":
        return replace(request, handoffs=(replace(handoff, risk=None),))
    else:
        return replace(request, risk_policy_digest="b" * 64)
    return replace(request, approved_manifests=((role, manifest),))


def _prepare_decision(
    request: DecisionEvidenceRequest, run: RunState, memory: WithinRunMemory
) -> ModelStep:
    result, step = prepare_decision_evidence(run, request)
    assert result.status is DecisionReadiness.READY
    return step


def test_compiled_graph_handoff_is_status_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _decision_state()
    assert state.target is not None
    request = _required(monkeypatch, state)
    execution = run_script(
        state.manifest,
        WorkflowScript(state.target, (), None),
        clock=clock,
        model_preparer=partial(_prepare_decision, request),
    )
    (finding,) = execution.result.findings
    assert (
        finding.status is FindingStatus.AVAILABLE
        and finding.role is Role.DECISION
    )
    assert finding.signal is None and not finding.evidence_ids
    assert execution.tokens == 0 and execution.steps == 1
    assert not execution.result.references
    assert execution.result.stop_reason is StopReason.RETRIEVAL_ONLY


def test_incompatible_source_revisions_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _decision_state()
    technical = _technical(monkeypatch, state)
    risk = _risk(monkeypatch, state, RiskStatus.PASS, competing=True)
    result = synthesize_decision_evidence(state, _request(technical, risk))
    assert result.status is DecisionReadiness.ERROR
    assert result.reasons == (ReadinessReason.REVISION_CONFLICT,)


def test_no_sector_comparison_retains_categories(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _decision_state()
    target, proxy = _pair(monkeypatch, historical=True, count=3)
    sector = sector_fixture(target, proxy, _Model())
    request = _request(
        SpecialistHandoff(Role.SECTOR_MACRO, sector.execution, sector=sector)
    )
    result = synthesize_decision_evidence(state, request)
    assert result.bundle is not None
    (row,) = result.bundle.specialists
    assert row.finding is None and row.categories == sector.context.categories
    assert ReadinessReason.SECTOR_MACRO_UNAVAILABLE in result.reasons


@pytest.mark.parametrize(
    "limit", [MemoryLimits(context_records=1), MemoryLimits(artifact_bytes=1)]
)
def test_context_bounds_fail_without_truncation(
    monkeypatch: pytest.MonkeyPatch, limit: MemoryLimits
) -> None:
    state = _decision_state()
    request = _request(_technical(monkeypatch, state))
    monkeypatch.setattr(synthesis, "_LIMITS", limit)
    result = synthesize_decision_evidence(state, request)
    assert result.bundle is None
    assert result.reasons == (ReadinessReason.CONTEXT_LIMIT,)


def test_decision_permission_is_required() -> None:
    state, _, _, _ = _fixture()
    result = synthesize_decision_evidence(state, _request())
    assert result.reasons == (ReadinessReason.PERMISSION_DENIED,)
