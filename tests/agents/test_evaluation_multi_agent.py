"""Certified offline E3 workflow through the production specialist adapters."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from functools import partial
import json
import socket
from typing import Callable

import pytest

from stock_radar.agents.decision import synthesis
from stock_radar.agents.decision.synthesis import (
    DecisionEvidenceBundle,
    ReadinessReason,
    SpecialistHandoff,
)
from stock_radar.agents.evaluation.baseline import BaselineInputs, run_baseline
from stock_radar.agents.evaluation.comparison import compare_experiments
from stock_radar.agents.evaluation.contracts import (
    DecisionIssue,
    EvaluationCase,
    ExperimentManifest,
    FrozenDecision,
    OutcomeBook,
)
from stock_radar.agents.evaluation.multi_agent import (
    MultiAgentRequest,
    SpecialistOperation,
    run_multi_agent,
    specialist_run_id,
)
from stock_radar.agents.fundamental.contracts import (
    Concept,
    ConceptSelection,
    FundamentalQuery,
)
from stock_radar.agents.fundamental.interpretation import (
    InterpretationRequest,
    interpret_fundamentals,
)
from stock_radar.agents.harness.model import ModelConfig, ModelRequest
from stock_radar.ingestion.persistence.financial_readback import (
    FinancialPeriodRow,
)
from stock_radar.agents.tools import gateway
from stock_radar.agents.tools.contracts import FilingArgs, ReadRows
from stock_radar.agents.harness.contracts import (
    ContractError,
    Experiment,
    Role,
    RunManifest,
)
from stock_radar.agents.harness.state import (
    CLOCK,
    Phase,
    StopReason,
    plan_run,
    advance,
    StepEvent,
    EventKind,
)
from stock_radar.agents.risk.contracts import RiskStatus
from test_decision_interpretation import _CONFIG, _Model as DecisionModel
from stock_radar.agents.risk.contracts import EvidenceStamp
from test_decision_synthesis import (
    CIK,
    FUNDAMENTAL_PROMPT,
    TECHNICAL_PROMPT,
    _financial_rows,
    _offline,
    _risk,
    _technical,
)
from evaluation_fixture_model import EvaluationSpecialistModel
from test_evaluation_baseline import _outcome
from test_evaluation_generalist import (
    _fixture,
    _Model as GeneralistModel,
    _run,
)
from test_fundamental_retrieval import _filing, _source
from test_tool_gateway import CUTOFF, clock
from test_risk_evaluation import _tight_exposure_policy


class _MultipleFundamentalClaims(EvaluationSpecialistModel):
    def generate(self, request: ModelRequest, timeout_ms: int) -> str:
        if request.config.prompt_id != FUNDAMENTAL_PROMPT:
            return super().generate(request, timeout_ms)
        payload = json.loads(request.prompt.split("\n", 1)[1])
        return json.dumps({"claims": payload["claim_options"]})


def _profile(manifest: ExperimentManifest) -> ExperimentManifest:
    arm = next(item for item in manifest.arms if item.arm is Experiment.E3)
    roles = (Role.FUNDAMENTAL, Role.TECHNICAL, Role.RISK, Role.DECISION)
    e3 = replace(
        arm,
        calculator="6a-v1",
        model=_CONFIG.model,
        prompt=_CONFIG.prompt_id,
        seed=_CONFIG.seed,
        policy=replace(arm.policy, allowed_roles=roles, max_tokens=16000),
    )
    return replace(
        manifest,
        arms=tuple(e3 if item is arm else item for item in manifest.arms),
    )


def _operation(
    monkeypatch: pytest.MonkeyPatch,
    role: Role,
    manifest: RunManifest,
    case: EvaluationCase,
    tick: CLOCK,
    cancelled: Callable[[], bool],
    *,
    risk_status: RiskStatus = RiskStatus.PASS,
) -> SpecialistHandoff:
    planned = plan_run(manifest.request, manifest.policy, manifest, clock=tick)
    event = StepEvent(
        manifest.request.run_id, "preflight", 1, EventKind.PREFLIGHT
    )
    state = advance(planned, event, target=case.target, clock=tick)
    if role is Role.FUNDAMENTAL:
        return _fundamental_case(monkeypatch, manifest, case, tick, cancelled)
    if role is Role.TECHNICAL:
        return _technical(monkeypatch, state)
    return _risk(monkeypatch, state, risk_status)


def _financial_and_filing(
    tool: object, target: object, args: object, cutoff: object
) -> ReadRows:
    if isinstance(args, FilingArgs):
        filing = replace(
            _filing(),
            issuer_cik=CIK,
            pit_status="pit_eligible",
            available_at=CUTOFF,
        )
        provenance = replace(
            _source(filing), known_at=CUTOFF, pit_status="pit_eligible"
        )
        return ReadRows((filing,), (provenance,))
    rows = _financial_rows("known")
    fact = rows.rows[0]
    assert isinstance(fact, FinancialPeriodRow)
    return replace(
        rows, rows=(replace(fact, filing_observation_id="filing-obs"),)
    )


def _fundamental_case(
    monkeypatch: pytest.MonkeyPatch,
    manifest: RunManifest,
    case: EvaluationCase,
    tick: CLOCK,
    cancelled: Callable[[], bool],
) -> SpecialistHandoff:
    monkeypatch.setattr(gateway, "_read_tool", _financial_and_filing)
    query = FundamentalQuery(
        (ConceptSelection(Concept.DILUTED_EPS),),
        filings=(FilingArgs(form="10-Q", revision_id="file-rev"),),
    )
    result = interpret_fundamentals(
        manifest,
        case.target,
        InterpretationRequest(query, _fundamental_config(manifest)),
        EvaluationSpecialistModel(),
        clock=tick,
        cancelled=cancelled,
    )
    return SpecialistHandoff(Role.FUNDAMENTAL, result)


def _fundamental_config(manifest: RunManifest) -> ModelConfig:
    return ModelConfig(
        manifest.model_id,
        FUNDAMENTAL_PROMPT,
        1,
        manifest.policy.call_timeout_ms,
        256,
    )


def _operations(
    monkeypatch: pytest.MonkeyPatch, manifest: RunManifest
) -> tuple[SpecialistOperation, ...]:
    versions = (
        (Role.FUNDAMENTAL, "2b-v1", FUNDAMENTAL_PROMPT),
        (Role.TECHNICAL, "3b-v1", TECHNICAL_PROMPT),
        (Role.RISK, "5b-v1", "none"),
    )
    return tuple(
        SpecialistOperation(
            role,
            _role_manifest(manifest, role, calculator, prompt),
            partial(_operation, monkeypatch, role),
        )
        for role, calculator, prompt in versions
    )


def _role_manifest(
    manifest: RunManifest, role: Role, calculator: str, prompt: str
) -> RunManifest:
    roles = (role, Role.TECHNICAL) if role is Role.RISK else (role,)
    return replace(
        manifest,
        request=replace(
            manifest.request, run_id=specialist_run_id(manifest, role)
        ),
        policy=replace(
            manifest.policy, allowed_roles=roles, max_critic_revisions=0
        ),
        calculator_version=calculator,
        prompt_id=prompt,
    )


def _certify(
    monkeypatch: pytest.MonkeyPatch,
    manifest: ExperimentManifest,
    inputs: BaselineInputs,
) -> tuple[ExperimentManifest, BaselineInputs]:
    case = manifest.opportunity("one")
    bound = manifest.run_manifest(case.case_id, Experiment.E3)
    refs = set(case.references)
    for item in _operations(monkeypatch, bound):
        handoff = item.run(item.manifest, case, clock, lambda: False)
        assert handoff.execution.result.findings, (
            handoff.execution.result.stop_reason,
            handoff.execution.result.trace,
        )
        refs.update(handoff.execution.result.references)
        if item.role is Role.RISK:
            inputs = _stakeholders(inputs, handoff)
    case = replace(case, references=tuple(refs), inputs_digest=inputs.digest)
    return replace(manifest, cases=(case,)), inputs


def _stakeholders(
    inputs: BaselineInputs, handoff: SpecialistHandoff
) -> BaselineInputs:
    snapshot = inputs.risk
    assert snapshot.portfolio and snapshot.market and snapshot.sectors
    stamps = tuple(
        EvidenceStamp(ref, ref.known_at)
        for ref in sorted(
            handoff.execution.result.references,
            key=lambda row: row.raw_payload_id or "",
        )
    )
    return replace(
        inputs,
        risk=replace(
            snapshot,
            portfolio=replace(snapshot.portfolio, stamp=stamps[0]),
            market=replace(snapshot.market, stamp=stamps[1]),
            sectors=replace(snapshot.sectors, stamp=stamps[2]),
        ),
    )


def _request(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[MultiAgentRequest, BaselineInputs]:
    from stock_radar_scenario import bind_fixture_identity

    bind_fixture_identity(monkeypatch)
    manifest, inputs = _fixture(monkeypatch)
    manifest, inputs = _certify(monkeypatch, _profile(manifest), inputs)
    operations = _operations(
        monkeypatch, manifest.run_manifest("one", Experiment.E3)
    )
    return (
        MultiAgentRequest(manifest, "one", inputs, _CONFIG, operations),
        inputs,
    )


def test_e3_runs_specialists_and_scores_the_published_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket.socket, "connect", _offline)
    request, inputs = _request(monkeypatch)
    result = run_multi_agent(request, DecisionModel(), clock=clock)
    assert result.decision.gate is not None
    assert result.decision.gate.status is Phase.PASS, result.interpretation
    assert tuple(row.role for row in result.handoffs) == (
        Role.FUNDAMENTAL,
        Role.TECHNICAL,
        Role.RISK,
    )
    assert (
        result.to_json()
        == run_multi_agent(request, DecisionModel(), clock=clock).to_json()
    )
    _assert_comparison(request.manifest, inputs, result.decision)


def test_e3_accepts_multiple_fundamental_claims_with_shared_locator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket.socket, "connect", _offline)
    monkeypatch.setattr(
        "test_evaluation_multi_agent.EvaluationSpecialistModel",
        _MultipleFundamentalClaims,
    )
    request, _ = _request(monkeypatch)
    result = run_multi_agent(request, DecisionModel(), clock=clock)
    handoff = next(
        row for row in result.handoffs if row.role is Role.FUNDAMENTAL
    )
    finding = handoff.execution.result.findings[0]
    assert len(finding.evidence_ids) == 2
    source_map = dict(handoff.execution.artifact.sources)
    records = [source_map[key] for key in finding.evidence_ids]
    assert {source.source_locator for source in records} == {"0"}
    assert len({source.source_record_key for source in records}) == 2
    assert result.interpretation.readiness.status.value == "ready"


def _ready_e3_bundle(
    monkeypatch: pytest.MonkeyPatch,
) -> DecisionEvidenceBundle:
    monkeypatch.setattr(socket.socket, "connect", _offline)
    request, _ = _request(monkeypatch)
    result = run_multi_agent(request, DecisionModel(), clock=clock)
    readiness = result.interpretation.readiness
    assert readiness is not None and readiness.bundle is not None
    return readiness.bundle


def test_revision_check_rejects_missing_record_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "test_evaluation_multi_agent.EvaluationSpecialistModel",
        _MultipleFundamentalClaims,
    )
    bundle = _ready_e3_bundle(monkeypatch)
    row = bundle.specialists[0]
    sources = tuple(
        (evidence_id, replace(source, source_record_key=None))
        for evidence_id, source in row.provenance
    )
    changed = replace(row, provenance=sources)
    invalid = replace(bundle, specialists=(changed, *bundle.specialists[1:]))
    with pytest.raises(synthesis._Rejected) as error:
        synthesis._check_references(invalid)
    assert error.value.reason is ReadinessReason.REVISION_CONFLICT


def test_revision_check_rejects_competing_technical_price_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = _ready_e3_bundle(monkeypatch)
    index = next(
        i
        for i, row in enumerate(bundle.specialists)
        if row.role is Role.TECHNICAL
    )
    row = bundle.specialists[index]
    ref = row.references[0]
    source = dict(row.provenance)[ref.evidence_id]
    revised_ref = replace(
        ref, evidence_id="alternate-price-revision", revision_id="other"
    )
    revised_source = replace(
        source, revision_id="other", source_revision_fingerprint="b" * 64
    )
    changed = replace(
        row,
        references=(*row.references, revised_ref),
        provenance=(
            *row.provenance,
            (revised_ref.evidence_id, revised_source),
        ),
    )
    specialists = (
        *bundle.specialists[:index],
        changed,
        *bundle.specialists[index + 1 :],
    )
    conflicting = replace(bundle, specialists=specialists)
    with pytest.raises(synthesis._Rejected) as error:
        synthesis._check_references(conflicting)
    assert error.value.reason is ReadinessReason.REVISION_CONFLICT


def _assert_comparison(
    manifest: ExperimentManifest,
    inputs: BaselineInputs,
    decision: FrozenDecision,
) -> None:
    book = OutcomeBook(manifest.digest, (_outcome(manifest, "one"),))
    report = compare_experiments(
        manifest,
        book,
        e1=(run_baseline(manifest, "one", inputs).decision,),
        e2=(_run(manifest, inputs, GeneralistModel()).decision,),
        e3=(decision,),
    )
    assert report.e1.results[0].trade == report.e2.results[0].trade
    assert report.e3.summary.trade_count == 1
    assert report.e3.results[0].trade == report.e1.results[0].trade
    assert report.e3.summary.directional_accuracy == Decimal(1)
    assert report.e3.summary.cumulative_return == Decimal(".088")


@pytest.mark.parametrize(
    ("status", "issue"),
    [
        (RiskStatus.VETO, DecisionIssue.RISK_VETO),
        (RiskStatus.ABSTAIN, DecisionIssue.RISK_UNAVAILABLE),
        (RiskStatus.ERROR, DecisionIssue.RISK_ERROR),
    ],
)
def test_e3_risk_blocks_before_decision_model(
    monkeypatch: pytest.MonkeyPatch, status: RiskStatus, issue: DecisionIssue
) -> None:
    request = _risk_request(monkeypatch, status)
    model = DecisionModel()
    result = run_multi_agent(request, model, clock=clock)
    assert not model.calls and result.decision.issue is issue
    assert result.decision.gate and result.decision.gate.proposal is None


def _risk_request(
    monkeypatch: pytest.MonkeyPatch, status: RiskStatus
) -> MultiAgentRequest:
    request, _ = _request(monkeypatch)
    manifest = request.manifest
    if status is RiskStatus.VETO:
        manifest = replace(
            manifest, risk_policy=_tight_exposure_policy(manifest.risk_policy)
        )
    operations = _operations(
        monkeypatch, manifest.run_manifest("one", Experiment.E3)
    )
    risk = replace(
        operations[-1],
        run=partial(_operation, monkeypatch, Role.RISK, risk_status=status),
    )
    return replace(
        request, manifest=manifest, specialists=(*operations[:-1], risk)
    )


def test_uncertified_fundamental_never_reaches_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request, _ = _request(monkeypatch)
    request = _without_sec(monkeypatch, request)
    model = DecisionModel()
    result = run_multi_agent(request, model, clock=clock)
    assert not model.calls and result.decision.gate
    assert result.decision.gate.proposal is None
    assert (
        result.handoffs[0].execution.result.stop_reason
        is StopReason.INVALID_EVIDENCE
    )


def test_decision_model_failure_preserves_specialist_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request, _ = _request(monkeypatch)
    result = run_multi_agent(request, DecisionModel("timeout"), clock=clock)
    assert result.decision.issue is DecisionIssue.EXECUTION_FAILURE
    assert result.decision.gate and result.decision.gate.proposal is None
    assert len(result.handoffs) == 3


def _without_sec(
    monkeypatch: pytest.MonkeyPatch, request: MultiAgentRequest
) -> MultiAgentRequest:
    case = request.manifest.opportunity("one")
    case = replace(
        case,
        references=tuple(
            ref for ref in case.references if ref.source_id != "sec_edgar"
        ),
    )
    manifest = replace(request.manifest, cases=(case,))
    return replace(
        request,
        manifest=manifest,
        specialists=_operations(
            monkeypatch, manifest.run_manifest("one", Experiment.E3)
        ),
    )


def test_e3_rejects_future_case_evidence_before_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request, _ = _request(monkeypatch)
    (case,) = request.manifest.cases
    first, *others = case.references
    future = replace(first, known_at=case.as_of + timedelta(seconds=1))
    case = replace(case, references=(future, *others))
    model = DecisionModel()
    with pytest.raises(ContractError, match="invalid E3 historical evidence"):
        run_multi_agent(
            replace(
                request, manifest=replace(request.manifest, cases=(case,))
            ),
            model,
            clock=clock,
        )
    assert not model.calls


def test_e3_cancellation_precedes_specialist_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request, _ = _request(monkeypatch)
    model = DecisionModel()
    result = run_multi_agent(
        request, model, clock=clock, cancelled=lambda: True
    )
    assert not result.handoffs and not model.calls
    assert (
        result.interpretation.execution.result.stop_reason
        is StopReason.CANCELLED
    )
