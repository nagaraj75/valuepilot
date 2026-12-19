"""Behavioural tests for the ValuePilot pipeline.

Run with:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path

from valuepilot import fixture, from_dict
from valuepilot.models import Metric, Observation
from valuepilot.orchestrator import Orchestrator
from valuepilot.value import compute_delta

SCENARIO_DIR = Path(__file__).resolve().parent.parent / "scenarios"


def raw(name: str) -> dict:
    return json.loads((SCENARIO_DIR / f"{name}.json").read_text())


def run(raw_scenario: dict):
    return Orchestrator().run(from_dict(copy.deepcopy(raw_scenario)))


class OnboardingPipelineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.assessment = Orchestrator().run(fixture("onboarding"))

    def test_every_stage_agent_ran(self) -> None:
        expected = {
            "understanding", "decomposition", "planning", "execution", "attribution",
            "challenge", "refinement", "verification", "final_gate", "agent_performance",
        }
        self.assertEqual(set(self.assessment.agent_outputs), expected)

    def test_partial_value_is_conditionally_accepted(self) -> None:
        decision = self.assessment.decision
        self.assertEqual(decision["disposition"], "conditional_accept")
        self.assertEqual(self.assessment.outcome_state, "partially_realized")
        self.assertEqual(self.assessment.attribution, "contribution")
        self.assertEqual(decision["status"], "recorded")

    def test_requested_target_not_met_so_not_realized(self) -> None:
        # 62 -> 70 against a target of 72: 80% of the target gap, not "realized".
        row = self.assessment.deltas["onboarding_completion_pct"]
        self.assertEqual(row["improvement"], 8.0)
        self.assertAlmostEqual(row["target_progress"], 0.8)
        self.assertNotEqual(self.assessment.outcome_state, "realized")

    def test_verification_independently_recomputes_and_passes(self) -> None:
        verification = self.assessment.verification
        self.assertEqual(verification["status"], "pass")
        self.assertEqual(verification["recomputed"]["onboarding_completion_pct"]["improvement"], 8.0)
        self.assertTrue(all(c["status"] != "fail" for c in verification["checks"]))

    def test_value_math(self) -> None:
        self.assertEqual(self.assessment.net_value, 5500.0)
        self.assertAlmostEqual(self.assessment.roi_pct, 11.83, places=2)
        self.assertFalse(self.assessment.hard_gate_failed)

    def test_material_findings_are_conditionally_accepted_not_hidden(self) -> None:
        material = [f for f in self.assessment.findings if f.severity == "material"]
        self.assertTrue(material)
        self.assertTrue(all(f.accepted_by_governance for f in material))
        self.assertTrue(any("segment" in f.message.lower() for f in material))

    def test_refinement_invoked_and_target_unchanged(self) -> None:
        self.assertEqual(self.assessment.audit[-6]["event"] in ("agent_completed", "decision_recorded"), True)
        names = [e["event"] for e in self.assessment.audit]
        self.assertIn("gate_returned_for_refinement", names)
        self.assertIn("decision_recorded", names)
        self.assertTrue(self.assessment.refinements)
        refine_output = self.assessment.agent_outputs["refinement"]
        self.assertTrue(refine_output.data["target_unchanged"])
        self.assertTrue(any(e["stage"] == "refine" for e in self.assessment.audit))

    def test_independent_judges_have_distinct_instances(self) -> None:
        outputs = self.assessment.agent_outputs
        instances = [o.instance for o in outputs.values()]
        self.assertEqual(len(instances), len(set(instances)))
        producers = {outputs[k].instance for k in ("understanding", "decomposition", "planning", "execution", "attribution")}
        for judge in ("challenge", "verification", "final_gate"):
            self.assertNotIn(outputs[judge].instance, producers)


class VanityScenarioTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.assessment = Orchestrator().run(fixture("vanity"))

    def test_vanity_claim_is_rejected(self) -> None:
        self.assertEqual(self.assessment.decision["disposition"], "reject")
        self.assertNotEqual(self.assessment.outcome_state, "realized")

    def test_activity_metric_and_guardrail_breach_flagged_critical(self) -> None:
        critical = [f for f in self.assessment.findings if f.severity == "critical"]
        self.assertTrue(any("prs_merged" in f.message for f in critical))
        self.assertTrue(any("checkout_error_rate_pct" in f.message for f in critical))

    def test_hard_gate_detects_guardrail_breach_when_baseline_equals_target(self) -> None:
        self.assertTrue(self.assessment.hard_gate_failed)

    def test_verification_still_passes_because_data_is_consistent(self) -> None:
        # The claim is rejected on challenge grounds, not because the arithmetic was wrong.
        self.assertEqual(self.assessment.verification["status"], "pass")


class GatePolicyTest(unittest.TestCase):
    def test_unapproved_contract_blocks_before_execution(self) -> None:
        data = raw("onboarding")
        data["contract"]["approved"] = False
        assessment = run(data)
        self.assertNotIn("execution", assessment.agent_outputs)
        self.assertNotIn("challenge", assessment.agent_outputs)
        self.assertEqual(assessment.decision["disposition"], "defer")
        self.assertEqual(assessment.verification["status"], "not_run")

    def test_unvalidated_problem_blocks_at_understand(self) -> None:
        data = raw("onboarding")
        data["problem"]["validated"] = False
        assessment = run(data)
        self.assertNotIn("decomposition", assessment.agent_outputs)
        self.assertEqual(assessment.decision["disposition"], "defer")
        self.assertIn("understand", assessment.decision["rationale"][0])

    def test_approved_assumption_can_cover_missing_validation(self) -> None:
        data = raw("onboarding")
        data["problem"]["validated"] = False
        data["context"]["assumptions"] = [
            {"covers": "customer problem validation", "text": "Support ticket tagging validated the problem.", "approved": True}
        ]
        assessment = run(data)
        self.assertIn("decomposition", assessment.agent_outputs)
        self.assertEqual(assessment.decision["disposition"], "conditional_accept")

    def test_missing_provenance_fails_verification_and_rejects(self) -> None:
        data = raw("onboarding")
        data["observations"][0]["source"] = ""
        assessment = run(data)
        self.assertEqual(assessment.verification["status"], "fail")
        self.assertEqual(assessment.decision["disposition"], "reject")

    def test_timing_only_attribution_yields_uncertain_and_defer(self) -> None:
        data = raw("onboarding")
        data["contract"]["attribution_method"] = "before_after"
        assessment = run(data)
        self.assertEqual(assessment.outcome_state, "uncertain")
        self.assertEqual(assessment.decision["disposition"], "defer")

    def test_human_approval_required_for_configured_conditions(self) -> None:
        data = raw("onboarding")
        data["policies"]["require_human_approval"] = True
        assessment = run(data)
        self.assertTrue(assessment.decision["requires_human_approval"])
        self.assertEqual(assessment.decision["status"], "pending_human_approval")

    def test_high_risk_initiative_requires_human_approval(self) -> None:
        data = raw("onboarding")
        data["initiative"]["risk_class"] = "high"
        assessment = run(data)
        self.assertTrue(assessment.decision["requires_human_approval"])

    def test_conditional_acceptance_can_be_disabled_by_policy(self) -> None:
        data = raw("onboarding")
        data["policies"]["allow_conditional_acceptance"] = False
        assessment = run(data)
        self.assertEqual(assessment.decision["disposition"], "defer")

    def test_scenario_validation_rejects_missing_keys(self) -> None:
        with self.assertRaises(ValueError):
            from_dict({"id": "broken"})

    def test_scenario_validation_rejects_negative_costs(self) -> None:
        data = raw("onboarding")
        data["costs"]["engineering"] = -1
        with self.assertRaises(ValueError):
            from_dict(data)

    def test_no_release_blocks_at_execute(self) -> None:
        data = raw("onboarding")
        data["initiative"]["releases"] = []
        assessment = run(data)
        self.assertNotIn("attribution", assessment.agent_outputs)
        self.assertEqual(assessment.decision["disposition"], "defer")
        self.assertEqual(assessment.outcome_state, "not_yet_measurable")

    def test_unexposed_release_blocks_at_execute(self) -> None:
        data = raw("onboarding")
        for work in data["initiative"]["work"]:
            work["exposed"] = False
        assessment = run(data)
        self.assertNotIn("attribution", assessment.agent_outputs)
        self.assertEqual(assessment.decision["disposition"], "defer")

    def test_zero_baseline_is_challenged(self) -> None:
        data = raw("onboarding")
        data["metrics"][0]["baseline"] = 0.0
        data["contract"]["baseline"] = 0.0
        assessment = run(data)
        self.assertTrue(any("baseline" in f.message.lower() and f.agent == "challenge" for f in assessment.findings))
        self.assertNotEqual(assessment.decision["disposition"], "accept")

    def test_missing_cost_estimate_is_flagged(self) -> None:
        data = raw("onboarding")
        data["costs"] = {}
        assessment = run(data)
        self.assertTrue(any("cost" in f.message.lower() and f.agent == "planning" for f in assessment.findings))
        self.assertEqual(assessment.decision["disposition"], "conditional_accept")
        self.assertIsNone(assessment.decision["roi_pct"])


class AdversarialRegressionTest(unittest.TestCase):
    def test_post_without_pre_does_not_crash(self) -> None:
        data = raw("onboarding")
        data["observations"] = [
            o for o in data["observations"]
            if not (o["metric"] == "p95_page_latency_ms" and o["period"] == "pre")
        ]
        assessment = run(data)
        self.assertIsNone(assessment.deltas["p95_page_latency_ms"]["improvement"])
        self.assertNotEqual(assessment.decision["disposition"], "accept")

    def test_contract_and_metric_baseline_must_agree(self) -> None:
        data = raw("onboarding")
        data["metrics"][0]["target"] = 65
        with self.assertRaises(ValueError):
            from_dict(data)

    def test_non_numeric_or_null_values_rejected(self) -> None:
        data = raw("onboarding")
        data["metrics"][0]["target"] = "72"
        with self.assertRaises(ValueError):
            from_dict(data)
        data = raw("onboarding")
        data["observations"][0]["value"] = None
        with self.assertRaises(ValueError):
            from_dict(data)

    def test_guardrail_breach_blocks_accept_even_when_improvement_is_positive(self) -> None:
        data = raw("onboarding")
        for o in data["observations"]:
            if o["metric"] == "p95_page_latency_ms":
                o["value"] = 100.0 if o["period"] == "pre" else 130.0
        for m in data["metrics"]:
            if m["name"] == "p95_page_latency_ms":
                m["direction"], m["target"], m["baseline"] = "up", 80.0, 100.0
        assessment = run(data)
        self.assertTrue(assessment.hard_gate_failed)
        self.assertEqual(assessment.decision["disposition"], "reject")

    def test_experiment_requires_evidence_id_for_causal_claim(self) -> None:
        data = raw("onboarding")
        data["metrics"][0]["baseline"] = 60.0
        data["contract"]["baseline"] = 60.0
        data["problem"]["segment"] = "all"
        data["initiative"]["scope_added"] = []
        data["context"]["confounders"] = []
        data["contract"]["attribution_method"] = "experiment"
        data["context"]["experiments"] = [{"metric": "onboarding_completion_pct", "valid": True}]
        for o in data["observations"]:
            if o["metric"] == "onboarding_completion_pct" and o["period"] == "post":
                o["value"] = 72.0
        assessment = run(data)
        self.assertEqual(assessment.attribution, "correlation")
        self.assertTrue(any("no valid experiment with evidence" in f.message.lower() for f in assessment.findings))
        self.assertEqual(assessment.decision["disposition"], "conditional_accept")

    def test_material_findings_are_traceable_to_evidence(self) -> None:
        assessment = Orchestrator().run(fixture("onboarding"))
        material = [f for f in assessment.findings if f.severity in ("material", "critical")]
        self.assertTrue(material)
        self.assertTrue(all(f.evidence_ids for f in material))

    def test_conditional_acceptance_requires_explicit_policy(self) -> None:
        data = raw("onboarding")
        data["policies"].pop("allow_conditional_acceptance")
        assessment = run(data)
        self.assertEqual(assessment.decision["disposition"], "defer")

    def test_conditional_accept_is_not_feedback_as_verified_outcome(self) -> None:
        assessment = Orchestrator().run(fixture("onboarding"))
        performance = assessment.agent_outputs["agent_performance"]
        self.assertFalse(performance.data["portfolio"]["verified_outcome"])


class ValueMathTest(unittest.TestCase):
    def test_down_metric_improvement_is_positive(self) -> None:
        metric = Metric(name="latency", category="quality", direction="down", baseline=100, target=80)
        obs = [
            Observation("latency", 100, "pre", "2026-01-01", "apm"),
            Observation("latency", 85, "post", "2026-02-01", "apm"),
        ]
        row = compute_delta(metric, obs)
        self.assertEqual(row["improvement"], 15)
        self.assertEqual(row["target_progress"], 0.75)

    def test_missing_post_observation_is_not_measurable(self) -> None:
        metric = Metric(name="x", category="customer_outcome", direction="up", baseline=10, target=20)
        row = compute_delta(metric, [Observation("x", 10, "pre", "2026-01-01", "s")])
        self.assertIsNone(row["actual"])
        self.assertIsNone(row["target_progress"])


class BundledWorkflowOutcomesTest(unittest.TestCase):
    """Each bundled fixture must load and reach the outcome its UI label promises."""

    EXPECTED = {
        "experiment-backed": ("realized", "accept"),
        "guardrail-breach": ("realized", "reject"),
        "stale-data": ("not_yet_measurable", "defer"),
        "negative-roi": ("not_realized", "reject"),
        "contract-drift": ("realized", "reject"),
    }

    def test_every_bundled_fixture_is_listed_and_loads(self) -> None:
        from valuepilot import fixtures
        for name in self.EXPECTED:
            self.assertIn(name, fixtures())
            self.assertIsNotNone(fixture(name))

    def test_fixture_reaches_documented_outcome(self) -> None:
        for name, (outcome, disposition) in self.EXPECTED.items():
            with self.subTest(fixture=name):
                assessment = Orchestrator().run(fixture(name))
                self.assertEqual(assessment.outcome_state, outcome)
                self.assertEqual(assessment.decision["disposition"], disposition)

    def test_dropdown_lists_every_bundled_fixture(self) -> None:
        from valuepilot import fixtures
        from valuepilot.web import UI_HTML
        for name in fixtures():
            self.assertIn(f'<option value="{name}">', UI_HTML)


if __name__ == "__main__":
    unittest.main()
