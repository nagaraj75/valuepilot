"""Render an Assessment as JSON or Markdown."""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any

from .models import Assessment, Scenario


def to_dict(assessment: Assessment, scenario: Scenario | None = None) -> dict[str, Any]:
    data: dict[str, Any] = asdict(assessment)
    if scenario is not None:
        data["scenario"] = {"id": scenario.id, "initiative": scenario.initiative.get("id")}
    return data


def to_json(assessment: Assessment, scenario: Scenario | None = None) -> str:
    return json.dumps(to_dict(assessment, scenario), indent=2, default=str)


def _fmt(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:,.2f}".rstrip("0").rstrip(".")
    return f"{value:,}" if isinstance(value, int) else str(value)


def to_markdown(assessment: Assessment) -> str:
    decision = assessment.decision or {}
    lines: list[str] = []
    a = lines.append

    a(f"# ValuePilot Assessment — {assessment.initiative_id}")
    a("")
    a(f"**Decision:** `{decision.get('disposition', 'n/a')}` · **Outcome state:** `{assessment.outcome_state}` · "
      f"**Confidence:** {_fmt(assessment.confidence)} · **Attribution:** {assessment.attribution}")
    a(f"**Primary metric:** `{assessment.primary_metric}` · **Accountable owner:** {decision.get('accountable_owner', 'n/a')} · "
      f"**Decision status:** {decision.get('status', 'n/a')}")
    if assessment.net_value is not None:
        a(f"**Net realized value:** {_fmt(assessment.net_value)} · **ROI:** {_fmt(assessment.roi_pct)}%")
    if assessment.composite_score is not None:
        a(f"**Composite value score:** {_fmt(assessment.composite_score)}"
          + (" · **HARD GATE FAILED**" if assessment.hard_gate_failed else ""))
    a("")

    a("## 1. Value realization")
    a("")
    a("| Metric | Baseline | Actual | Target | Improvement | Target progress |")
    a("|---|---:|---:|---:|---:|---:|")
    for name, row in assessment.deltas.items():
        progress = row.get("target_progress")
        a(f"| {name} | {_fmt(row.get('baseline'))} | {_fmt(row.get('actual'))} | {_fmt(row.get('target'))} | "
          f"{_fmt(row.get('improvement'))} {row.get('unit') or ''} | {_fmt(progress)} |")
    a("")

    a("## 2. Decision and rationale")
    a("")
    for reason in decision.get("rationale", []):
        a(f"- {reason}")
    if decision.get("follow_ups"):
        a("")
        a("**Follow-ups**")
        a("")
        for item in decision["follow_ups"]:
            a(f"- {item}")
    a("")

    a("## 3. Challenge findings")
    a("")
    a("| ID | Severity | Agent | Evidence | Resolved | Accepted with condition | Finding |")
    a("|---|---|---|---|---|---|---|")
    for f in assessment.findings:
        evidence = ", ".join(f.evidence_ids) or "—"
        a(f"| {f.id} | {f.severity} | {f.agent} | {evidence} | {f.resolved} | {f.accepted_by_governance} | {f.message} |")
    a("")

    a("## 4. Independent verification")
    a("")
    a(f"Status: **{assessment.verification.get('status', 'n/a')}**")
    a("")
    a("| Check | Status | Detail |")
    a("|---|---|---|")
    for check in assessment.verification.get("checks", []):
        a(f"| {check['id']} {check['check']} | {check['status']} | {check['detail']} |")
    a("")

    a("## 5. Refinements")
    a("")
    if assessment.refinements:
        for proposal in assessment.refinements:
            a(f"- ({proposal['finding_id']}) {proposal['action']}")
    else:
        a("- No refinements proposed.")
    a("")

    performance = assessment.agent_outputs.get("agent_performance")
    if performance:
        portfolio = performance.data.get("portfolio", {})
        a("## 6. Agent performance feedback")
        a("")
        a("| Agent | Status | Confidence | Cost (USD) | Findings |")
        a("|---|---|---:|---:|---:|")
        for name, row in performance.data.get("per_agent", {}).items():
            a(f"| {name} | {row['status']} | {_fmt(row['confidence'])} | {_fmt(row['cost_usd'])} | {row['findings_raised']} |")
        a("")
        a(f"Plan accuracy: {_fmt(portfolio.get('plan_accuracy'))} · Refinement iterations: "
          f"{_fmt(portfolio.get('refinement_iterations'))} · Verified outcome: {portfolio.get('verified_outcome')}")
        a("")

    a("## 7. Audit trail")
    a("")
    for event in assessment.audit:
        a(f"- `{event['stage']}` · {event['event']} · {json.dumps(event['detail'], default=str)}")
    a("")
    return "\n".join(lines)
