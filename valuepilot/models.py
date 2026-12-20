"""Core entities for the ValuePilot value-intelligence graph.

Mirrors PRD section 19: every assessment is traceable through
objective -> customer problem -> hypothesis -> initiative -> work/release ->
exposure -> observation -> attribution -> evidence -> challenge ->
verification -> final gate -> agent learning feedback.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable
from uuid import uuid4

OUTCOME_STATES = (
    "realized",
    "partially_realized",
    "not_realized",
    "uncertain",
    "not_yet_measurable",
    "not_applicable",
)

# Metric categories from PRD 9.1. Output and delivery are deliberately kept
# separate from value categories so activity can never masquerade as impact.
METRIC_CATEGORIES = ("output", "delivery", "quality", "customer_outcome", "business_outcome")
VALUE_CATEGORIES = ("customer_outcome", "business_outcome")

SEVERITIES = ("critical", "material", "minor")
ATTRIBUTION_KINDS = ("correlation", "contribution", "causation")


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def new_instance(agent: str) -> str:
    """Unique agent instance id, used to prove challenge/verify independence."""
    return f"{agent}#{uuid4().hex[:8]}"


@dataclass
class Evidence:
    id: str
    kind: str  # analytics | release | feedback | finance | experiment | work
    source: str
    captured_at: str
    quality: str = "medium"  # high | medium | low
    detail: str = ""


@dataclass
class Metric:
    name: str
    category: str
    direction: str  # up | down
    baseline: float | None = None
    target: float | None = None
    unit: str = ""
    source: str = ""
    owner: str = ""
    guardrail: bool = False
    freshness_days: int | None = None

    @property
    def is_value_metric(self) -> bool:
        return self.category in VALUE_CATEGORIES


@dataclass
class Observation:
    metric: str
    value: float
    period: str  # pre | post
    observed_at: str
    source: str = ""
    segment: str = "all"


@dataclass
class Finding:
    id: str
    agent: str
    severity: str
    message: str
    criterion: str = ""  # what would resolve it
    evidence_ids: list[str] = field(default_factory=list)
    resolved: bool = False
    accepted_by_governance: bool = False


@dataclass
class AgentOutput:
    """The output contract from PRD 8.3. Every field is mandatory."""

    agent: str
    instance: str
    stage: str
    task: str
    method: str
    findings: list[str]
    data: dict[str, Any]
    evidence_ids: list[str]
    confidence: float
    limitations: list[str]
    risks: list[str]
    recommendation: str
    status: str  # complete | blocked | rejected | awaiting_review
    traceability: list[str]


@dataclass
class Scenario:
    id: str
    objective: dict[str, Any]
    problem: dict[str, Any]
    initiative: dict[str, Any]
    contract: dict[str, Any]
    metrics: list[Metric]
    observations: list[Observation]
    evidence: list[Evidence]
    costs: dict[str, float]
    context: dict[str, Any]
    weights: dict[str, float]
    policies: dict[str, Any]

    def metric(self, name: str) -> Metric | None:
        return next((m for m in self.metrics if m.name == name), None)

    def observations_for(self, name: str) -> list[Observation]:
        return [o for o in self.observations if o.metric == name]

    @property
    def total_cost(self) -> float:
        return round(sum(self.costs.values()), 2)


@dataclass
class Run:
    scenario: Scenario
    outputs: dict[str, AgentOutput] = field(default_factory=dict)
    findings: list[Finding] = field(default_factory=list)
    refinements: list[dict[str, Any]] = field(default_factory=list)
    audit: list[dict[str, Any]] = field(default_factory=list)
    agent_cost: dict[str, float] = field(default_factory=dict)
    iterations: int = 0
    blocked: str | None = None
    blocked_reason: str | None = None
    on_event: Callable[[dict[str, Any]], None] | None = None
    started_monotonic: float = field(default_factory=time.monotonic)
    started_iso: str = field(default_factory=now_iso)

    def log(self, stage: str, event: str, detail: dict[str, Any] | None = None) -> None:
        on_event = self.on_event
        entry = {
            "at": now_iso() if on_event is not None else self.started_iso,
            "elapsed_ms": round((time.monotonic() - self.started_monotonic) * 1000, 1),
            "stage": stage,
            "event": event,
            "detail": detail if detail is not None else {},
        }
        self.audit.append(entry)
        if on_event is not None:
            on_event(entry)

    def open_findings(self, severity: str | None = None) -> list[Finding]:
        return [
            f
            for f in self.findings
            if not f.resolved and not f.accepted_by_governance
            and (severity is None or f.severity == severity)
        ]


@dataclass
class Assessment:
    initiative_id: str
    outcome_state: str
    primary_metric: str
    deltas: dict[str, dict[str, float | None]]
    net_value: float | None
    roi_pct: float | None
    confidence: float
    attribution: str
    composite_score: float | None
    hard_gate_failed: bool
    findings: list[Finding]
    verification: dict[str, Any]
    agent_outputs: dict[str, AgentOutput]
    decision: dict[str, Any] | None
    refinements: list[dict[str, Any]]
    audit: list[dict[str, Any]]
