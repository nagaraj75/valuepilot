"""The ten ValuePilot agents (PRD section 7).

Each agent is deterministic by default and may add LLM narration that never
changes a number, finding severity, or status. Agents that judge other agents'
work (Challenge, Verify, Final Gate) are always separate instances, recorded
with unique instance ids so the orchestrator can prove independence.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from .llm import LLM
from .models import (
    AgentOutput,
    Finding,
    Metric,
    Run,
    Scenario,
    new_instance,
)
from .value import (
    classify_outcome,
    compute_delta,
    financial_value,
    guardrail_breached,
    mean,
    observed,
)


def _clip(value: float, low: float = 0.05, high: float = 0.95) -> float:
    return round(max(low, min(high, value)), 2)


def _add_finding(
    run: Run,
    agent: str,
    severity: str,
    message: str,
    criterion: str = "",
    evidence_ids: list[str] | None = None,
) -> Finding:
    finding = Finding(
        id=f"F{len(run.findings) + 1}",
        agent=agent,
        severity=severity,
        message=message,
        criterion=criterion,
        evidence_ids=list(evidence_ids or []),
    )
    run.findings.append(finding)
    return finding


def _deltas(s: Scenario) -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[Any]] = {}
    for o in s.observations:
        grouped.setdefault(o.metric, []).append(o)
    return {m.name: compute_delta(m, grouped.get(m.name, ())) for m in s.metrics}


def _primary(s: Scenario) -> Metric | None:
    name = s.contract.get("primary_metric")
    return s.metric(name) if name else None


def _article(category: str) -> str:
    return "an" if category[:1].lower() in "aeiou" else "a"


class BaseAgent:
    name = "base"
    stage = "base"

    def __init__(self, llm: LLM | None = None) -> None:
        self.llm = llm or LLM()
        self.instance = new_instance(self.name)

    def _out(
        self,
        *,
        task: str,
        method: str,
        findings: list[str],
        data: dict[str, Any],
        evidence_ids: list[str] | None = None,
        confidence: float = 0.5,
        limitations: list[str] | None = None,
        risks: list[str] | None = None,
        recommendation: str = "",
        status: str = "complete",
        traceability: list[str] | None = None,
    ) -> AgentOutput:
        narrative = self.llm.narrative(
            self.name,
            {"findings": findings, "data": data, "recommendation": recommendation},
        )
        if narrative:
            data = {**data, "narrative": narrative}
        return AgentOutput(
            agent=self.name,
            instance=self.instance,
            stage=self.stage,
            task=task,
            method=method,
            findings=findings,
            data=data,
            evidence_ids=evidence_ids or [],
            confidence=round(confidence, 2),
            limitations=limitations or [],
            risks=risks or [],
            recommendation=recommendation,
            status=status,
            traceability=traceability or [],
        )


# --------------------------------------------------------------------------
# 1. Business Context & Understanding
# --------------------------------------------------------------------------
class UnderstandingAgent(BaseAgent):
    name = "understanding"
    stage = "understand"

    def run(self, s: Scenario, run: Run) -> AgentOutput:
        o, p, i = s.objective, s.problem, s.initiative
        assumptions = {a["covers"]: a["text"] for a in s.context.get("assumptions", []) if a.get("approved")}

        gaps: list[str] = []
        if not o.get("statement"):
            gaps.append("objective statement")
        if not o.get("owner"):
            gaps.append("objective owner")
        if not o.get("approved"):
            gaps.append("objective approval")
        if not p.get("statement"):
            gaps.append("customer problem statement")
        if not p.get("validated"):
            gaps.append("customer problem validation")
        if not p.get("segment"):
            gaps.append("customer segment")
        if not (o.get("outcome_intent") or i.get("outcome_intent")):
            gaps.append("outcome intent (a deliverable is not an outcome)")

        unresolved = [g for g in gaps if g not in assumptions]
        applied = [f"{g}: {assumptions[g]}" for g in gaps if g in assumptions]

        conflicts = s.context.get("conflicting_objectives", [])
        severity = str(p.get("severity", "")).lower()
        frequency = p.get("frequency_per_month", p.get("frequency", 0)) or 0
        worth_solving = severity in ("high", "critical") or frequency >= 100

        confidence = 0.95 - 0.12 * len(gaps) - 0.05 * len(conflicts) - (0.15 if unresolved else 0)
        findings = []
        if unresolved:
            findings.append(f"Objective is not ready: missing {', '.join(unresolved)}.")
            _add_finding(
                run, self.name, "material",
                f"Understanding is incomplete: {', '.join(unresolved)}.",
                "Obtain the missing context or record an approved assumption.",
            )
        if conflicts:
            findings.append(f"Conflicting objectives detected: {'; '.join(conflicts)}.")
            _add_finding(run, self.name, "material", "Conflicting objectives: " + "; ".join(conflicts),
                         "Resolve objective priority with the accountable owner.")
        if not worth_solving:
            findings.append("Problem severity/frequency does not yet justify investment.")
        if applied:
            findings.append(f"Applied approved assumptions: {'; '.join(applied)}.")
        if not findings:
            findings.append(
                f"Objective '{o.get('statement')}' is approved, aligned to a validated "
                f"{p.get('segment')} problem, and worth solving."
            )

        return self._out(
            task="Establish business objective, customer problem, constraints, assumptions and success intent.",
            method="Completeness and alignment checks over objective, problem, and context inputs.",
            findings=findings,
            data={
                "problem_statement": o.get("statement"),
                "customer_problem": p.get("statement"),
                "segment": p.get("segment"),
                "strategic_alignment": "aligned" if o.get("statement") and p.get("statement") else "unlinked",
                "worth_solving": worth_solving,
                "outcome_intent": o.get("outcome_intent") or i.get("outcome_intent"),
                "deliverable_only": bool(i.get("deliverable")) and not (o.get("outcome_intent") or i.get("outcome_intent")),
                "assumptions_applied": applied,
                "open_questions": s.context.get("open_questions", []) + [f"Clarify {g}" for g in unresolved],
                "conflicts": conflicts,
            },
            evidence_ids=[e.id for e in s.evidence if e.kind in ("feedback", "analytics")],
            confidence=_clip(confidence),
            limitations=["Context is limited to supplied inputs; no live customer interviews were conducted."] if unresolved else [],
            risks=["Proceeding on an ambiguous objective risks solving the wrong problem."] if unresolved else [],
            recommendation="proceed_to_decompose" if not unresolved else "clarify_before_proceeding",
            status="complete" if not unresolved else "awaiting_review",
            traceability=[s.objective.get("id", "objective")],
        )


# --------------------------------------------------------------------------
# 2. Outcome Decomposition
# --------------------------------------------------------------------------
class DecompositionAgent(BaseAgent):
    name = "decomposition"
    stage = "decompose"

    def run(self, s: Scenario, run: Run) -> AgentOutput:
        primary = _primary(s)
        outcome_metrics = [m for m in s.metrics if m.is_value_metric]
        activity_metrics = [m for m in s.metrics if not m.is_value_metric]

        if primary is None:
            message = "No primary success metric is defined in the measurement contract."
            _add_finding(run, self.name, "critical", message,
                         "Name a customer or business outcome as the primary metric.",
                         [e.id for e in s.evidence if e.kind in ("analytics", "feedback")])
        elif not primary.is_value_metric:
            message = (
                f"Primary metric '{primary.name}' is {_article(primary.category)} {primary.category} metric. "
                "It measures activity, not customer or business value."
            )
            _add_finding(run, self.name, "critical", message,
                         "Replace the primary metric with a customer or business outcome.",
                         [e.id for e in s.evidence if e.kind in ("analytics", "feedback")])
        else:
            message = None

        hypotheses = []
        for m in s.metrics:
            if m.baseline is None or m.target is None:
                continue
            verb = "Increase" if m.direction == "up" else "Reduce"
            hypotheses.append({
                "metric": m.name,
                "category": m.category,
                "statement": f"{verb} {m.name.replace('_', ' ')} from {m.baseline} to {m.target} {m.unit}".strip(),
            })

        guardrails = [m.name for m in s.metrics if m.guardrail]
        leading = [m.name for m in outcome_metrics if primary and primary.category == "business_outcome" and m.category == "customer_outcome"]
        lagging = [m.name for m in outcome_metrics if m.category == "business_outcome"]

        findings = [f"{len(outcome_metrics)} outcome metric(s) and {len(activity_metrics)} activity metric(s) classified."]
        if message:
            findings.append(message)
        for name in guardrails:
            findings.append(f"Guardrail: {name} must not regress.")
        findings.append(
            "Activity metrics are explicitly excluded from the value score: "
            + (", ".join(m.name for m in activity_metrics) or "none")
            + "."
        )

        return self._out(
            task="Translate business intent into outcome hypotheses, metrics, guardrails and dependencies.",
            method="Metric classification, hypothesis construction, and guardrail/trade-off mapping.",
            findings=findings,
            data={
                "hypotheses": hypotheses,
                "outcome_metrics": [m.name for m in outcome_metrics],
                "activity_metrics": [m.name for m in activity_metrics],
                "leading_indicators": leading,
                "lagging_indicators": lagging,
                "guardrails": guardrails,
                "primary_valid": bool(primary and primary.is_value_metric),
                "dependencies": i_deps(s),
                "smallest_intervention": s.initiative.get("deliverable"),
            },
            evidence_ids=[e.id for e in s.evidence if e.kind in ("analytics", "feedback")],
            confidence=_clip(0.85 if primary else 0.4),
            limitations=["Metric links rely on the contract as supplied; no warehouse lineage check at this stage."],
            risks=["Output metrics can be gamed; guardrails must be monitored."] if guardrails else [],
            recommendation="proceed_to_plan" if primary else "define_primary_metric",
            status="complete" if primary else "blocked",
            traceability=[s.objective.get("id", "objective"), s.initiative.get("id", "initiative")],
        )


def i_deps(s: Scenario) -> list[str]:
    return list(s.initiative.get("dependencies", []))


# --------------------------------------------------------------------------
# 3. Value Strategy & Planning
# --------------------------------------------------------------------------
class PlanningAgent(BaseAgent):
    name = "planning"
    stage = "plan"
    REQUIRED = (
        "primary_metric", "baseline", "target", "window_days", "attribution_method",
        "guardrails", "failure_criteria", "owner", "approved",
    )

    def run(self, s: Scenario, run: Run) -> AgentOutput:
        c = s.contract
        missing = [key for key in self.REQUIRED if c.get(key) in (None, "", [])]
        approved = bool(c.get("approved"))
        primary = _primary(s)

        expected_impact = None
        if primary and primary.baseline is not None and primary.target is not None:
            gap = (primary.target - primary.baseline) if primary.direction == "up" else (primary.baseline - primary.target)
            expected_impact = round(gap, 4)

        risks: list[str] = []
        if c.get("attribution_method", "before_after") in ("before_after", "before-after", None):
            risks.append("before/after design cannot separate the effect from trend or seasonality.")
        if not s.context.get("instrumentation"):
            risks.append("no instrumentation plan; outcome may be unmeasurable after release.")
        if s.total_cost <= 0:
            risks.append("no cost estimate; value-per-cost cannot be assessed.")
        if expected_impact is not None and expected_impact <= 0:
            risks.append("target does not improve on baseline.")
        if (primary and primary.baseline in (None, 0)):
            risks.append("baseline is missing or zero, weakening relative improvement.")

        findings: list[str] = []
        if missing:
            findings.append(f"Measurement contract incomplete: missing {', '.join(missing)}.")
            _add_finding(run, self.name, "material" if approved else "critical",
                         f"Measurement contract is missing: {', '.join(missing)}.",
                         "Complete and approve the contract before execution.",
                         [e.id for e in s.evidence if e.kind in ("finance", "analytics")])
        else:
            findings.append("Measurement contract is complete and versioned.")
        if expected_impact is not None:
            findings.append(
                f"Expected impact on {primary.name}: {expected_impact:+g} {primary.unit} "
                f"over {c.get('window_days')} days at estimated cost {s.total_cost:,.0f}."
            )
        if s.total_cost <= 0:
            findings.append("No cost estimate was supplied; value-per-cost cannot be assessed.")
            _add_finding(run, self.name, "material",
                         "No cost estimate or investment assumptions were supplied.",
                         "Provide cost components (engineering, agent inference, cloud, maintenance, rework).",
                         [e.id for e in s.evidence if e.kind == "finance"])
        if not approved:
            findings.append("Contract is not approved; execution must not start.")

        if not approved or missing:
            recommendation, status = "delay_until_contract_approved", "awaiting_review"
        elif expected_impact is not None and expected_impact <= 0:
            recommendation, status = "reject_insufficient_expected_value", "rejected"
        else:
            recommendation, status = "proceed", "complete"

        return self._out(
            task="Size expected value, cost, time-to-value and measurement readiness; assemble the measurement contract.",
            method="Contract completeness gate, expected-impact calculation, cost aggregation, risk assessment.",
            findings=findings,
            data={
                "contract_version": c.get("version", 1),
                "contract_complete": not missing,
                "missing_fields": missing,
                "expected_impact": expected_impact,
                "primary_metric": c.get("primary_metric"),
                "costs": s.costs,
                "total_cost": s.total_cost,
                "measurement_window_days": c.get("window_days"),
                "attribution_method": c.get("attribution_method"),
                "risks": risks,
                "time_to_value_days": s.initiative.get("time_to_value_days"),
            },
            confidence=_clip(0.9 - 0.08 * len(missing) - (0 if approved else 0.2)),
            limitations=["Expected impact is the approved target gap; it is a plan, not evidence of realization."],
            risks=risks,
            recommendation=recommendation,
            status=status,
            traceability=[s.initiative.get("id", "initiative"), f"contract:v{c.get('version', 1)}"],
        )


# --------------------------------------------------------------------------
# 4. Execution Orchestration
# --------------------------------------------------------------------------
class ExecutionAgent(BaseAgent):
    name = "execution"
    stage = "execute"

    def run(self, s: Scenario, run: Run) -> AgentOutput:
        i = s.initiative
        work = i.get("work", [])
        releases = i.get("releases", [])

        # PRD: distinguish completed / accepted / released / available / used / producing outcomes.
        ladder = {
            "completed": len(work),
            "accepted": sum(1 for w in work if w.get("accepted")),
            "released": sum(1 for w in work if w.get("released")),
            "available_to_customers": sum(1 for w in work if w.get("exposed")),
            "used": sum(1 for w in work if w.get("used")),
            "producing_outcomes": len(s.observations) > 0,
        }
        deviations = list(i.get("scope_added", [])) + list(i.get("deviations", []))
        instrumentation_ok = bool(s.observations) and all(o.source for o in s.observations)

        findings: list[str] = [
            f"Execution ladder: {ladder['completed']} completed, {ladder['accepted']} accepted, "
            f"{ladder['released']} released, {ladder['available_to_customers']} available to customers, "
            f"{ladder['used']} used, outcomes {'observed' if ladder['producing_outcomes'] else 'not yet observed'}."
        ]
        if deviations:
            findings.append(f"Scope deviation from approved plan: {'; '.join(deviations)}.")
            _add_finding(run, self.name, "material",
                         f"Scope changed beyond the approved plan: {'; '.join(deviations)}.",
                         "Confirm the change is aligned to the objective or remove it from the value claim.",
                         [e.id for e in s.evidence if e.kind in ("release", "work")])
        if not instrumentation_ok:
            findings.append("Instrumentation is incomplete; outcome data cannot be trusted yet.")
            _add_finding(run, self.name, "material", "Instrumentation is missing or observations lack a source.",
                         "Ship the instrumentation and re-collect observations.",
                         [e.id for e in s.evidence if e.kind in ("release", "analytics")])
        if not releases:
            findings.append("No release is recorded; work is not yet available to customers.")
        else:
            findings.append(f"{len(releases)} release(s) recorded: " + ", ".join(
                f"{r.get('version', '?')} ({r.get('date', 'date unknown')})" for r in releases
            ) + ".")

        if not releases:
            findings.append("No release is recorded; work is not available to customers, so no outcome can be claimed.")
        elif ladder["completed"] and ladder["available_to_customers"] == 0:
            findings.append("Release exists but no work is recorded as exposed to customers.")
            _add_finding(run, self.name, "material",
                         "Release exists but no customer exposure is recorded.",
                         "Confirm customer availability and record exposure before measuring outcomes.",
                         [e.id for e in s.evidence if e.kind == "release"])
        status = (
            "complete"
            if releases and s.observations and (ladder["available_to_customers"] > 0 or ladder["completed"] == 0)
            else "awaiting_review"
        )
        return self._out(
            task="Track delivery against plan, collect release/exposure/instrumentation evidence, flag deviations.",
            method="Execution-ladder reconstruction from work items, releases and observations.",
            findings=findings,
            data={
                "ladder": ladder,
                "deviations": deviations,
                "instrumentation_ok": instrumentation_ok,
                "releases": releases,
                "exposure": i.get("exposure", {}),
                "observations_collected": len(s.observations),
                "observation_sources": sorted({o.source for o in s.observations if o.source}),
            },
            evidence_ids=[e.id for e in s.evidence if e.kind in ("release", "work")],
            confidence=_clip(0.9 - (0.15 if not instrumentation_ok else 0) - (0.05 * len(deviations))),
            limitations=["Shipped work is not counted as value; only cost and traceability are credited here."],
            risks=["Unapproved scope counted as outcome delivery inflates apparent value."] if deviations else [],
            recommendation="proceed_to_attribution" if instrumentation_ok else "complete_instrumentation",
            status=status,
            traceability=[s.initiative.get("id", "initiative")] + [r.get("version", "") for r in releases],
        )


# --------------------------------------------------------------------------
# 5. Value Attribution
# --------------------------------------------------------------------------
class AttributionAgent(BaseAgent):
    name = "attribution"
    stage = "execute"

    def run(self, s: Scenario, run: Run) -> AgentOutput:
        deltas = _deltas(s)
        method = s.contract.get("attribution_method", "before_after")
        experiments = [e for e in s.context.get("experiments", []) if e.get("valid") and e.get("evidence_id")]
        confounders = list(s.context.get("confounders", []))
        primary_name = s.contract.get("primary_metric")
        matched = next((e for e in experiments if e.get("metric") == primary_name), None)

        if matched and method in ("experiment", "holdout", "difference_in_differences", "did", "randomized"):
            kind, base = "causation", 0.85
        elif matched or method in ("difference_in_differences", "did", "synthetic_control"):
            kind, base = "contribution", 0.65
        else:
            kind, base = "correlation", 0.5

        adverse = [m.name for m in s.metrics if m.guardrail and guardrail_breached(deltas[m.name])]
        confidence = _clip(base + (0.08 if matched else 0) - min(0.3, 0.06 * len(confounders)), 0.1, 0.95)

        limitations: list[str] = []
        if kind == "correlation":
            limitations.append("No counterfactual/control group: the change cannot be separated from concurrent factors.")
        if confounders:
            limitations.append("Concurrent factors: " + "; ".join(confounders) + ".")
        if not matched:
            limitations.append("No valid experiment result was available for the primary metric.")

        findings = []
        for name, row in deltas.items():
            if row["actual"] is None:
                findings.append(f"{name}: no post-release observation yet.")
            elif row["improvement"] is None:
                findings.append(f"{name}: post-release value {row['actual']} exists but no pre-release baseline observation is available; not measurable.")
            else:
                findings.append(
                    f"{name}: {row['baseline']} -> {row['actual']} (improvement {row['improvement']:+g} {row['unit']}, "
                    f"target {row['target']}, progress {row['target_progress']})."
                )
        findings.append(f"Attribution method: {method}; assessed kind: {kind}; confidence {confidence}.")
        if adverse:
            findings.append(f"Guardrail deterioration observed: {', '.join(adverse)}.")
            for name in adverse:
                _add_finding(run, self.name, "critical",
                             f"Guardrail metric '{name}' breached its limit after release "
                             f"({deltas[name]['baseline']} -> {deltas[name]['actual']}, target {deltas[name]['target']}).",
                             "Halt the value claim and remediate the guardrail regression.",
                             [e.id for e in s.evidence if e.kind in ("analytics", "experiment")])

        primary_delta = deltas.get(primary_name, {}) if primary_name else {}
        outcome_state = (
            classify_outcome(_primary(s), primary_delta, kind, confidence)  # type: ignore[arg-type]
            if _primary(s)
            else "uncertain"
        )

        return self._out(
            task="Compare actual outcomes to baselines, assess confounders, and state attribution with confidence.",
            method="Baseline-vs-post comparison, confounder assessment, attribution-kind classification.",
            findings=findings,
            data={
                "deltas": deltas,
                "attribution_kind": kind,
                "confidence": confidence,
                "method": method,
                "confounders": confounders,
                "experiments_matched": len(experiments),
                "adverse_guardrails": adverse,
                "outcome_state": outcome_state,
                "limitations": limitations,
            },
            evidence_ids=[e.id for e in s.evidence if e.kind in ("analytics", "experiment", "finance")],
            confidence=confidence,
            limitations=limitations,
            risks=["Timing coincidence may be mistaken for impact."] if kind == "correlation" else [],
            recommendation="proceed_to_challenge" if not adverse else "escalate_guardrail_breach",
            status="complete",
            traceability=[s.initiative.get("id", "initiative"), "contract:v" + str(s.contract.get("version", 1))],
        )


# --------------------------------------------------------------------------
# 6. Business Value Challenge (independent)
# --------------------------------------------------------------------------
class ChallengeAgent(BaseAgent):
    name = "challenge"
    stage = "challenge"

    def run(self, s: Scenario, run: Run) -> AgentOutput:
        raised: list[Finding] = []
        primary = _primary(s)
        deltas = _deltas(s)
        experiments = [e for e in s.context.get("experiments", []) if e.get("valid") and e.get("evidence_id")]
        confounders = s.context.get("confounders", [])
        review_evidence = [e.id for e in s.evidence if e.kind in ("analytics", "experiment", "finance")]

        def flag(severity: str, message: str, criterion: str, evidence_ids: list[str] | None = None) -> None:
            raised.append(_add_finding(run, self.name, severity, message, criterion,
                                       evidence_ids if evidence_ids is not None else review_evidence))

        # 1. Vanity / activity metric presented as value
        if primary and not primary.is_value_metric:
            flag("critical",
                 f"'{primary.name}' is {_article(primary.category)} {primary.category} metric. Growth in activity is not verified customer or business value.",
                 "Redefine the primary metric as a customer or business outcome and re-baseline.")
        # 2. Objective and problem validity
        if not s.objective.get("approved"):
            flag("critical", "The business objective is not approved.", "Obtain objective approval from its owner.")
        if not s.problem.get("validated"):
            flag("material", "The customer problem is not validated with customer evidence.",
                 "Attach customer discovery or support-ticket evidence validating the problem.")

        # 3. Weak baseline
        baseline_days = s.context.get("baseline_period_days")
        if primary and (primary.baseline in (None, 0) or (baseline_days is not None and baseline_days < 14)):
            flag("material", "The baseline is missing, zero, or covers too short a period to be reliable.",
                 "Re-baseline over at least 14 days against a non-zero baseline and version the contract.")

        # 4. Unrealistic target
        if primary and primary.baseline and primary.target is not None:
            gap_pct = abs(primary.target - primary.baseline) / abs(primary.baseline) * 100
            if gap_pct > 50 and not experiments:
                flag("material",
                     f"Target implies a {gap_pct:.0f}% change with no experiment to justify the assumption.",
                     "Add a controlled experiment or lower the target to a defensible range.")

        # 5. Attribution strength: timing-only claims and untested confounders
        method = s.contract.get("attribution_method", "before_after")
        causal_methods = ("difference_in_differences", "did", "synthetic_control", "experiment", "holdout", "randomized")
        if not experiments and method not in causal_methods:
            detail = f" Concurrent factors: {'; '.join(confounders)}." if confounders else ""
            flag("material",
                 f"The improvement is timing-coincident with release and not separated from trend or confounders.{detail}",
                 "Run a holdout/control experiment or difference-in-differences analysis before claiming impact.")
        elif method in causal_methods and not experiments:
            flag("material",
                 f"Attribution method '{method}' claims a causal design, but no valid experiment with evidence is recorded.",
                 "Attach a valid experiment/holdout result with an evidence id, or downgrade the attribution claim.")
        elif confounders and method in causal_methods:
            flag("material",
                 f"Concurrent factors are not explicitly tested in the analysis: {'; '.join(confounders)}.",
                 "Report a sensitivity analysis showing the result holds when confounders are controlled.")

        # 6. Missing target segment
        segment = s.problem.get("segment")
        if segment and segment != "all":
            seen = {o.segment for o in s.observations}
            if seen <= {"all"}:
                flag("material",
                     f"No segment breakdown: the effect on the target segment '{segment}' is unverified.",
                     "Instrument segment-level reporting and re-assess per segment.")
            elif segment not in seen:
                flag("material", f"Target segment '{segment}' has no observations.",
                     "Collect observations for the target segment.")

        # 7. Guardrail gaming / negative externalities
        for m in s.metrics:
            if m.guardrail and guardrail_breached(deltas[m.name]):
                row = deltas[m.name]
                flag("critical",
                     f"Guardrail '{m.name}' breached its limit ({row['baseline']} -> {row['actual']}, target {row['target']}) while the initiative claimed success.",
                     "Remediate the guardrail regression; a value claim cannot stand on a breached constraint.")

        # 8. Cost justification
        net, _ = financial_value(s)
        if net is not None and net < 0:
            flag("material", f"Claimed benefit does not justify investment (net value {net:,.0f}).",
                 "Reduce cost or scope, or document a revised benefit case.")

        # 9. Counter-metric check: did engagement improve without a downstream outcome?
        outcomes = [m for m in s.metrics if m.is_value_metric and deltas[m.name]["improvement"] is not None]
        if primary and not primary.is_value_metric and outcomes:
            flag("material", "The primary metric is an activity metric; the contract does not measure customer or business value.",
                 "Promote a verified outcome metric to primary.")

        critical = [f for f in raised if f.severity == "critical"]
        material = [f for f in raised if f.severity == "material"]
        findings = [f"[{f.severity}] {f.message}" for f in raised] or [
            "No material weakness found in the metric, baseline, attribution, or guardrails."
        ]

        return self._out(
            task="Independently attack the value claim: vanity metrics, baselines, attribution, gaming, externalities, cost.",
            method="Rule-based adversarial review over raw scenario inputs; independent of producing agents.",
            findings=findings,
            data={
                "raised": [{"id": f.id, "severity": f.severity, "message": f.message, "criterion": f.criterion} for f in raised],
                "critical_count": len(critical),
                "material_count": len(material),
            },
            evidence_ids=[e.id for e in s.evidence if e.kind in ("analytics", "experiment", "finance")],
            confidence=0.75,
            limitations=["Adversarial review is only as good as the supplied evidence and contex."],
            risks=["Claim overstates realized value."] if raised else [],
            recommendation="return_for_refinement" if raised else "proceed_to_verification",
            status="complete",
            traceability=[s.initiative.get("id", "initiative")] + [f.id for f in raised],
        )


# --------------------------------------------------------------------------
# 7. Independent Verification (independent recomputation)
# --------------------------------------------------------------------------
class VerificationAgent(BaseAgent):
    name = "verification"
    stage = "verify"

    def run(self, s: Scenario, run: Run) -> AgentOutput:
        checks: list[dict[str, Any]] = []

        def check(check_id: str, name: str, ok: bool, detail: str, critical: bool = True) -> None:
            checks.append({
                "id": check_id, "check": name,
                "status": "pass" if ok else ("fail" if critical else "warn"),
                "detail": detail,
            })

        # Recomputed independently from raw observations without calling the
        # shared measurement helpers, so a bug there cannot hide itself.
        pre_by_metric: dict[str, list[float]] = {}
        post_by_metric: dict[str, list[float]] = {}
        for o in s.observations:
            if o.period == "pre":
                pre_by_metric.setdefault(o.metric, []).append(o.value)
            elif o.period == "post":
                post_by_metric.setdefault(o.metric, []).append(o.value)

        recomputed: dict[str, dict[str, Any]] = {}
        for m in s.metrics:
            pre_vals = pre_by_metric.get(m.name, [])
            post_vals = post_by_metric.get(m.name, [])
            pre = sum(pre_vals) / len(pre_vals) if pre_vals else m.baseline
            post = sum(post_vals) / len(post_vals) if post_vals else None
            row: dict[str, Any] = {
                "baseline": pre, "actual": post, "target": m.target,
                "unit": m.unit, "direction": m.direction,
                "improvement": None, "target_progress": None,
            }
            # Improvement requires observed pre- and post-release values.
            if pre_vals and post_vals and pre is not None and post is not None:
                diff = post - pre if m.direction == "up" else pre - post
                row["improvement"] = round(diff, 4)
                if m.target is not None and m.target != pre:
                    gap = (m.target - pre) if m.direction == "up" else (pre - m.target)
                    row["target_progress"] = round(diff / gap, 4) if gap else None
            recomputed[m.name] = row

        attribution = run.outputs.get("attribution")
        mismatches: list[str] = []
        if attribution:
            for name, row in recomputed.items():
                reported = attribution.data["deltas"].get(name, {})
                for field in ("baseline", "actual", "improvement", "target_progress"):
                    a, b = reported.get(field), row.get(field)
                    if a is None and b is None:
                        continue
                    if a is None or b is None or abs(float(a) - float(b)) > 1e-6:
                        mismatches.append(f"{name}.{field}")
            primary = _primary(s)
            if primary and attribution.data.get("outcome_state"):
                expected_state = classify_outcome(
                    primary, recomputed.get(primary.name, {}),
                    attribution.data.get("attribution_kind", "correlation"),
                    attribution.data.get("confidence", 0.0),
                )
                if expected_state != attribution.data["outcome_state"]:
                    mismatches.append(
                        f"outcome_state (reported {attribution.data['outcome_state']}, recomputed {expected_state})"
                    )
        check("V1", "calculation_consistency", not mismatches,
              "Independently recomputed deltas and outcome state match reported values."
              if not mismatches else f"Mismatch on {', '.join(mismatches)}.")

        # Provenance / source integrity
        unsourced = [o.metric for o in s.observations if not o.source or not o.observed_at]
        check("V2", "source_provenance", not unsourced,
              "All observations carry source and timestamp." if not unsourced else f"Missing provenance: {', '.join(sorted(set(unsourced)))}.")

        # Release/exposure ordering: post observations must follow release
        release_dates = [r.get("date") for r in s.initiative.get("releases", []) if r.get("date")]
        premature = []
        if release_dates:
            latest = max(release_dates)
            premature = [o.metric for o in s.observations if o.period == "post" and o.observed_at < latest]
        check("V3", "measurement_window", not premature,
              "Post-release observations fall after the release date." if not premature else f"Post observations precede release: {', '.join(sorted(set(premature)))}.")

        # Contract and approval integrity
        check("V4", "contract_approved", bool(s.contract.get("approved")),
              "Measurement contract is approved and versioned." if s.contract.get("approved") else "Measurement contract is not approved.")
        check("V5", "contract_owner", bool(s.contract.get("owner")),
              "Contract has an accountable owner.", critical=False)
        unchanged = s.contract.get("amended_after_release") is not True
        check("V6", "no_retroactive_redefinition", unchanged,
              "Success criteria were not changed after release." if unchanged else "Contract was amended after release.")

        # Freshness relative to scenario as-of date
        as_of = s.context.get("as_of") or date.today().isoformat()
        try:
            as_of_date = date.fromisoformat(as_of)
            stale = []
            for o in s.observations:
                m = s.metric(o.metric)
                if m and m.freshness_days:
                    age = (as_of_date - date.fromisoformat(o.observed_at)).days
                    if age > m.freshness_days:
                        stale.append(f"{o.metric} ({age}d > {m.freshness_days}d)")
            check("V7", "data_freshness", not stale,
                  "Observations are within freshness limits." if not stale else "Stale observations: " + ", ".join(stale),
                  critical=False)
        except ValueError:
            check("V7", "data_freshness", False, f"Invalid as_of date: {as_of}", critical=False)

        # Missing observations
        missing_post = []
        for m in s.metrics:
            obs = s.observations_for(m.name)
            if m.baseline is not None and (not obs or observed(obs, "post") is None):
                missing_post.append(m.name)
        check("V8", "observations_complete", not missing_post,
              "All contracted metrics have observations." if not missing_post else f"No post observation: {', '.join(sorted(set(missing_post)))}.",
              critical=False)

        # Evidence supports claim
        outcomes = [m for m in s.metrics if m.is_value_metric]
        check("V9", "evidence_supports_claim", bool(outcomes) and all(
            s.observations_for(m.name) for m in outcomes
        ), "Evidence exists for each outcome metric." if outcomes else "No value metric evidence.")

        failed = [c for c in checks if c["status"] == "fail"]
        warnings = [c for c in checks if c["status"] == "warn"]
        status = "fail" if failed else "pass"

        if failed:
            for c in failed:
                _add_finding(run, self.name, "critical", f"Verification failed: {c['detail']}",
                             f"Resolve check {c['id']} ({c['check']}) and re-verify.")
        for c in warnings:
            _add_finding(run, self.name, "minor", f"Verification warning: {c['detail']}",
                         f"Address check {c['id']} ({c['check']}).")

        findings = [f"[{c['status']}] {c['id']} {c['check']}: {c['detail']}" for c in checks]
        return self._out(
            task="Independently validate calculations, provenance, windows, freshness, and policy compliance.",
            method="Independent recomputation from raw observations plus provenance and policy checks.",
            findings=findings,
            data={
                "status": status,
                "checks": checks,
                "critical_failures": len(failed),
                "warnings": len(warnings),
                "recomputed": recomputed,
                "as_of": as_of,
            },
            evidence_ids=[e.id for e in s.evidence],
            confidence=0.95 if status == "pass" else 0.5,
            limitations=["Verification covers supplied data; upstream connector integrity is assumed."],
            risks=["Unsupported claim would pass the gate."] if failed else [],
            recommendation="proceed_to_final_gate" if status == "pass" else "return_for_refinement",
            status="complete" if status == "pass" else "blocked",
            traceability=[s.initiative.get("id", "initiative"), f"contract:v{s.contract.get('version', 1)}"],
        )


# --------------------------------------------------------------------------
# 8. Value Refinement
# --------------------------------------------------------------------------
class RefinementAgent(BaseAgent):
    name = "refinement"
    stage = "refine"

    _ACTIONS = (
        (("guardrail", "deteriorated"),
         "Remediate the guardrail regression, then re-run the measurement before any value claim."),
        (("activity", "output", "delivery", "vanity", "engagement"),
         "Restate the hypothesis around a customer or business outcome metric and re-baseline under a new contract version."),
        (("concurrent", "sensitivity", "confound"),
         "Run a sensitivity analysis controlling for the listed concurrent factors, or add a holdout cohort."),
        (("timing-", "timing coincident", "counterfactual", "experiment", "caus"),
         "Run a holdout/control experiment or difference-in-differences analysis to separate the effect from confounders."),
        (("segment",),
         "Add segment-level instrumentation and report outcomes for the target segment."),
        (("scope", "deviation", "beyond the approved plan"),
         "Confirm the added scope is aligned to the objective or remove it from the value claim; log an approved scope change."),
        (("baseline",),
         "Extend the baseline window to at least 14 days and version the contract baseline."),
        (("net value", "benefit", "cost", "investment"),
         "Reduce scope or cost, or document a revised benefit case; re-submit for governance."),
        (("provenance", "source", "freshness", "window", "observation"),
         "Re-collect traceable, fresh observations from the source system and re-verify."),
        (("contract",),
         "Complete and approve the measurement contract before re-running the assessment."),
    )

    def _action_for(self, finding: Finding) -> str:
        text = finding.message.lower()
        for keywords, action in self._ACTIONS:
            if any(k in text for k in keywords):
                return action
        return f"Address finding {finding.id}: {finding.message}"

    def run(self, s: Scenario, run: Run) -> AgentOutput:
        open_findings = [
            f for f in run.findings
            if not f.resolved and not f.accepted_by_governance and f.severity in ("critical", "material")
        ]
        proposals = []
        for f in open_findings:
            proposals.append({
                "finding_id": f.id,
                "severity": f.severity,
                "issue": f.message,
                "action": self._action_for(f),
                "expected_uplift": "Restores claim integrity; enables a defensible outcome state.",
                "estimated_effort_days": 3 if f.severity == "material" else 5,
            })

        run.refinements.extend(proposals)
        findings = [f"{len(proposals)} refinement(s) proposed for open findings."] if proposals else [
            "No refinement needed; no open material findings."
        ]
        findings.append("Approved target and success criteria are preserved; refinement never redefines success after the fact.")

        return self._out(
            task="Propose product, measurement, experiment, or scope refinements tied to documented findings.",
            method="Finding-to-action mapping; preserves the original business objective and approved target.",
            findings=findings,
            data={
                "proposals": proposals,
                "target_unchanged": True,
                "contract_version": s.contract.get("version", 1),
                "iterations": run.iterations,
            },
            confidence=0.7,
            limitations=["Proposals require re-execution against updated data to confirm they resolve the finding."],
            risks=["Refinement must not become a way to redefine success; target is locked."],
            recommendation="apply_refinements_and_reassess" if proposals else "no_action",
            status="complete",
        )


# --------------------------------------------------------------------------
# 9. Agent Performance Intelligence (runs after the gate, learning feedback)
# --------------------------------------------------------------------------
class AgentPerformanceAgent(BaseAgent):
    name = "agent_performance"
    stage = "learning"

    def run(self, s: Scenario, run: Run, decision: dict[str, Any]) -> AgentOutput:
        attribution = run.outputs.get("attribution")
        plan = run.outputs.get("planning")
        verification = run.outputs.get("verification")
        expected = plan.data.get("expected_impact") if plan else None
        primary_name = s.contract.get("primary_metric")
        actual = None
        if attribution:
            actual = attribution.data["deltas"].get(primary_name, {}).get("improvement")

        plan_accuracy = None
        if expected not in (None, 0) and actual is not None:
            plan_accuracy = round(max(0.0, 1 - abs(actual - expected) / abs(expected)), 2)

        per_agent: dict[str, Any] = {}
        for name, output in run.outputs.items():
            per_agent[name] = {
                "instance": output.instance,
                "status": output.status,
                "confidence": output.confidence,
                "cost_usd": run.agent_cost.get(name, 0.0),
                "findings_raised": len(output.findings),
                "adverse_or_failed": output.status in ("blocked", "rejected"),
            }

        net, _ = financial_value(s)
        agent_spend = round(sum(run.agent_cost.values()), 4)
        value_efficiency = round(net / agent_spend, 2) if net is not None and agent_spend > 0 else None
        verified = decision.get("disposition") == "accept"

        return self._out(
            task="Evaluate agents on outcome contribution, quality, cost, rework and plan accuracy.",
            method="Per-run cost/quality aggregation; plan-vs-actual accuracy; no ranking by activity volume.",
            findings=[
                f"Workflow disposition: {decision.get('disposition')}; verified outcome: {verified}.",
                f"Plan accuracy on primary metric: {plan_accuracy if plan_accuracy is not None else 'not computable'}.",
                f"Refinement iterations: {run.iterations}; open findings at gate: {len(run.open_findings())}.",
                "Agent contribution is reported at initiative level; individual causality is not claimed.",
            ],
            data={
                "per_agent": per_agent,
                "portfolio": {
                    "decision": decision.get("disposition"),
                    "verified_outcome": verified,
                    "plan_accuracy": plan_accuracy,
                    "refinement_iterations": run.iterations,
                    "agent_spend_usd": agent_spend,
                    "value_efficiency": value_efficiency,
                    "attribution_method": "initiative-level; no individual causal attribution",
                },
            },
            confidence=0.6,
            limitations=["Single initiative; no cross-context comparison yet.", "Agent value efficiency is not proof of individual causality."],
            risks=["Activity-based metrics would reward volume over outcomes."],
            recommendation="feed_outcome_to_agent_learning_loop",
            status="complete",
            traceability=[s.initiative.get("id", "initiative")],
        )


# --------------------------------------------------------------------------
# 10. Final Value Gate
# --------------------------------------------------------------------------
class FinalGateAgent(BaseAgent):
    name = "final_gate"
    stage = "final_gate"

    @staticmethod
    def _outcome_disposition(outcome_state: str, confidence: float) -> str:
        if outcome_state == "realized":
            return "accept" if confidence >= 0.5 else "defer"
        if outcome_state == "partially_realized":
            return "conditional_accept"
        if outcome_state == "not_realized":
            return "reject"
        return "defer"  # uncertain, not_yet_measurable, not_applicable

    def run(self, s: Scenario, run: Run) -> AgentOutput:
        verification = run.outputs.get("verification")
        attribution = run.outputs.get("attribution")
        plan = run.outputs.get("planning")

        contract_ok = bool(s.contract.get("approved")) and plan is not None and plan.data.get("contract_complete", False)
        verification_failed = verification is not None and verification.data.get("status") == "fail"
        critical_findings = [f for f in run.findings if f.severity == "critical" and not f.resolved]
        material_findings = [
            f for f in run.findings
            if f.severity == "material" and not f.resolved and not f.accepted_by_governance
        ]

        outcome_state = attribution.data.get("outcome_state", "uncertain") if attribution else "not_yet_measurable"
        confidence = attribution.data.get("confidence", 0.0) if attribution else 0.0
        net, roi = financial_value(s)

        follow_ups: list[str] = []
        rationale: list[str] = []
        disposition = self._outcome_disposition(outcome_state, confidence)

        # Policy precedence: blocked -> contract -> verification -> critical -> material -> outcome state.
        if run.blocked:
            disposition = "defer"
            rationale = [f"Workflow blocked at '{run.blocked}': {run.blocked_reason or 'required gate not met'}."]
            follow_ups.append("Resolve the blocking condition and re-run the assessment.")
        elif not contract_ok:
            disposition = "defer"
            rationale = ["Measurement contract is missing, incomplete, or unapproved; no value claim can be gated."]
            follow_ups.append("Complete and approve the measurement contract, then re-run the assessment.")
        elif verification_failed:
            disposition = "reject"
            failures = [c["detail"] for c in verification.data.get("checks", []) if c["status"] == "fail"]  # type: ignore[union-attr]
            rationale = ["Independent verification failed: " + " | ".join(failures)]
            follow_ups.append("Resolve failed verification checks and re-submit.")
        elif (breached_guardrails := [m.name for m in s.metrics if m.guardrail and guardrail_breached(deltas_once[m.name])]) if (deltas_once := _deltas(s)) is not None else False:
            disposition = "reject"
            rationale = ["Hard gate failed: mandatory guardrail breached: " + ", ".join(breached_guardrails) + "."]
            follow_ups.append("Remediate the guardrail breach before any value claim can be accepted.")
        elif critical_findings:
            disposition = "reject"
            rationale = ["Critical findings are unresolved: " + " | ".join(f.message for f in critical_findings)]
            follow_ups.extend(f.criterion for f in critical_findings if f.criterion)
        else:
            if disposition == "accept":
                rationale.append("Approved target was met with sufficient, independently verified evidence.")
            elif disposition == "conditional_accept":
                rationale.append("Part of the intended value was realized; material outcomes remain incomplete.")
                follow_ups.append("Close the remaining outcome gap and re-assess.")
            elif disposition == "reject":
                rationale.append("The target outcome was not achieved or an adverse result was observed.")
            else:
                rationale.append(
                    f"Outcome state is '{outcome_state}': a change may exist, but evidence or attribution is insufficient to claim value."
                )
                follow_ups.append("Strengthen attribution (experiment or holdout) and re-verify.")

            if material_findings:
                allow = bool(s.policies.get("allow_conditional_acceptance", False))
                if allow and disposition in ("accept", "conditional_accept"):
                    disposition = "conditional_accept"
                    for f in material_findings:
                        f.accepted_by_governance = True
                    rationale.append("Value is supported, but material challenge findings remain open and are accepted only with follow-up conditions:")
                    rationale.extend(f"{f.id}: {f.message}" for f in material_findings)
                    refinement_by_finding = {p["finding_id"]: p["action"] for p in run.refinements}
                    follow_ups.extend(
                        refinement_by_finding.get(f.id) or f.criterion or f"Resolve {f.id}"
                        for f in material_findings
                    )
                else:
                    rationale.extend(f"Open material finding: {f.message}" for f in material_findings)
                    follow_ups.extend(f.criterion or f"Resolve {f.id}" for f in material_findings)
                    if disposition in ("accept", "conditional_accept"):
                        disposition = "defer"
                        follow_ups.append("Resolve material findings or obtain governance acceptance, then re-assess.")

        requires_human = bool(s.policies.get("require_human_approval")) or (
            net is not None and s.policies.get("require_human_above_value") is not None
            and net >= float(s.policies["require_human_above_value"])
        ) or s.initiative.get("risk_class") in ("high", "critical")
        if requires_human:
            follow_ups.append("Obtain human approval from the accountable owner before this decision takes effect.")

        decision = {
            "disposition": disposition,
            "rationale": rationale,
            "follow_ups": follow_ups,
            "accountable_owner": s.objective.get("owner") or s.initiative.get("owner") or s.contract.get("owner"),
            "requires_human_approval": requires_human,
            "status": "pending_human_approval" if requires_human and disposition in ("accept", "conditional_accept") else "recorded",
            "outcome_state": outcome_state,
            "confidence": confidence,
            "net_value": net,
            "roi_pct": roi,
            "evidence_refs": [e.id for e in s.evidence],
            "version": s.contract.get("version", 1),
        }

        return self._out(
            task="Enforce gate policy, consolidate findings, and record the final value decision.",
            method="Deterministic policy precedence: blocked -> contract -> verification -> critical findings -> material findings -> outcome state.",
            findings=[f"Disposition: {disposition}.", f"Outcome state: {outcome_state}", *rationale],
            data={"decision": decision},
            confidence=0.9,
            limitations=["Decision is a governed recommendation; it does not override policy or human approval."],
            risks=[] if disposition == "accept" else ["Claim remains conditional, deferred, or rejected."],
            recommendation=disposition,
            status="complete",
            traceability=[s.initiative.get("id", "initiative"), "contract:v" + str(s.contract.get("version", 1))],
        )
