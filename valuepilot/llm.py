"""Optional LLM narration layer.

Design rule: the model explains, it does not measure. Every number in an
assessment comes from deterministic code; this adapter only adds prose and
never changes a finding, status, or decision.

Default provider is Null (offline). Set VALUE_PILOT_LLM=openai with
OPENAI_API_KEY / OPENAI_BASE_URL / VALUE_PILOT_MODEL to enable narration.
"""

from __future__ import annotations

import json
import os
import urllib.request


class LLM:
    def __init__(self) -> None:
        self.provider = os.getenv("VALUE_PILOT_LLM", "none").lower()
        self.cost_per_call = float(os.getenv("VALUE_PILOT_LLM_COST", "0.002"))
        self.calls = 0

    @property
    def enabled(self) -> bool:
        return self.provider == "openai" and bool(os.getenv("OPENAI_API_KEY"))

    def narrative(self, agent: str, payload: dict) -> str | None:
        if not self.enabled:
            return None
        base = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        body = json.dumps(
            {
                "model": os.getenv("VALUE_PILOT_MODEL", "gpt-4o-mini"),
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            f"You are the {agent} in an enterprise value-intelligence "
                            "pipeline. Write a 2-3 sentence, evidence-grounded summary. "
                            "Do not invent numbers; use only the supplied facts. "
                            "State limitations plainly."
                        ),
                    },
                    {"role": "user", "content": json.dumps(payload, default=str)},
                ],
                "temperature": 0.2,
            }
        ).encode()
        request = urllib.request.Request(
            f"{base}/chat/completions",
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {os.getenv('OPENAI_API_KEY')}",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                data = json.loads(response.read())
            self.calls += 1
            return data["choices"][0]["message"]["content"].strip()
        except Exception as exc:  # narration is optional; never break the run
            return f"[narration unavailable: {exc}]"

    def cost(self) -> float:
        return round(self.calls * self.cost_per_call, 4)
