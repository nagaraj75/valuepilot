"""Scenario loading: turns a JSON initiative record into the typed graph."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .models import METRIC_CATEGORIES, Evidence, Metric, Observation, Scenario

DEFAULT_SCENARIO_DIR = Path(__file__).resolve().parent.parent / "scenarios"

REQUIRED_KEYS = ("id", "objective", "problem", "initiative", "contract", "metrics")


def _number(value: Any, field: str, *, allow_none: bool = True, minimum: float | None = None) -> None:
    if value is None:
        if allow_none:
            return
        raise ValueError(f"{field} is required")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a number, got {type(value).__name__}: {value!r}")
    if minimum is not None and value < minimum:
        raise ValueError(f"{field} must be >= {minimum}, got {value!r}")


def _parse_metric(raw: dict) -> Metric:
    if not isinstance(raw, dict) or not raw.get("name"):
        raise ValueError(f"each metric must be an object with a name, got {raw!r}")
    try:
        metric = Metric(**raw)
    except TypeError as exc:
        raise ValueError(f"invalid metric entry {raw!r}: {exc}") from exc
    if metric.category not in METRIC_CATEGORIES:
        raise ValueError(
            f"metric '{metric.name}' has unknown category '{metric.category}'; expected one of {METRIC_CATEGORIES}"
        )
    if metric.direction not in ("up", "down"):
        raise ValueError(f"metric '{metric.name}' direction must be 'up' or 'down', got '{metric.direction}'")
    _number(metric.baseline, f"metric '{metric.name}' baseline")
    _number(metric.target, f"metric '{metric.name}' target")
    if metric.freshness_days is not None:
        _number(metric.freshness_days, f"metric '{metric.name}' freshness_days", allow_none=False, minimum=0)
    return metric


def _parse_observation(raw: dict, metric_names: set[str]) -> Observation:
    try:
        observation = Observation(**raw)
    except TypeError as exc:
        raise ValueError(f"invalid observation entry {raw!r}: {exc}") from exc
    if observation.period not in ("pre", "post"):
        raise ValueError(f"observation period must be 'pre' or 'post', got '{observation.period}'")
    if observation.metric not in metric_names:
        raise ValueError(
            f"observation references unknown metric '{observation.metric}'; declare it in 'metrics' first"
        )
    _number(observation.value, f"observation value for '{observation.metric}'", allow_none=False)
    return observation


def from_dict(raw: dict) -> Scenario:
    if not isinstance(raw, dict):
        raise ValueError("scenario must be a JSON object")
    missing = [k for k in REQUIRED_KEYS if k not in raw]
    if missing:
        raise ValueError(f"scenario missing required keys: {missing}")
    for key in ("objective", "problem", "initiative", "contract"):
        if not isinstance(raw[key], dict):
            raise ValueError(f"scenario '{raw.get('id')}' field '{key}' must be an object")
    if not isinstance(raw["metrics"], list):
        raise ValueError(f"scenario '{raw['id']}' field 'metrics' must be a list")

    costs = {k: float(v) for k, v in raw.get("costs", {}).items()}
    negative = [k for k, v in costs.items() if v < 0]
    if negative:
        raise ValueError(f"scenario '{raw['id']}' has negative cost components: {negative}")

    metrics = [_parse_metric(m) for m in raw["metrics"]]
    names = {m.name for m in metrics}
    if len(names) != len(metrics):
        raise ValueError(f"scenario '{raw['id']}' declares duplicate metric names")

    # The approved measurement contract is the authority for the primary
    # metric's baseline and target; a silent mismatch is a governance hazard.
    contract = raw["contract"]
    primary_name = contract.get("primary_metric")
    primary = next((m for m in metrics if m.name == primary_name), None)
    if primary is not None:
        for field in ("baseline", "target"):
            contracted = contract.get(field)
            if contracted is not None:
                _number(contracted, f"contract {field}", allow_none=False)
                if primary.__getattribute__(field) is not None and float(contracted) != float(primary.__getattribute__(field)):
                    raise ValueError(
                        f"contract {field} ({contracted}) disagrees with metric '{primary.name}' "
                        f"{field} ({primary.__getattribute__(field)}); align them and version the contract"
                    )

    try:
        return Scenario(
            id=raw["id"],
            objective=raw["objective"],
            problem=raw["problem"],
            initiative=raw["initiative"],
            contract=contract,
            metrics=metrics,
            observations=[_parse_observation(o, names) for o in raw.get("observations", [])],
            evidence=[Evidence(**e) for e in raw.get("evidence", [])],
            costs=costs,
            context=raw.get("context", {}),
            weights=raw.get("weights", {}),
            policies=raw.get("policies", {}),
        )
    except TypeError as exc:
        raise ValueError(f"scenario '{raw['id']}' has an invalid field: {exc}") from exc


def load(path: str | Path) -> Scenario:
    with open(path, encoding="utf-8") as handle:
        return from_dict(json.load(handle))


def fixture(name: str) -> Scenario:
    # Allowlist against the bundled directory so user input can't escape it.
    if name not in fixtures():
        raise FileNotFoundError(f"unknown fixture '{name}'; available: {fixtures()}")
    return load(DEFAULT_SCENARIO_DIR / f"{name}.json")


def fixtures() -> list[str]:
    return sorted(p.stem for p in DEFAULT_SCENARIO_DIR.glob("*.json"))
