"""Deterministic value measurement (PRD sections 9 and 10).

All numbers here are computed from raw observations only. An LLM may narrate
results but can never produce or override these values.
"""

from __future__ import annotations

from .models import Metric, Observation, Scenario


def mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def observed(observations: list[Observation], period: str) -> float | None:
    return mean([o.value for o in observations if o.period == period])


def direction_delta(metric: Metric, pre: float, post: float) -> float:
    """Positive delta always means improvement, for both up and down metrics."""
    return (post - pre) if metric.direction == "up" else (pre - post)


def compute_delta(metric: Metric, observations: list[Observation]) -> dict:
    pre = observed(observations, "pre")
    post = observed(observations, "post")
    row = {
        "baseline": pre if pre is not None else metric.baseline,
        "actual": post,
        "target": metric.target,
        "unit": metric.unit,
        "direction": metric.direction,
        "improvement": None,
        "improvement_pct": None,
        "target_progress": None,
    }
    if pre is None or post is None:
        return row
    improvement = direction_delta(metric, pre, post)
    row["improvement"] = round(improvement, 4)
    row["improvement_pct"] = round(improvement / abs(pre) * 100, 2) if pre else None
    if metric.target is not None and metric.target != pre:
        gap = direction_delta(metric, pre, metric.target)
        row["target_progress"] = round(improvement / gap, 4) if gap else None
    return row


def guardrail_breached(row: dict) -> bool:
    """A guardrail is breached if the metric deteriorated or missed its limit target.

    This is the single definition used by Challenge, Final Gate and the
    composite-score hard gate so they can never disagree.
    """
    improvement = row.get("improvement")
    if improvement is None:
        return False
    progress = row.get("target_progress")
    return improvement < 0 or (progress is not None and progress < 0)


def classify_outcome(
    metric: Metric,
    delta: dict,
    attribution: str,
    confidence: float,
) -> str:
    """Map evidence to one of the PRD outcome states (9.5).

    Uncertainty is never reported as success, and never as failure.
    """
    if delta["actual"] is None:
        return "not_yet_measurable"
    if metric.target is None or delta["baseline"] is None:
        return "uncertain"
    progress = delta["target_progress"]
    if progress is None:
        return "uncertain"
    if progress >= 0.95:
        return "realized" if confidence >= 0.5 else "uncertain"
    if progress > 0:
        # A change exists but attribution is weak: that is uncertainty,
        # not a partial win we can claim.
        if attribution == "correlation" and confidence < 0.6:
            return "uncertain"
        return "partially_realized"
    return "not_realized"


def financial_value(scenario: Scenario) -> tuple[float | None, float | None]:
    """Net realized value and ROI, only when a defensible benefit is supplied."""
    benefit = scenario.initiative.get("verified_benefit")
    if benefit is None:
        return None, None
    cost = scenario.total_cost
    net = round(float(benefit) - cost, 2)
    roi = round(net / cost * 100, 2) if cost else None
    return net, roi


def composite_score(scenario: Scenario, deltas: dict) -> tuple[float | None, bool]:
    """Weighted multi-dimensional score (PRD 10.4) with hard-gate protection.

    Returns (score, hard_gate_failed). A mandatory guardrail breach makes the
    score irrelevant for acceptance; it is never allowed to hide the failure.
    """
    hard_failed = False
    dimensions: dict[str, list[float]] = {"customer": [], "financial": [], "risk": []}
    for metric in scenario.metrics:
        row = deltas.get(metric.name, {})
        progress = row.get("target_progress")
        if metric.guardrail:
            if guardrail_breached(row):
                hard_failed = True
                dimensions["risk"].append(0.0)
            elif row.get("improvement") is not None:
                dimensions["risk"].append(min(1.0, 0.5 + (progress or 0) / 2))
        elif progress is None:
            continue
        elif metric.category == "customer_outcome":
            dimensions["customer"].append(progress)
        elif metric.category == "business_outcome":
            dimensions["financial"].append(progress)

    weights = {"customer": 0.35, "financial": 0.45, "risk": 0.20}
    weights.update({k: v for k, v in scenario.weights.items() if k in weights})
    parts, total_weight = 0.0, 0.0
    for dim, values in dimensions.items():
        if values:
            parts += weights[dim] * mean(values)  # type: ignore[operator]
            total_weight += weights[dim]
    score = round(parts / total_weight, 4) if total_weight else None
    return score, hard_failed
