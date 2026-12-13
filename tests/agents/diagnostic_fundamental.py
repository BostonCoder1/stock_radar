"""Construct an isolated long-deadline manifest for local diagnostics."""

from dataclasses import replace

from stock_radar.agents.evaluation.contracts import (
    ArmProtocol,
    ExperimentManifest,
)
from stock_radar.agents.harness.contracts import (
    Experiment,
    Role,
    RunManifest,
    RunPolicy,
)
from stock_radar.agents.tools.contracts import fingerprint


DIAGNOSTIC_VERSION = "local-fundamental-diagnostic-v1"
CALL_TIMEOUT_MS = 90000
TOTAL_WALL_MS = 120000


def diagnostic_manifest(
    source: ExperimentManifest, case_id: str
) -> RunManifest:
    """Return a newly identified E4 manifest with a bounded call budget."""
    return diagnostic_experiment(source).run_manifest(case_id, Experiment.E4)


def diagnostic_experiment(source: ExperimentManifest) -> ExperimentManifest:
    """Return the validated shared-policy experiment for the diagnostic."""
    arms = tuple(_diagnostic_arm(row) for row in source.arms)
    return replace(source, code_version=DIAGNOSTIC_VERSION, arms=arms)


def _diagnostic_arm(arm: ArmProtocol) -> ArmProtocol:
    """Copy the E4 arm and authorize its diagnostic runtime budget."""
    return replace(
        arm,
        model="qwen2.5:1.5b" if arm.arm is Experiment.E4 else arm.model,
        policy=_diagnostic_policy(arm),
    )


def _diagnostic_policy(arm: ArmProtocol) -> RunPolicy:
    timeout = (
        CALL_TIMEOUT_MS
        if arm.arm is Experiment.E4
        else arm.policy.call_timeout_ms
    )
    return replace(
        arm.policy,
        policy_id="diagnostic-fundamental-v1",
        version=DIAGNOSTIC_VERSION,
        max_wall_ms=TOTAL_WALL_MS,
        call_timeout_ms=timeout,
    )


def fundamental_manifest(manifest: RunManifest) -> RunManifest:
    """Derive the authorized Fundamental-only identity from diagnostic E4."""
    return replace(
        manifest,
        request=replace(
            manifest.request,
            run_id=fingerprint((manifest.request.run_id, Role.FUNDAMENTAL)),
        ),
        policy=replace(
            manifest.policy,
            allowed_roles=(Role.FUNDAMENTAL,),
            max_critic_revisions=0,
        ),
        calculator_version="2b-v1",
        prompt_id="fundamental-2d-v1",
    )
