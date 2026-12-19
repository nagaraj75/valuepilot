"""ValuePilot CLI: python -m valuepilot demo|assess|list|serve|capabilities|llm-check."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import scenario as scenario_io
from .extensions import capabilities
from .orchestrator import Orchestrator
from .report import to_json, to_markdown
from .store import get_store, store_info


def _write_outputs(assessment, scenario, out_dir: str) -> None:
    target = Path(out_dir)
    target.mkdir(parents=True, exist_ok=True)
    stem = f"assessment-{assessment.initiative_id.lower()}"
    (target / f"{stem}.json").write_text(to_json(assessment, scenario), encoding="utf-8")
    (target / f"{stem}.md").write_text(to_markdown(assessment), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="valuepilot", description="ValuePilot value-intelligence pipeline")
    sub = parser.add_subparsers(dest="command", required=True)

    demo = sub.add_parser("demo", help="run a bundled scenario through the 8-stage workflow")
    demo.add_argument("fixture", nargs="?", default="onboarding", help="scenario fixture name (see 'list')")
    demo.add_argument("--json", action="store_true", help="print JSON instead of Markdown")
    demo.add_argument("--out", help="directory to write assessment .json and .md files")

    assess = sub.add_parser("assess", help="run a scenario JSON file through the 8-stage workflow")
    assess.add_argument("path", help="path to a scenario JSON file")
    assess.add_argument("--json", action="store_true", help="print JSON instead of Markdown")
    assess.add_argument("--out", help="directory to write assessment .json and .md files")

    sub.add_parser("list", help="list bundled scenario fixtures")

    serve = sub.add_parser("serve", help="launch the local web UI and API")
    serve.add_argument("--host", default="127.0.0.1", help="bind address (default: 127.0.0.1)")
    serve.add_argument("--port", type=int, default=8000, help="port (default: 8000)")

    sub.add_parser("capabilities", help="print configured backends, connectors, and reserved extension points as JSON")
    sub.add_parser("llm-check", help="test the optional LLM narration endpoint when configured")

    args = parser.parse_args(argv)

    if args.command == "list":
        print("\n".join(scenario_io.fixtures()))
        return 0

    if args.command == "serve":
        from .web import serve as serve_web
        try:
            serve_web(args.host, args.port)
        except OSError as exc:
            print(f"error: cannot start server on {args.host}:{args.port}: {exc}", file=sys.stderr)
            return 2
        return 0

    if args.command == "capabilities":
        print(json.dumps(capabilities(store_info(get_store())), indent=2))
        return 0

    if args.command == "llm-check":
        from .llm import LLM
        llm = LLM()
        if not llm.enabled:
            print("LLM narration is disabled (offline default). To test later set VALUE_PILOT_LLM=openai, "
                  "OPENAI_API_KEY, OPENAI_BASE_URL, and VALUE_PILOT_MODEL.")
            return 0
        text = llm.narrative("valuepilot_llm_check", {"task": "Confirm the narration endpoint responds."})
        print(text or "(empty response)")
        return 0 if text and not text.startswith("[narration unavailable") else 1

    try:
        sc = scenario_io.fixture(args.fixture) if args.command == "demo" else scenario_io.load(args.path)
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    assessment = Orchestrator().run(sc)
    if args.out:
        _write_outputs(assessment, sc, args.out)
    if args.json:
        print(to_json(assessment, sc))
    else:
        print(to_markdown(assessment))

    disposition = (assessment.decision or {}).get("disposition")
    return 0 if disposition in ("accept", "conditional_accept") else 1


if __name__ == "__main__":
    raise SystemExit(main())
