"""Reserved extension points for later-phase capabilities.

Nothing here performs external I/O yet. The WSGI/CLI capability endpoint and
the web UI surface these options so they can be implemented behind stable
contracts without changing the pipeline or API shape.
"""

from __future__ import annotations

import os
from typing import Any


class Connector:
    """Contract for a live data-source connector (GitHub, Jira, analytics, warehouse)."""

    name = "base"
    required_env: tuple[str, ...] = ()

    def status(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": "planned",
            "required_env": list(self.required_env),
            "env_configured": all(bool(os.getenv(k)) for k in self.required_env),
        }

    def fetch_observations(self, scenario: dict[str, Any]) -> list[dict[str, Any]]:
        raise NotImplementedError(
            f"Connector '{self.name}' is reserved for a later phase. "
            f"Set {', '.join(self.required_env)} and implement fetch_observations()."
        )


class GitHubConnector(Connector):
    name = "github"
    required_env = ("GITHUB_TOKEN",)


class JiraConnector(Connector):
    name = "jira"
    required_env = ("JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN")


class AnalyticsConnector(Connector):
    name = "analytics"
    required_env = ("ANALYTICS_API_URL", "ANALYTICS_API_KEY")


class WarehouseConnector(Connector):
    name = "warehouse"
    required_env = ("WAREHOUSE_DSN",)


CONNECTORS: dict[str, Connector] = {
    c.name: c for c in (GitHubConnector(), JiraConnector(), AnalyticsConnector(), WarehouseConnector())
}

PLANNED_FEATURES: tuple[dict[str, Any], ...] = (
    {
        "id": "connectors",
        "title": "Live connectors",
        "status": "planned",
        "detail": "Implement Connector.fetch_observations() for github, jira, analytics, or warehouse and map results into scenarios/*.json observations.",
        "env": ["GITHUB_TOKEN", "JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN",
                "ANALYTICS_API_URL", "ANALYTICS_API_KEY", "WAREHOUSE_DSN"],
    },
    {
        "id": "auto_reexecution",
        "title": "Auto re-execution after refinement",
        "status": "planned",
        "detail": "Reserved policy option: a refinement runner would apply an approved proposal to new observations and re-run the pipeline. Off by default; targets stay locked.",
        "env": ["VALUEPILOT_AUTO_REFINE"],
    },
    {
        "id": "agent_rollout",
        "title": "Agent behavior changes, rollout & rollback",
        "status": "planned",
        "detail": "Reserved learning-loop actuator: versioned agent policies with promote/rollback. This build only records recommendations; it never mutates agent behavior.",
        "env": ["VALUEPILOT_AGENT_POLICY_DIR"],
    },
    {
        "id": "live_llm_narration",
        "title": "Live LLM narration test",
        "status": "planned",
        "detail": "Offline by default. Configure an OpenAI-compatible endpoint and run `python3 -m valuepilot llm-check` to verify narration; numbers/decisions never change.",
        "env": ["VALUE_PILOT_LLM", "OPENAI_API_KEY", "OPENAI_BASE_URL", "VALUE_PILOT_MODEL"],
    },
    {
        "id": "experiment_execution",
        "title": "Real experiment creation & execution",
        "status": "planned",
        "detail": "Reserved runner: create holdouts/experiments and attach results with evidence_id instead of relying on pre-supplied experiment records.",
        "env": ["VALUEPILOT_EXPERIMENT_RUNNER"],
    },
)


def capabilities(store_info: dict[str, Any] | None = None) -> dict[str, Any]:
    provider = os.getenv("VALUE_PILOT_LLM", "none").lower()
    return {
        "store": store_info or {},
        "llm": {
            "provider": provider,
            "enabled": provider == "openai" and bool(os.getenv("OPENAI_API_KEY")),
            "model": os.getenv("VALUE_PILOT_MODEL", "gpt-4o-mini"),
        },
        "connectors": [c.status() for c in CONNECTORS.values()],
        "planned": list(PLANNED_FEATURES),
    }
