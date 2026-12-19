# ValuePilot Assessment — INIT-101

**Decision:** `conditional_accept` · **Outcome state:** `partially_realized` · **Confidence:** 0.53 · **Attribution:** contribution
**Primary metric:** `onboarding_completion_pct` · **Accountable owner:** VP Product · **Decision status:** recorded
**Net realized value:** 5,500 · **ROI:** 11.83%
**Composite value score:** 0.64

## 1. Value realization

| Metric | Baseline | Actual | Target | Improvement | Target progress |
|---|---:|---:|---:|---:|---:|
| onboarding_completion_pct | 62 | 70 | 72 | 8 % | 0.8 |
| activation_rate_pct | 48 | 55 | 56 | 7 % | 0.88 |
| time_to_activation_days | 3.2 | 2.7 | 2.4 | 0.5 days | 0.62 |
| support_tickets_per_month | 1,200 | 1,080 | 1,000 | 120 tickets | 0.6 |
| feature_engagement_pct | 0 | 18 | 18 | 18 % | 1 |
| security_incidents | 0 | 0 | 0 | 0 incidents | — |
| p95_page_latency_ms | 1,100 | 1,090 | 1,100 | 10 ms | — |

## 2. Decision and rationale

- Part of the intended value was realized; material outcomes remain incomplete.
- Value is supported, but material challenge findings remain open and are accepted only with follow-up conditions:
- F1: Scope changed beyond the approved plan: social login option (unplanned scope).
- F2: Attribution method 'difference_in_differences' claims a causal design, but no valid experiment with evidence is recorded.
- F3: No segment breakdown: the effect on the target segment 'self-serve SMB' is unverified.

**Follow-ups**

- Close the remaining outcome gap and re-assess.
- Confirm the added scope is aligned to the objective or remove it from the value claim; log an approved scope change.
- Run a holdout/control experiment or difference-in-differences analysis to separate the effect from confounders.
- Add segment-level instrumentation and report outcomes for the target segment.

## 3. Challenge findings

| ID | Severity | Agent | Evidence | Resolved | Accepted with condition | Finding |
|---|---|---|---|---|---|---|
| F1 | material | execution | EV-3 | False | True | Scope changed beyond the approved plan: social login option (unplanned scope). |
| F2 | material | challenge | EV-1, EV-4 | False | True | Attribution method 'difference_in_differences' claims a causal design, but no valid experiment with evidence is recorded. |
| F3 | material | challenge | EV-1, EV-4 | False | True | No segment breakdown: the effect on the target segment 'self-serve SMB' is unverified. |

## 4. Independent verification

Status: **pass**

| Check | Status | Detail |
|---|---|---|
| V1 calculation_consistency | pass | Independently recomputed deltas and outcome state match reported values. |
| V2 source_provenance | pass | All observations carry source and timestamp. |
| V3 measurement_window | pass | Post-release observations fall after the release date. |
| V4 contract_approved | pass | Measurement contract is approved and versioned. |
| V5 contract_owner | pass | Contract has an accountable owner. |
| V6 no_retroactive_redefinition | pass | Success criteria were not changed after release. |
| V7 data_freshness | pass | Observations are within freshness limits. |
| V8 observations_complete | pass | All contracted metrics have observations. |
| V9 evidence_supports_claim | pass | Evidence exists for each outcome metric. |

## 5. Refinements

- (F1) Confirm the added scope is aligned to the objective or remove it from the value claim; log an approved scope change.
- (F2) Run a holdout/control experiment or difference-in-differences analysis to separate the effect from confounders.
- (F3) Add segment-level instrumentation and report outcomes for the target segment.

## 6. Agent performance feedback

| Agent | Status | Confidence | Cost (USD) | Findings |
|---|---|---:|---:|---:|
| understanding | complete | 0.95 | 0 | 1 |
| decomposition | complete | 0.85 | 0 | 4 |
| planning | complete | 0.9 | 0 | 2 |
| execution | complete | 0.85 | 0 | 3 |
| attribution | complete | 0.53 | 0 | 8 |
| challenge | complete | 0.75 | 0 | 2 |
| refinement | complete | 0.7 | 0 | 2 |
| verification | complete | 0.95 | 0 | 9 |
| final_gate | complete | 0.9 | 0 | 7 |

Plan accuracy: 0.8 · Refinement iterations: 1 · Verified outcome: False

## 7. Audit trail

- `workflow` · started · {"scenario": "onboarding-2026", "initiative": "INIT-101"}
- `understand` · agent_started · {"agent": "understanding", "instance": "understanding#896565ff"}
- `understand` · agent_completed · {"agent": "understanding", "status": "complete", "confidence": 0.95, "findings": 1, "recommendation": "proceed_to_decompose"}
- `decompose` · agent_started · {"agent": "decomposition", "instance": "decomposition#fb498ec7"}
- `decompose` · agent_completed · {"agent": "decomposition", "status": "complete", "confidence": 0.85, "findings": 4, "recommendation": "proceed_to_plan"}
- `plan` · agent_started · {"agent": "planning", "instance": "planning#8b48353c"}
- `plan` · agent_completed · {"agent": "planning", "status": "complete", "confidence": 0.9, "findings": 2, "recommendation": "proceed"}
- `plan` · gate_passed · {"contract_version": 2}
- `execute` · agent_started · {"agent": "execution", "instance": "execution#e262d7be"}
- `execute` · agent_completed · {"agent": "execution", "status": "complete", "confidence": 0.85, "findings": 3, "recommendation": "proceed_to_attribution"}
- `execute` · gate_passed · {"ladder": {"completed": 5, "accepted": 5, "released": 5, "available_to_customers": 4, "used": 4, "producing_outcomes": true}}
- `execute` · agent_started · {"agent": "attribution", "instance": "attribution#855fd8c6"}
- `execute` · agent_completed · {"agent": "attribution", "status": "complete", "confidence": 0.53, "findings": 8, "recommendation": "proceed_to_challenge"}
- `challenge` · agent_started · {"agent": "challenge", "instance": "challenge#b72c69cd"}
- `challenge` · agent_completed · {"agent": "challenge", "status": "complete", "confidence": 0.75, "findings": 2, "recommendation": "return_for_refinement"}
- `challenge` · gate_returned_for_refinement · {"material": 3, "iteration": 1}
- `refine` · agent_started · {"agent": "refinement", "instance": "refinement#cc1fb2fe"}
- `refine` · agent_completed · {"agent": "refinement", "status": "complete", "confidence": 0.7, "findings": 2, "recommendation": "apply_refinements_and_reassess"}
- `verify` · agent_started · {"agent": "verification", "instance": "verification#75fef98b"}
- `verify` · agent_completed · {"agent": "verification", "status": "complete", "confidence": 0.95, "findings": 9, "recommendation": "proceed_to_final_gate"}
- `final_gate` · agent_started · {"agent": "final_gate", "instance": "final_gate#4dfcf0e8"}
- `final_gate` · agent_completed · {"agent": "final_gate", "status": "complete", "confidence": 0.9, "findings": 7, "recommendation": "conditional_accept"}
- `final_gate` · decision_recorded · {"disposition": "conditional_accept", "outcome_state": "partially_realized", "requires_human_approval": false, "version": 2}
- `learning` · agent_started · {"agent": "agent_performance", "instance": "agent_performance#10654814"}
- `learning` · agent_completed · {"agent": "agent_performance", "status": "complete", "confidence": 0.6, "findings": 4, "recommendation": "feed_outcome_to_agent_learning_loop"}
