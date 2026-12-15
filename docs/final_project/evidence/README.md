# Experimental evidence and audit guide

Original JSON files in this directory are preserved. Newly reproduced offline artifacts are in [analysis/offline_controlled](../analysis/offline_controlled); the [policy study](../analysis/policy_comparison/comparison.md) is separate. Final hosted runs are indexed in [openai](../openai/README.md). Earlier failed raw audits are absent from this checkout. Failure observations in the paper come from the prior read-only diagnostic investigation, not newly inspected raw files. This limits independent reproduction of the failure history.

| Study | Mode / reproduction | Evidence | Observed result | Interpretation |
|---|---|---|---|---|
| Four architectures | `make experiments` | [controlled suite](../analysis/offline_controlled) | 3/6 unanimous, 4/6 coverage each | Scripted architecture demonstration |
| Risk veto / missing technical | Same suite | risk_veto.json / missing_technical.json in controlled suite | All abstain | Mandatory boundary holds |
| Critic intervention | Same suite | conflicting_critic.json in controlled suite | E3 BUY, E4 HOLD | Actual controlled revision |
| Portfolio actions | Same suite | portfolio_*.json in controlled suite | Authorized supplied intents | No autonomous quantity optimization |
| Updated policy | `python tests/agents/run_policy_study.py NEW_DIR` with PYTHONPATH=src:tests/agents | [policy comparison](../analysis/policy_comparison/comparison.json) | 18/22 recommendations | Interpreter/policy confounding |
| External inference | Recorded; no rerun required | [final six](../openai) | BUY, BUY, HOLD, HOLD, AVOID, TRIM | Unequal inputs; five live runs |
| Historical data | Read-only SQL; private database not packaged | [derived summary](../analysis/verified_results.json) | 2590 assumed-PIT prices | Research availability is not certification |

## Audit traversal

Start with `execution.request`, `manifest`, `scenario`, and `status`. For each `executions[]` row inspect `handoffs`, `interpretation` (E3), or `revision.request.original` (E4). Check `readiness.status`, specialist findings and evidence references, `decision.risk.status/checks/violations`, model-selected claims, `decision.explanation.primary_reason`, and `decision.gate.status/stop_reason`.

E4 review lives under `revision.request.critique`: inspect preparation eligibility, whether `execution` exists, review outcome, revision status, audit revision_count and any attempt. Never infer execution from a filename. Evidence IDs, run IDs and digests establish scope and provenance; differing run identities are not necessarily substantive outcome changes.

Frozen decisions appear in scores or portfolio transitions before evaluation. Inspect evaluator results separately; ABSTAIN may be valid, while malformed output and budget exhaustion are operational failures. A passing gate establishes authorization, not predictive correctness. Actual `model_diagnostic.input_tokens/output_tokens/elapsed_ms` differs from reserved workflow tokens. Deduplicate diagnostics by request_id.

## Research traceability

| Question | Experiment / metric | Evidence | Paper |
|---|---|---|---|
| RQ1 architectures | Six scenarios; pairwise agreement | controlled suite and verified_results.json | IV–V |
| RQ2 disagreement | Mixed EPS/momentum cases | strong_eps_weak_momentum.json; weak_eps_strong_momentum.json | IV–V |
| RQ3 Critic | Executed reviews and revision count | conflicting_critic.json; final E4 audits | IV–V |
| RQ4 constraints | Veto, missing evidence, invalid output | controlled suite, policy study, earlier failure audits | III–V |

The synthetic 8.8% outcome uses (118.80−101)×10−2 = $176 net profit on $2000, not historical investment performance.
