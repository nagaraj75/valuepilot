"""Workflow orchestrator: enforces stage order, gates, independence and audit.

Understand -> Decompose -> Plan -> [Plan approved?] -> Execute -> Challenge
-> [Material issues?] -> Refine -> Verify -> [Verification passed?] ->
Final Gate -> Agent learning feedback.
"""

from __future__ import annotations

import time
from typing import Any, Callable

from .agents import (
    AgentPerformanceAgent,
    AttributionAgent,
    ChallengeAgent,
    DecompositionAgent,
    ExecutionAgent,
    FinalGateAgent,
    PlanningAgent,
    RefinementAgent,
    UnderstandingAgent,
    VerificationAgent,
)
from .llm import LLM
from .models import AgentOutput, Assessment, Run, Scenario
from .value import composite_score

PRODUCERS = ("understanding", "decomposition", "planning", "execution", "attribution")
JUDGES = ("challenge", "verification", "final_gate")


class Orchestrator:
    def __init__(
        self,
        llm: LLM | None = None,
        max_refinements: int = 1,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.llm = llm or LLM()
        self.max_refinements = max(0, max_refinements)
        self.on_event = on_event

    def _step(self, run: Run, agent: object, scenario: Scenario, *args: object) -> AgentOutput:
        run.log(agent.stage, "agent_started", {"agent": agent.name, "instance": agent.instance})  # type: ignore[attr-defined]
        before = self.llm.cost()
        started = time.monotonic()
        output: AgentOutput = agent.run(scenario, run, *args)  # type: ignore[attr-defined]
        duration_ms = round((time.monotonic() - started) * 1000, 1)
        run.agent_cost[agent.name] = round(self.llm.cost() - before, 4)  # type: ignore[attr-defined]
        run.outputs[agent.name] = output  # type: ignore[attr-defined]
        run.log(
            agent.stage, "agent_completed",  # type: ignore[attr-defined]
            {
                "agent": agent.name,  # type: ignore[attr-defined]
                "status": output.status,
                "confidence": output.confidence,
                "findings": len(output.findings),
                "recommendation": output.recommendation,
                "duration_ms": duration_ms,
                "cost_usd": run.agent_cost[agent.name],  # type: ignore[attr-defined]
            },
        )
        return output

    def run(self, scenario: Scenario) -> Assessment:
        run = Run(scenario=scenario, on_event=self.on_event)
        understanding = UnderstandingAgent(self.llm)
        decomposition = DecompositionAgent(self.llm)
        planning = PlanningAgent(self.llm)
        execution = ExecutionAgent(self.llm)
        attribution = AttributionAgent(self.llm)
        challenge = ChallengeAgent(self.llm)
        verification = VerificationAgent(self.llm)
        refinement = RefinementAgent(self.llm)
        performance = AgentPerformanceAgent(self.llm)
        gate = FinalGateAgent(self.llm)

        run.log("workflow", "started", {"scenario": scenario.id, "initiative": scenario.initiative.get("id")})

        # Stage 1: Understand
        out = self._step(run, understanding, scenario)
        if out.status != "complete":
            run.blocked = "understand"
            run.blocked_reason = "; ".join(out.findings) or "business objective is not ready"

        # Stage 2: Decompose
        if not run.blocked:
            out = self._step(run, decomposition, scenario)
            if out.status == "blocked":
                run.blocked = "decompose"
                run.blocked_reason = "; ".join(out.findings) or "outcome decomposition failed"

        # Stage 3: Plan (+ Plan Approved? gate)
        if not run.blocked:
            out = self._step(run, planning, scenario)
            if out.status != "complete":
                run.blocked = "plan"
                run.blocked_reason = "; ".join(out.findings) or "measurement contract not approved"
                run.log("plan", "gate_blocked", {"reason": "measurement contract not approved"})
            else:
                run.log("plan", "gate_passed", {"contract_version": out.data.get("contract_version")})

        # Stage 4: Execute (+ Execution gate) + Attribution
        if not run.blocked:
            out = self._step(run, execution, scenario)
            if out.status != "complete":
                run.blocked = "execute"
                run.blocked_reason = "; ".join(out.findings[-2:]) or "execution evidence is incomplete"
                run.log("execute", "gate_blocked", {"reason": run.blocked_reason})
            else:
                run.log("execute", "gate_passed", {"ladder": out.data.get("ladder")})
        if not run.blocked:
            self._step(run, attribution, scenario)

        # Stage 5: Challenge (independent instance)
        if not run.blocked:
            self._step(run, challenge, scenario)

        # Stage 6: Refine (only for material issues with no critical blocker; bounded)
        critical_open = [f for f in run.findings if f.severity == "critical" and not f.resolved]
        material_open = [f for f in run.findings if f.severity == "material" and not f.resolved]
        if not run.blocked and material_open and not critical_open and self.max_refinements > 0:
            run.iterations += 1
            run.log("challenge", "gate_returned_for_refinement", {
                "material": len(material_open), "iteration": run.iterations,
            })
            self._step(run, refinement, scenario)
        elif critical_open:
            run.log("challenge", "gate_blocked_by_critical", {"critical": [f.id for f in critical_open]})
        else:
            run.log("challenge", "gate_passed", {})

        # Stage 7: Verify (independent instance, recomputes from raw data)
        if not run.blocked:
            self._step(run, verification, scenario)

        # Stage 8: Final Gate
        gate_output = self._step(run, gate, scenario)
        decision = gate_output.data["decision"]
        run.log("final_gate", "decision_recorded", {
            "disposition": decision["disposition"],
            "outcome_state": decision["outcome_state"],
            "requires_human_approval": decision["requires_human_approval"],
            "version": decision["version"],
        })

        # Learning feedback
        self._step(run, performance, scenario, decision)

        self._check_independence(run)
        return self._assessment(run, decision)

    @staticmethod
    def _check_independence(run: Run) -> None:
        instances = [o.instance for o in run.outputs.values()]
        if len(instances) != len(set(instances)):
            raise RuntimeError("independence violation: duplicate agent instance")
        producer_instances = {run.outputs[k].instance for k in PRODUCERS if k in run.outputs}
        for judge in JUDGES:
            out = run.outputs.get(judge)
            if out and out.instance in producer_instances:
                raise RuntimeError(f"independence violation: {judge} shares an instance with a producer")

    def _assessment(self, run: Run, decision: dict) -> Assessment:
        scenario = run.scenario
        verification = run.outputs.get("verification")
        attribution = run.outputs.get("attribution")
        deltas = (
            verification.data["recomputed"]
            if verification and "recomputed" in verification.data
            else (attribution.data["deltas"] if attribution else {})
        )
        composite, hard_failed = composite_score(scenario, deltas)
        return Assessment(
            initiative_id=scenario.initiative.get("id", scenario.id),
            outcome_state=decision["outcome_state"],
            primary_metric=scenario.contract.get("primary_metric", ""),
            deltas=deltas,
            net_value=decision["net_value"],
            roi_pct=decision["roi_pct"],
            confidence=decision["confidence"],
            attribution=attribution.data["attribution_kind"] if attribution else "correlation",
            composite_score=composite,
            hard_gate_failed=hard_failed,
            findings=list(run.findings),
            verification=verification.data if verification else {"status": "not_run", "checks": []},
            agent_outputs=dict(run.outputs),
            decision=decision,
            refinements=list(run.refinements),
            audit=list(run.audit),
        )
