# Part D — supplementary E3 evaluation evidence

The E3 acceptance run remains the primary demonstration. The complete exported probe audits are `e3_factory_abstain_probe.json` and `e3_factory_challenge_probe.json`.

| Scenario/input | Expected behavior | Actual decision, risk, gate, stop | Evaluation outcome | Expected behavior satisfied? |
|---|---|---|---|---|
| Primary `accept` (see `execution_audit.json`): certified synthetic AAPL case with complete E3 path | Actionable decision after available evidence validates and risk passes | BUY, 10; PASS; `gate_passed`; `gate_passed` | Scored, 1/1 covered, return 0.088 (synthetic) | Yes |
| E3 `stock_radar_scenario:abstain`; factory Critic disposition is inconclusive; E3 excludes Critic | No Critic execution; normal E3 route | BUY, 10; risk `pass`; gate and stop `gate_passed`; no Critic handoff | Scored, coverage 1, return 0.088 | E3 invariance: yes; abstention: not demonstrated |
| E3 `stock_radar_scenario:challenge`; factory Critic disposition is challenge; E3 excludes Critic | No Critic execution; normal E3 route | BUY, 10; risk `pass`; gate and stop `gate_passed`; no Critic handoff | Scored, coverage 1, return 0.088 | E3 invariance: yes; challenge: not demonstrated |
| Existing insufficient-availability Decision test | Abstain before model/proposal; expose missing evidence | Decision ABSTAIN; risk unavailable/not reached; no actionable gate pass; stop `retrieval_only`; no proposal/model call | Not scored; targeted test passed (1) | Yes |
| Existing E3 risk-veto guard test | Block Decision inference and proposal on veto | Decision blocked before inference; risk VETO; gate phase `abstain` and no actionable pass; stop `retrieval_only`; no proposal or model call | Not scored; E3 guard suite passed (3 parameter cases) | Yes |

## Interpretation and limits

The `abstain` and `challenge` factory names do not provide E3 uncertainty or Critic scenarios. The factory parameter controls the E4 Critic response; E3 policy excludes Critic and sets zero revisions. Both E3 probes therefore execute the same BUY path as the primary case. They are included to document the boundary, not as positive abstention/challenge results.

E3 does have existing lower-level controls for uncertainty and safety. The missing-availability Decision test abstains before model invocation. The specialist risk-veto test blocks the Decision model, records no proposal, and returns a blocked finding. These are component-level tests, not full application runs, so no independent OutcomeBook scoring is available for them.

An exploratory combined Decision test batch returned 4 failures and 4 passes. The failures occurred in existing test setup: `_risk` raised `IndexError` at `received[0]` before the behavioral assertions. Separate unknown-availability and E3 multi-agent risk-guard tests passed. No production code, fixture, validator, or expected result was changed.

The additional evidence supports controlled fail-closed behavior at the Decision and E3 multi-agent boundaries, but does not establish a full, scored E3 abstention or risk-veto workflow. Building such an end-to-end scenario would require a new scenario fixture; it was not added under this evaluation-only scope.

## Primary audit/log consistency

`execution_audit.json` and `execution.log` share Risk certification run ID `ccb13d1ac89e64b78d6eeb50e9a8f328d7995811045d06a9425004b1710480f2`, action BUY, and evaluator return 0.088. Their top-level digests differ because the console summary digest and export artifact digest cover different representations; they are from the same execution.
