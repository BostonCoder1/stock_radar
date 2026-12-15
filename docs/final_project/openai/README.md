# Final recorded executions

These are authentic recorded runs. E1 is deterministic; the other five use hosted inference. Reviewing these files makes no provider calls. Scenario names do not determine Critic behavior.

| Artifact | Action | Risk | Gate | Critic | Revisions | Exposed input/output tokens | Call seconds |
|---|---|---|---|---|---:|---:|---:|
| [E1_baseline.json](E1_baseline.json) | BUY | pass | pass | not in arm | 0 | not applicable | not applicable |
| [E2_generalist.json](E2_generalist.json) | BUY | pass | pass | not in arm | 0 | 453/125 | 8.82 |
| [E3_multi_agent.json](E3_multi_agent.json) | HOLD | pass | pass | not in arm | 0 | 1120/690 | 8.806 |
| [E4_challenge.json](E4_challenge.json) | AVOID | pass | pass | accept | 0 | 1180/585 | 6.955 |
| [E4_critic.json](E4_critic.json) | HOLD | pass | pass | abstain | 0 | 1174/817 | 11.251 |
| [E4_portfolio_trim.json](E4_portfolio_trim.json) | TRIM | pass | pass | accept | 0 | 1141/774 | 11.179 |

Each live artifact exposes one unique provider diagnostic, deduplicated by response ID. This is not complete workflow accounting. Critic execution exists in the E4 records, but separate measured Critic provider usage is unavailable. Do not sum these values as total workflow latency or infer zero cost for unmeasured calls.

## Worked example: portfolio reduction

`E4_portfolio_trim.json → execution.executions[0]` records READY evidence, Risk PASS, a supplied TRIM order of seven shares from twenty owned/sellable shares, a validated TRIM proposal, Critic acceptance, zero revisions, and a passing frozen final decision. The evaluator replays that decision separately. The model selected the permitted intent, not an independently optimized quantity.

## Comparability and uncertainty

E1/E2 use the established acceptance factory. E3/E4 use research-v1 policy-specific preparation. BUY versus HOLD cannot isolate architecture effects. E4_challenge was accepted without a challenge. E4_critic was inconclusive and retained HOLD. The policy is evidence-balanced-research-v1 and its compact transport is decision-research-wire-v2.

Earlier failed raw audits are absent from this final checkout; their prior diagnostic observations cannot be independently re-audited from this package. Raw malformed replies were not captured, so their exact invalid fields remain unknown. See [analysis](../analysis/verified_results.json) and [paper](../report/Suman_Gautam_Stock_Radar.pdf).
