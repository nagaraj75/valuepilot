"""WSGI app for ValuePilot (used by Vercel and the local `serve` command).

Stdlib only: serves the UI, the streaming/live demo, the Scenario Lab, the
assess/portfolio API with cookie auth, rate limiting, and structured logs.
Run locally with:  python3 -m valuepilot serve
"""

from __future__ import annotations

import base64
import json
import os
import queue
import secrets
import sys
import threading
import time
import traceback
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib import parse

from . import auth, scenario as scenario_io
from .extensions import capabilities
from .orchestrator import Orchestrator
from .report import to_dict, to_markdown
from .store import NullStore, StoreError, _load_dotenv, build_record, get_store, store_info

UI_HTML = Path(__file__).with_name("ui.html").read_text(encoding="utf-8")
STATIC_DIR = Path(__file__).with_name("static")

# Phase 1: Manual Stage Gates - in-memory registry for paused assessments
_ASSESS_GATES: dict[str, dict[str, Any]] = {}
_ASSESS_GATE_QUEUES: dict[str, queue.Queue[str]] = {}
_ASSESS_GATES_LOCK = threading.Lock()

# Phase 3: Evidence attachments and inline comments storage
_ASSESS_EVIDENCE: dict[str, list[dict[str, Any]]] = {}  # request_id -> list of evidence
_ASSESS_COMMENTS: dict[str, list[dict[str, Any]]] = {}  # request_id -> list of comments (event_index -> comment)
_ASSESS_EVIDENCE_LOCK = threading.Lock()
_ASSESS_COMMENTS_LOCK = threading.Lock()


def _register_gate(request_id: str, stage: str, run: Any, scenario: Any, agents_run: list[str]) -> queue.Queue[str]:
    """Register a paused assessment at a gate, returning a queue for continuation signals."""
    gate_queue: queue.Queue[str] = queue.Queue()
    with _ASSESS_GATES_LOCK:
        _ASSESS_GATES[request_id] = {
            "stage": stage,
            "run": run,
            "scenario": scenario,
            "agents_run": agents_run,
            "created_at": time.time(),
        }
        _ASSESS_GATE_QUEUES[request_id] = gate_queue
    return gate_queue


def _add_evidence(request_id: str, evidence: dict[str, Any]) -> None:
    """Add evidence attachment for a request."""
    with _ASSESS_EVIDENCE_LOCK:
        if request_id not in _ASSESS_EVIDENCE:
            _ASSESS_EVIDENCE[request_id] = []
        _ASSESS_EVIDENCE[request_id].append({
            **evidence,
            "attached_at": time.time(),
            "id": f"ev-{len(_ASSESS_EVIDENCE[request_id]) + 1}",
        })


def _get_evidence(request_id: str) -> list[dict[str, Any]]:
    """Get all evidence for a request."""
    with _ASSESS_EVIDENCE_LOCK:
        return _ASSESS_EVIDENCE.get(request_id, [])


def _add_comment(request_id: str, event_index: int, comment: str, author: str = "operator") -> None:
    """Add inline comment to an audit event."""
    with _ASSESS_COMMENTS_LOCK:
        if request_id not in _ASSESS_COMMENTS:
            _ASSESS_COMMENTS[request_id] = []
        _ASSESS_COMMENTS[request_id].append({
            "event_index": event_index,
            "comment": comment,
            "author": author,
            "created_at": time.time(),
        })


def _get_comments(request_id: str, event_index: int | None = None) -> list[dict[str, Any]]:
    """Get comments for a request, optionally filtered by event index."""
    with _ASSESS_COMMENTS_LOCK:
        comments = _ASSESS_COMMENTS.get(request_id, [])
        if event_index is not None:
            return [c for c in comments if c["event_index"] == event_index]
        return comments


def _pop_gate(request_id: str) -> dict[str, Any] | None:
    """Retrieve and remove a paused assessment gate."""
    with _ASSESS_GATES_LOCK:
        _ASSESS_GATE_QUEUES.pop(request_id, None)
        return _ASSESS_GATES.pop(request_id, None)


def _get_gate(request_id: str) -> dict[str, Any] | None:
    """Peek at a paused assessment gate without removing it."""
    with _ASSESS_GATES_LOCK:
        return _ASSESS_GATES.get(request_id)


def _get_gate_queue(request_id: str) -> queue.Queue[str] | None:
    """Get the continuation queue for a gate."""
    with _ASSESS_GATES_LOCK:
        return _ASSESS_GATE_QUEUES.get(request_id)


def _signal_gate(request_id: str, action: str) -> bool:
    """Signal a gate to continue/edit/abort. Returns True if gate was found and signaled."""
    gate_queue = _get_gate_queue(request_id)
    if gate_queue:
        _log("info", "signaling_gate", request_id=request_id, action=action, queue_id=id(gate_queue))
        gate_queue.put(action)
        return True
    _log("warning", "gate_queue_not_found", request_id=request_id)
    return False


def _cleanup_stale_gates(max_age_seconds: int = 3600) -> None:
    """Remove gates older than max_age_seconds."""
    now = time.time()
    with _ASSESS_GATES_LOCK:
        stale = [rid for rid, g in _ASSESS_GATES.items() if now - g["created_at"] > max_age_seconds]
        for rid in stale:
            _ASSESS_GATES.pop(rid, None)
            _ASSESS_GATE_QUEUES.pop(rid, None)
STATIC_TYPES = {
    "logo.png": "image/png",
    "factory-engine.jpg": "image/jpeg",
}
MAX_BODY_BYTES = 1_000_000
RATE_LIMITS = {
    "demo": (60, 60),
    "assess": (20, 60),
    "login": (10, 300),
}
DEFAULT_PUBLIC_URL = "https://valuepilot-nine.vercel.app"
BASE_SECURITY_HEADERS = [
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("Permissions-Policy", "camera=(), microphone=(), geolocation=()"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
]
SECURITY_HEADERS = [
    *BASE_SECURITY_HEADERS,
    (
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
        "base-uri 'self'; form-action 'self'",
    ),
]


def _html_security_headers(nonce: str) -> list[tuple[str, str]]:
    csp = (
        f"default-src 'self'; img-src 'self' data:; "
        f"style-src 'self' 'unsafe-inline'; "
        f"style-src-elem 'self' 'nonce-{nonce}'; "
        f"style-src-attr 'unsafe-inline'; "
        f"script-src 'self' 'nonce-{nonce}'; "
        f"connect-src 'self'; frame-ancestors 'none'; "
        f"base-uri 'self'; form-action 'self'"
    )
    return [*BASE_SECURITY_HEADERS, ("Content-Security-Policy", csp)]


def _public_origin(environ: dict[str, Any]) -> str:
    configured = (os.environ.get("VALUEPILOT_PUBLIC_URL") or "").strip().rstrip("/")
    if configured:
        return configured
    host = (environ.get("HTTP_X_FORWARDED_HOST") or environ.get("HTTP_HOST") or "").strip()
    if host:
        proto = (environ.get("HTTP_X_FORWARDED_PROTO") or environ.get("wsgi.url_scheme") or "https").split(",")[0].strip()
        if proto in ("http", "https"):
            return f"{proto}://{host}"
    return DEFAULT_PUBLIC_URL


class RequestError(Exception):
    def __init__(self, status: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class RateLimiter:
    """In-memory sliding-window limiter per client and bucket."""

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, key: str, limit: int, window: float) -> float:
        now = time.monotonic()
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            cutoff = now - window
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= limit:
                return max(0.1, window - (now - hits[0]))
            hits.append(now)
            return 0.0

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


rate_limiter = RateLimiter()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _log(level: str, event: str, **fields: Any) -> None:
    record = {"ts": _now_iso(), "level": level, "event": event, **fields}
    print(json.dumps(record, default=str), file=sys.stderr if level == "error" else sys.stdout, flush=True)


def _client_ip(environ: dict[str, Any]) -> str:
    if os.getenv("VERCEL"):
        forwarded = (environ.get("HTTP_X_FORWARDED_FOR") or "").split(",")[0].strip()
        if forwarded:
            return forwarded
    return environ.get("REMOTE_ADDR") or "local"


def _check_rate(
    start_response: Callable[..., Any],
    environ: dict[str, Any],
    bucket: str,
    request_id: str,
) -> Iterable[bytes] | None:
    limit, window = RATE_LIMITS[bucket]
    retry = rate_limiter.check(f"{bucket}:{_client_ip(environ)}", limit, window)
    if not retry:
        return None
    return _json_response(
        start_response,
        "429 Too Many Requests",
        {
            "error": "Too many requests; slow down and retry shortly.",
            "retry_after_seconds": round(retry, 1),
            "request_id": request_id,
        },
        extra=[("Retry-After", str(int(retry) + 1))],
    )


def _require_json(environ: dict[str, Any]) -> None:
    content_type = (environ.get("CONTENT_TYPE") or "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise RequestError("415 Unsupported Media Type", "Content-Type must be application/json")


def _read_json(environ: dict[str, Any]) -> Any:
    _require_json(environ)
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError:
        raise RequestError("400 Bad Request", "invalid Content-Length") from None
    if length < 0:
        raise RequestError("400 Bad Request", "invalid Content-Length")
    if length > MAX_BODY_BYTES:
        raise RequestError("413 Payload Too Large", f"request body exceeds {MAX_BODY_BYTES} bytes")
    raw = environ.get("wsgi.input").read(length) if length else b""
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RequestError("400 Bad Request", "request body must be valid UTF-8 JSON") from None


def assess_payload(payload: Any) -> dict[str, Any]:
    """Resolve a JSON request body to an assessment, validating trust boundaries."""
    if not isinstance(payload, dict):
        raise ValueError("request body must be a JSON object")
    if "fixture" in payload:
        name = payload["fixture"]
        if not isinstance(name, str) or not name:
            raise ValueError("'fixture' must be a non-empty string")
        scenario = scenario_io.fixture(name)
    elif "scenario" in payload:
        scenario = scenario_io.from_dict(payload["scenario"])
    else:
        raise ValueError("provide either 'fixture' (bundled name) or 'scenario' (scenario JSON object)")
    assessment = Orchestrator().run(scenario)
    return {"assessment": to_dict(assessment, scenario), "markdown": to_markdown(assessment)}


def _respond(
    start_response: Callable[..., Any],
    status: str,
    body: bytes,
    content_type: str,
    extra: list[tuple[str, str]] | None = None,
) -> Iterable[bytes]:
    headers = [
        ("Content-Type", content_type),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
        *SECURITY_HEADERS,
        *(extra or []),
    ]
    start_response(status, headers)
    return [body]


def _json_response(
    start_response: Callable[..., Any],
    status: str,
    payload: dict[str, Any],
    extra: list[tuple[str, str]] | None = None,
) -> Iterable[bytes]:
    return _respond(
        start_response,
        status,
        json.dumps(payload, default=str).encode("utf-8"),
        "application/json; charset=utf-8",
        extra,
    )


def _raw_fixture(name: str) -> dict[str, Any] | None:
    if name not in scenario_io.fixtures():
        return None
    return json.loads((scenario_io.DEFAULT_SCENARIO_DIR / f"{name}.json").read_text(encoding="utf-8"))


def _auth_gate(
    environ: dict[str, Any], start_response: Callable[..., Any]
) -> Iterable[bytes] | None:
    if auth.is_authenticated(environ):
        return None
    request_id = environ.get("valuepilot.request_id")
    if not auth.access_token():
        return _json_response(
            start_response,
            "503 Service Unavailable",
            {
                "error": "Access control is not configured. Set VALUEPILOT_ACCESS_TOKEN.",
                "auth_required": True,
                "configured": False,
                "request_id": request_id,
            },
        )
    return _json_response(
        start_response,
        "401 Unauthorized",
        {
            "error": "Sign in required.",
            "auth_required": True,
            "configured": True,
            "request_id": request_id,
        },
    )


def _sse(event: str, data: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n".encode("utf-8")


def _demo_stream(name: str, raw: dict[str, Any], request_id: str) -> Iterable[bytes]:
    """Run the pipeline on a worker thread and yield each audit event as SSE."""
    events: queue.Queue[tuple[str, dict[str, Any]] | None] = queue.Queue()

    def work() -> None:
        try:
            scenario = scenario_io.fixture(name)
            assessment = Orchestrator(on_event=lambda entry: events.put(("audit", entry))).run(scenario)
            events.put(
                (
                    "result",
                    {
                        "assessment": to_dict(assessment, scenario),
                        "markdown": to_markdown(assessment),
                        "fixture": raw,
                    },
                )
            )
        except Exception:
            _log("error", "demo_stream_failed", request_id=request_id, traceback=traceback.format_exc()[-2000:])
            events.put(("error", {"error": "pipeline failed", "request_id": request_id}))
        finally:
            events.put(None)

    threading.Thread(target=work, daemon=True, name=f"vp-stream-{request_id}").start()
    yield b": stream-open\n\n"
    while True:
        item = events.get()
        if item is None:
            break
        kind, data = item
        yield _sse(kind, data)
    yield _sse("done", {})


def _assess_stream(payload: dict[str, Any], request_id: str) -> Iterable[bytes]:
    """Run the assessment pipeline synchronously in the generator, yielding events as SSE.
    
    Phase 2: Manual gates with human judgment injection.
    - Plan Gate: Contract editor (metrics, targets, guardrails)
    - Challenge Gate: Findings resolution panel
    - Final Gate: Approval dialog (accept/conditional/reject/defer + justification)
    
    Gates wait for `/api/assess/continue` with action payload.
    """
    _cleanup_stale_gates()

    def _sse_yield(event: str, data: dict[str, Any]) -> Iterable[bytes]:
        """Yield an SSE event with forced flush."""
        yield _sse(event, data)
        yield b": flush\n\n"

    def _wait_for_continue(request_id: str, stage: str) -> dict[str, Any]:
        """Wait for continue action from client. Returns action payload."""
        gate_queue = _register_gate(request_id, stage, run, scenario, agents_run)
        # Yield stage_ready with manual flag
        yield from _sse_yield("stage_ready", {
            "stage": stage,
            "title": _stage_title(stage),
            "summary": _stage_summary(stage, run),
            "details": _stage_details(stage, run),
            "can_continue": True,
            "can_edit": stage in ("plan", "challenge", "final_gate"),
            "auto_continue": False,  # MANUAL - wait for continue endpoint
            "stage_data": _stage_data(stage, run),
        })
        # Wait for continue action
        action = gate_queue.get()
        _log("info", "continue_received", request_id=request_id, stage=stage, action=action.get("action"))
        return action

    def _stage_title(stage: str) -> str:
        titles = {
            "understand": "Understand",
            "decompose": "Decompose",
            "plan": "Plan Gate",
            "execute": "Execute Gate",
            "challenge": "Challenge Gate",
            "verify": "Verification Gate",
            "final_gate": "Final Gate",
        }
        return titles.get(stage, stage.title())

    def _stage_summary(stage: str, run: Any) -> str:
        if run.blocked:
            return run.blocked_reason or f"{stage} requires attention"
        summaries = {
            "plan": "Review and approve measurement contract",
            "challenge": "Resolve critical findings before proceeding",
            "final_gate": "Approve final value decision",
        }
        return summaries.get(stage, f"{stage} gate")

    def _stage_details(stage: str, run: Any) -> list[str]:
        if stage == "plan":
            plan_out = run.outputs.get("planning")
            return plan_out.data.get("missing_fields", []) if plan_out else ["Contract incomplete"]
        elif stage == "challenge":
            critical = [f for f in run.findings if f.severity == "critical" and not f.resolved]
            return [f.message for f in critical]
        elif stage == "final_gate":
            decision = run.outputs.get("final_gate")
            return decision.data.get("rationale", []) if decision else ["Decision pending"]
        return []

    def _stage_data(stage: str, run: Any) -> dict:
        if stage == "plan":
            plan_out = run.outputs.get("planning")
            return plan_out.data if plan_out else {}
        elif stage == "challenge":
            critical = [f for f in run.findings if f.severity == "critical" and not f.resolved]
            material = [f for f in run.findings if f.severity == "material" and not f.resolved]
            return {
                "critical_findings": [{"id": f.id, "message": f.message, "criterion": f.criterion, "resolved": f.resolved} for f in critical],
                "material_findings": [{"id": f.id, "message": f.message, "criterion": f.criterion, "resolved": f.resolved, "accepted_by_governance": f.accepted_by_governance} for f in material],
            }
        elif stage == "final_gate":
            decision = run.outputs.get("final_gate")
            return decision.data if decision else {}
        return {}

    # Validate and load scenario
    if "fixture" in payload:
        name = payload["fixture"]
        raw = _raw_fixture(name) if isinstance(name, str) and name else None
        if raw is None:
            yield from _sse_yield("error", {"error": f"unknown fixture '{name}'", "request_id": request_id})
            yield _sse("done", {})
            return
        scenario = scenario_io.fixture(name)
    elif "scenario" in payload:
        raw = payload["scenario"]
        scenario = scenario_io.from_dict(raw)
    else:
        yield from _sse_yield("error", {"error": "provide either 'fixture' or 'scenario'", "request_id": request_id})
        yield _sse("done", {})
        return

    from .orchestrator import Orchestrator, PRODUCERS, JUDGES
    from .agents import (
        UnderstandingAgent, DecompositionAgent, PlanningAgent, ExecutionAgent,
        AttributionAgent, ChallengeAgent, VerificationAgent, RefinementAgent,
        AgentPerformanceAgent, FinalGateAgent, _deltas, _primary
    )
    from .llm import LLM
    from .models import Run
    from .value import composite_score, financial_value, guardrail_breached, classify_outcome
    import time as _time

    llm = LLM()

    _start_time = _time.monotonic()
    yield from _sse_yield("audit", {
        "at": _time.strftime("%Y-%m-%dT%H:%M:%S", _time.gmtime()),
        "elapsed_ms": 0.0,
        "stage": "workflow",
        "event": "started",
        "detail": {"scenario": scenario.id, "initiative": scenario.initiative.get("id")},
    })

    # Buffer run.log entries; flushed to the client between stages by _beat().
    pending_events: list[dict[str, Any]] = []
    run = Run(scenario=scenario, on_event=pending_events.append)
    agents_run = []

    def _beat() -> Iterable[bytes]:
        """Flush pending audit events, then pause so each stage is visible."""
        while pending_events:
            yield from _sse_yield("audit", pending_events.pop(0))
        _time.sleep(0.35)

    def run_agent_sync(agent_cls, stage_name: str, *args) -> Any:
        agent = agent_cls(llm)
        run.log(agent.stage, "agent_started", {"agent": agent.name, "instance": agent.instance})
        before = llm.cost()
        started = _time.monotonic()
        if agent.__class__.__name__ == "AgentPerformanceAgent":
            output = agent.run(scenario, run, *args)
        else:
            output = agent.run(scenario, run)
        duration_ms = round((_time.monotonic() - started) * 1000, 1)
        run.agent_cost[agent.name] = round(llm.cost() - before, 4)
        run.outputs[agent.name] = output
        run.log(
            agent.stage, "agent_completed",
            {
                "agent": agent.name,
                "status": output.status,
                "confidence": output.confidence,
                "findings": len(output.findings),
                "recommendation": output.recommendation,
                "duration_ms": duration_ms,
                "cost_usd": run.agent_cost[agent.name],
            },
        )
        return output

    # ===== STAGE 1: Understand =====
    out = run_agent_sync(UnderstandingAgent, "understand", scenario)
    if out.status != "complete":
        run.blocked = "understand"
        run.blocked_reason = "; ".join(out.findings) or "business objective is not ready"
    yield from _beat()

    # ===== STAGE 2: Decompose =====
    if not run.blocked:
        out = run_agent_sync(DecompositionAgent, "decompose", scenario)
        if out.status == "blocked":
            run.blocked = "decompose"
            run.blocked_reason = "; ".join(out.findings) or "outcome decomposition failed"
    yield from _beat()

    # ===== STAGE 3: Plan =====
    if not run.blocked:
        out = run_agent_sync(PlanningAgent, "plan", scenario)
        if out.status != "complete":
            run.blocked = "plan"
            run.blocked_reason = "; ".join(out.findings) or "measurement contract not approved"
            run.log("plan", "gate_blocked", {"reason": "measurement contract not approved"})
        else:
            run.log("plan", "gate_passed", {"contract_version": out.data.get("contract_version")})
    yield from _beat()

    # GATE 3: Plan Gate (MANUAL - contract editor)
    if run.blocked:
        action = yield from _wait_for_continue(request_id, "plan")
        if action.get("action") == "continue":
            # Apply contract edits if provided
            if "contract" in action:
                # Update contract in scenario
                scenario.contract.update(action["contract"])
            run.blocked = None
            run.blocked_reason = None
            run.log("plan", "gate_passed", {"contract_version": scenario.contract.get("version", 1)})
        elif action.get("action") == "abort":
            yield from _sse_yield("result", {"assessment": None, "markdown": "", "fixture": raw, "persisted": False, "aborted": True, "reason": "abort"})
            yield _sse("done", {})
            yield b": final-flush\n\n"
            return

    # ===== STAGE 4: Execute + Attribution =====
    if not run.blocked:
        out = run_agent_sync(ExecutionAgent, "execute", scenario)
        if out.status != "complete":
            run.blocked = "execute"
            run.blocked_reason = "; ".join(out.findings[-2:]) or "execution evidence is incomplete"
            run.log("execute", "gate_blocked", {"reason": run.blocked_reason})
        else:
            run.log("execute", "gate_passed", {"ladder": out.data.get("ladder")})

    if not run.blocked:
        run_agent_sync(AttributionAgent, "execute", scenario)
    yield from _beat()

    # ===== STAGE 5: Challenge =====
    if not run.blocked:
        run_agent_sync(ChallengeAgent, "challenge", scenario)
    yield from _beat()

    # GATE 5: Challenge Gate (MANUAL - findings resolution)
    critical_open = [f for f in run.findings if f.severity == "critical" and not f.resolved]
    material_open = [f for f in run.findings if f.severity == "material" and not f.resolved]
    if not run.blocked and material_open and not critical_open:
        run.log("challenge", "gate_returned_for_refinement", {"material": len(material_open)})
    elif critical_open:
        run.blocked = "challenge"
        run.log("challenge", "gate_blocked_by_critical", {"critical": [f.id for f in critical_open]})

    if run.blocked and run.blocked == "challenge":
        action = yield from _wait_for_continue(request_id, "challenge")
        if action.get("action") == "continue":
            # Apply finding resolutions
            for res in action.get("resolutions", []):
                fid = res.get("finding_id")
                finding = next((f for f in run.findings if f.id == fid), None)
                if finding:
                    finding.resolved = res.get("resolved", False)
                    finding.accepted_by_governance = res.get("accepted_by_governance", False)
            run.blocked = None
            run.blocked_reason = None
            run.log("challenge", "gate_passed", {})
        elif action.get("action") == "abort":
            yield from _sse_yield("result", {"assessment": None, "markdown": "", "fixture": raw, "persisted": False, "aborted": True, "reason": "abort"})
            yield _sse("done", {})
            yield b": final-flush\n\n"
            return

    # ===== STAGE 6: Refine (if needed) =====
    if not run.blocked and material_open and not critical_open:
        run.iterations += 1
        run_agent_sync(RefinementAgent, "refine", scenario)
    yield from _beat()

    # ===== STAGE 7: Verify =====
    if not run.blocked:
        run_agent_sync(VerificationAgent, "verify", scenario)
    yield from _beat()

    # GATE 6: Verify Gate (MANUAL)
    verification = run.outputs.get("verification")
    if verification and verification.data.get("status") == "fail":
        run.blocked = "verify"

    if run.blocked and run.blocked == "verify":
        action = yield from _wait_for_continue(request_id, "verify")
        if action.get("action") == "continue":
            run.blocked = None
        elif action.get("action") == "abort":
            yield from _sse_yield("result", {"assessment": None, "markdown": "", "fixture": raw, "persisted": False, "aborted": True, "reason": "abort"})
            yield _sse("done", {})
            yield b": final-flush\n\n"
            return

    # ===== STAGE 8: Final Gate =====
    gate_output = run_agent_sync(FinalGateAgent, "final_gate", scenario)
    decision = gate_output.data["decision"]
    yield from _beat()

    # GATE 7: Final Gate (MANUAL - approval dialog)
    requires_human = decision.get("requires_human_approval", False)
    if requires_human:
        action = yield from _wait_for_continue(request_id, "final_gate")
        if action.get("action") == "continue":
            # Apply decision override
            override = action.get("decision_override", {})
            decision.update(override)
        elif action.get("action") == "abort":
            yield from _sse_yield("result", {"assessment": None, "markdown": "", "fixture": raw, "persisted": False, "aborted": True, "reason": "abort"})
            yield _sse("done", {})
            yield b": final-flush\n\n"
            return

    # ===== STAGE 9: Learning Feedback =====
    run_agent_sync(AgentPerformanceAgent, "learning", decision)
    yield from _beat()

    # ===== COMPLETE =====
    from .orchestrator import Orchestrator as OrchestratorClass
    orch = OrchestratorClass(llm)
    assessment = orch._assessment(run, decision)

    yield from _sse_yield("result", {
        "assessment": to_dict(assessment, scenario),
        "markdown": to_markdown(assessment),
        "fixture": raw,
        "persisted": False,
    })

    yield _sse("done", {})
    yield b": final-flush\n\n"


def _assess_continue(environ: dict[str, Any], start_response: Callable[..., Any], request_id: str, action: str, target_request_id: str) -> Iterable[bytes]:
    """Handle continue/edit/abort action for a paused assessment gate."""
    gate_data = _get_gate(target_request_id)
    if not gate_data:
        return _json_response(
            start_response, "404 Not Found",
            {"error": "no pending gate for this request_id", "request_id": request_id}
        )

    # Signal the gate queue to resume the worker
    if _signal_gate(target_request_id, action):
        # If action is abort or edit, clean up the gate
        if action in ("abort", "edit"):
            _pop_gate(target_request_id)
        return _json_response(
            start_response, "200 OK",
            {"status": "signaled", "action": action, "request_id": request_id}
        )
    else:
        return _json_response(
            start_response, "500 Internal Server Error",
            {"error": "gate queue not found", "request_id": request_id}
        )


def _assess_export(request_id: str, fmt: str, start_response: Callable[..., Any]) -> Iterable[bytes]:
    """Export annotated assessment run as JSON or PDF."""
    gate_data = _get_gate(request_id)
    if not gate_data:
        return _json_response(
            start_response, "404 Not Found",
            {"error": "no assessment found for this request_id", "request_id": request_id}
        )

    # Get assessment data from the gate
    run = gate_data.get("run")
    scenario = gate_data.get("scenario")
    if not run or not run.outputs.get("final_gate"):
        return _json_response(
            start_response, "404 Not Found",
            {"error": "assessment not complete", "request_id": request_id}
        )

    decision = run.outputs["final_gate"].data["decision"]
    assessment_data = {
        "request_id": request_id,
        "scenario_id": scenario.id if scenario else "unknown",
        "initiative_id": scenario.initiative.get("id") if scenario else "unknown",
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "decision": decision,
        "evidence": _get_evidence(request_id),
        "comments": _get_comments(request_id),
        "audit_trail": run.audit if hasattr(run, "audit") else [],
    }

    if fmt == "pdf":
        # Generate simple PDF content (in practice, would use a proper PDF library)
        pdf_content = f"""ValuePilot Assessment Export
Request ID: {request_id}
Scenario: {assessment_data['scenario_id']}
Initiative: {assessment_data['initiative_id']}
Exported: {assessment_data['exported_at']}

Decision: {decision.get('disposition', '—')}
Outcome State: {decision.get('outcome_state', '—')}
Confidence: {decision.get('confidence', '—')}
Net Value: ${decision.get('net_value', '—')}
ROI: {decision.get('roi_pct', '—')}

Rationale:
{chr(10).join('- ' + r for r in decision.get('rationale', []))}

Follow-ups:
{chr(10).join('- ' + f for f in decision.get('follow_ups', []))}

Evidence ({len(assessment_data['evidence'])} items):
{chr(10).join(f'- {e.get("id", "?")} ({e.get("type", "?")}): {e.get("description", "")}' for e in assessment_data['evidence'])}

Comments ({len(assessment_data['comments'])} items):
{chr(10).join(f'- Event #{c["event_index"]} by {c["author"]}: {c["comment"]}' for c in assessment_data['comments'])}
"""
        return _json_response(
            start_response, "200 OK",
            {"format": "pdf", "content_base64": base64.b64encode(pdf_content.encode()).decode()},
            extra=[("Content-Type", "application/json")]
        )
    else:
        return _json_response(
            start_response, "200 OK",
            {"format": "json", "data": assessment_data},
            extra=[("Content-Type", "application/json")]
        )


def _route(environ: dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
    method = environ.get("REQUEST_METHOD", "GET").upper()
    raw_path = environ.get("PATH_INFO") or "/"
    path = raw_path.rstrip("/") or "/"
    segments = [parse.unquote(s) for s in path.split("/") if s]
    request_id = environ.get("valuepilot.request_id", "")

    if path == "/healthz":
        return _json_response(start_response, "200 OK", {"status": "ok"})

    if method in ("GET", "HEAD") and path in ("/", "/index.html"):
        nonce = secrets.token_urlsafe(16)
        rendered = (
            UI_HTML.replace("<style>", f'<style nonce="{nonce}">', 1)
            .replace("<script>", f'<script nonce="{nonce}">', 1)
        )
        body = rendered.encode("utf-8")
        headers = [
            ("Content-Type", "text/html; charset=utf-8"),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"),
            *_html_security_headers(nonce),
        ]
        start_response("200 OK", headers)
        return [b""] if method == "HEAD" else [body]

    if method in ("GET", "HEAD") and path == "/robots.txt":
        origin = _public_origin(environ)
        robots = f"User-agent: *\nAllow: /\nDisallow: /api/\nSitemap: {origin}/sitemap.xml\n"
        body = robots.encode("utf-8")
        headers = [
            ("Content-Type", "text/plain; charset=utf-8"),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "public, max-age=3600"),
            *SECURITY_HEADERS,
        ]
        start_response("200 OK", headers)
        return [b""] if method == "HEAD" else [body]

    if method in ("GET", "HEAD") and path == "/sitemap.xml":
        origin = _public_origin(environ)
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            f"  <url><loc>{origin}/</loc></url>\n"
            "</urlset>\n"
        )
        body = xml.encode("utf-8")
        headers = [
            ("Content-Type", "application/xml; charset=utf-8"),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "public, max-age=3600"),
            *SECURITY_HEADERS,
        ]
        start_response("200 OK", headers)
        return [b""] if method == "HEAD" else [body]

    if method in ("GET", "HEAD") and segments[:1] == ["static"] and len(segments) == 2:
        name = segments[1]
        content_type = STATIC_TYPES.get(name)
        if content_type is None:
            return _json_response(start_response, "404 Not Found", {"error": "not found", "request_id": request_id})
        body = (STATIC_DIR / name).read_bytes()
        headers = [
            ("Content-Type", content_type),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "public, max-age=86400"),
            *SECURITY_HEADERS,
        ]
        start_response("200 OK", headers)
        return [b""] if method == "HEAD" else [body]

    if method == "GET" and path == "/api/auth/status":
        return _json_response(start_response, "200 OK", auth.status(environ))

    if method == "POST" and path == "/api/auth/login":
        limited = _check_rate(start_response, environ, "login", request_id)
        if limited:
            return limited
        payload = _read_json(environ)
        if not isinstance(payload, dict):
            raise RequestError("400 Bad Request", "request body must be a JSON object")
        if not auth.access_token():
            return _json_response(
                start_response,
                "503 Service Unavailable",
                {
                    "error": "Access control is not configured. Set VALUEPILOT_ACCESS_TOKEN.",
                    "auth_required": True,
                    "configured": False,
                },
            )
        if not auth.check_token(payload.get("token")):
            _log("warning", "auth_failed", request_id=request_id, client=_client_ip(environ))
            return _json_response(start_response, "401 Unauthorized", {"error": "Invalid access token."})
        _log("info", "auth_login", request_id=request_id, client=_client_ip(environ))
        return _json_response(
            start_response,
            "200 OK",
            {"authenticated": True, "required": True},
            extra=[("Set-Cookie", auth.session_cookie(auth.make_session(), environ))],
        )

    if method == "POST" and path == "/api/auth/logout":
        _require_json(environ)
        return _json_response(
            start_response,
            "200 OK",
            {"authenticated": not auth.auth_required()},
            extra=[("Set-Cookie", auth.clear_cookie(environ))],
        )

    if method == "GET" and path == "/api/capabilities":
        caps = capabilities(store_info(get_store()))
        caps["auth"] = auth.status(environ)
        return _json_response(start_response, "200 OK", caps)

    if method == "GET" and path == "/api/demo/stream":
        limited = _check_rate(start_response, environ, "demo", request_id)
        if limited:
            return limited
        query = parse.parse_qs(environ.get("QUERY_STRING") or "")
        name = (query.get("fixture") or ["onboarding"])[0]
        raw = _raw_fixture(name)
        if raw is None:
            return _json_response(start_response, "404 Not Found", {"error": "unknown fixture"})
        headers = [
            ("Content-Type", "text/event-stream; charset=utf-8"),
            ("Cache-Control", "no-cache, no-transform"),
            ("X-Accel-Buffering", "no"),
            *SECURITY_HEADERS,
        ]
        start_response("200 OK", headers)
        return _demo_stream(name, raw, request_id)

    if path == "/api/demo" and method in ("GET", "POST"):
        limited = _check_rate(start_response, environ, "demo", request_id)
        if limited:
            return limited
        if method == "GET":
            query = parse.parse_qs(environ.get("QUERY_STRING") or "")
            name = (query.get("fixture") or ["onboarding"])[0]
            raw = _raw_fixture(name)
            if raw is None:
                return _json_response(start_response, "404 Not Found", {"error": "unknown fixture"})
            payload: dict[str, Any] = {"fixture": name}
        else:
            payload = _read_json(environ)
            if not isinstance(payload, dict):
                raise RequestError("400 Bad Request", "request body must be a JSON object")
            if "fixture" in payload:
                name = payload["fixture"]
                raw = _raw_fixture(name) if isinstance(name, str) and name else None
            elif "scenario" in payload:
                raw = payload["scenario"]
            else:
                raw = None
        try:
            result = assess_payload(payload)
        except (ValueError, FileNotFoundError) as exc:
            return _json_response(start_response, "400 Bad Request", {"error": str(exc)})
        result["fixture"] = raw
        result["persisted"] = False
        return _json_response(start_response, "200 OK", result)

    if method == "GET" and segments[:2] == ["api", "fixtures"] and len(segments) == 3:
        raw = _raw_fixture(segments[2])
        if raw is None:
            return _json_response(start_response, "404 Not Found", {"error": "unknown fixture"})
        return _json_response(start_response, "200 OK", raw)

    if method == "GET" and path == "/api/assessments":
        gate = _auth_gate(environ, start_response)
        if gate:
            return gate
        store = get_store()
        try:
            records = store.list() if store.enabled else []
        except StoreError as exc:
            _log("warning", "store_list_failed", request_id=request_id, error=str(exc))
            return _json_response(start_response, "502 Bad Gateway", {"error": str(exc), "store": store_info(store)})
        return _json_response(start_response, "200 OK", {"store": store_info(store), "records": records})

    if method == "GET" and segments[:2] == ["api", "assessments"] and len(segments) == 3:
        gate = _auth_gate(environ, start_response)
        if gate:
            return gate
        store = get_store()
        if not store.enabled:
            return _json_response(start_response, "404 Not Found", {"error": store.reason})
        try:
            record = store.get(segments[2])
        except StoreError as exc:
            _log("warning", "store_get_failed", request_id=request_id, error=str(exc))
            return _json_response(start_response, "502 Bad Gateway", {"error": str(exc), "store": store_info(store)})
        if record is None:
            return _json_response(start_response, "404 Not Found", {"error": "assessment not found"})
        return _json_response(start_response, "200 OK", {"record": record, "store": store_info(store)})

    if method == "POST" and path == "/api/assess":
        gate = _auth_gate(environ, start_response)
        if gate:
            return gate
        limited = _check_rate(start_response, environ, "assess", request_id)
        if limited:
            return limited
        payload = _read_json(environ)
        try:
            result = assess_payload(payload)
        except (ValueError, FileNotFoundError) as exc:
            return _json_response(start_response, "400 Bad Request", {"error": str(exc)})

        store = get_store()
        record = build_record(result["assessment"], result["markdown"])
        result["store"] = store_info(store)
        result["persisted"] = False
        result["record_id"] = None
        if store.enabled:
            try:
                store.save(record)
                result["persisted"] = True
                result["record_id"] = record["id"]
            except StoreError as exc:
                _log("warning", "store_save_failed", request_id=request_id, error=str(exc))
                result["persistence_error"] = str(exc)
        else:
            result["persistence_note"] = store.reason if isinstance(store, NullStore) else ""
        return _json_response(start_response, "200 OK", result)

    if method == "POST" and path == "/api/assess/stream":
        gate = _auth_gate(environ, start_response)
        if gate:
            return gate
        limited = _check_rate(start_response, environ, "assess", request_id)
        if limited:
            return limited
        payload = _read_json(environ)
        if not isinstance(payload, dict):
            return _json_response(start_response, "400 Bad Request", {"error": "request body must be a JSON object"})
        # Validate payload early to return proper errors before streaming starts
        if "fixture" in payload:
            name = payload["fixture"]
            if not _raw_fixture(name):
                return _json_response(start_response, "404 Not Found", {"error": f"unknown fixture '{name}'"})
        elif "scenario" not in payload:
            return _json_response(start_response, "400 Bad Request", {"error": "provide either 'fixture' or 'scenario'"})
        headers = [
            ("Content-Type", "text/event-stream; charset=utf-8"),
            ("Cache-Control", "no-cache, no-transform"),
            ("X-Accel-Buffering", "no"),
            *SECURITY_HEADERS,
        ]
        start_response("200 OK", headers)
        return _assess_stream(payload, request_id)

    if method == "POST" and path == "/api/assess/continue":
        gate = _auth_gate(environ, start_response)
        if gate:
            return gate
        limited = _check_rate(start_response, environ, "assess", request_id)
        if limited:
            return limited
        payload = _read_json(environ)
        if not isinstance(payload, dict):
            return _json_response(start_response, "400 Bad Request", {"error": "request body must be a JSON object"})
        req_id = payload.get("request_id")
        action = payload.get("action", "continue")  # continue | edit | abort
        if not req_id:
            return _json_response(start_response, "400 Bad Request", {"error": "request_id required"})
        return _assess_continue(environ, start_response, request_id, action, req_id)

    # Phase 3: Evidence upload endpoint
    if method == "POST" and path == "/api/assess/evidence":
        gate = _auth_gate(environ, start_response)
        if gate:
            return gate
        limited = _check_rate(start_response, environ, "assess", request_id)
        if limited:
            return limited
        payload = _read_json(environ)
        if not isinstance(payload, dict):
            return _json_response(start_response, "400 Bad Request", {"error": "request body must be a JSON object"})
        req_id = payload.get("request_id")
        evidence = payload.get("evidence")
        if not req_id or not evidence:
            return _json_response(start_response, "400 Bad Request", {"error": "request_id and evidence required"})
        _add_evidence(req_id, evidence)
        return _json_response(start_response, "200 OK", {"status": "ok", "evidence_id": evidence.get("id", "unknown")})

    # Phase 3: Comments endpoint
    if method == "POST" and path == "/api/assess/comments":
        gate = _auth_gate(environ, start_response)
        if gate:
            return gate
        limited = _check_rate(start_response, environ, "assess", request_id)
        if limited:
            return limited
        payload = _read_json(environ)
        if not isinstance(payload, dict):
            return _json_response(start_response, "400 Bad Request", {"error": "request body must be a JSON object"})
        req_id = payload.get("request_id")
        event_index = payload.get("event_index")
        comment = payload.get("comment")
        if not req_id or event_index is None or not comment:
            return _json_response(start_response, "400 Bad Request", {"error": "request_id, event_index, and comment required"})
        _add_comment(req_id, int(event_index), comment)
        return _json_response(start_response, "200 OK", {"status": "ok"})

    if method == "GET" and path == "/api/assess/comments":
        gate = _auth_gate(environ, start_response)
        if gate:
            return gate
        query = parse.parse_qs(environ.get("QUERY_STRING") or "")
        req_id = (query.get("request_id") or [""])[0]
        event_index = query.get("event_index")
        if not req_id:
            return _json_response(start_response, "400 Bad Request", {"error": "request_id required"})
        idx = int(event_index[0]) if event_index else None
        comments = _get_comments(req_id, idx)
        return _json_response(start_response, "200 OK", {"comments": comments})

    # Phase 3: Evidence GET endpoint
    if method == "GET" and path == "/api/assess/evidence":
        gate = _auth_gate(environ, start_response)
        if gate:
            return gate
        query = parse.parse_qs(environ.get("QUERY_STRING") or "")
        req_id = (query.get("request_id") or [""])[0]
        if not req_id:
            return _json_response(start_response, "400 Bad Request", {"error": "request_id required"})
        evidence = _get_evidence(req_id)
        return _json_response(start_response, "200 OK", {"evidence": evidence})

    # Phase 3: Export endpoint
    if method == "GET" and path == "/api/assess/export":
        gate = _auth_gate(environ, start_response)
        if gate:
            return gate
        query = parse.parse_qs(environ.get("QUERY_STRING") or "")
        req_id = (query.get("request_id") or [""])[0]
        fmt = (query.get("format") or ["json"])[0]  # json | pdf
        if not req_id:
            return _json_response(start_response, "400 Bad Request", {"error": "request_id required"})
        return _assess_export(req_id, fmt, start_response)

    return _json_response(start_response, "404 Not Found", {"error": "not found", "request_id": request_id})


def _dispatch(environ: dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
    request_id = environ.get("valuepilot.request_id", "")
    try:
        return _route(environ, start_response)
    except RequestError as exc:
        return _json_response(
            start_response,
            exc.status,
            {"error": exc.message, "request_id": request_id},
        )


def app(environ: dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
    request_id = uuid.uuid4().hex[:12]
    environ["valuepilot.request_id"] = request_id
    started = time.monotonic()
    captured: dict[str, Any] = {"status": "500 Internal Server Error"}

    def wrapped_start(status: str, headers: list[tuple[str, str]], exc_info: Any = None) -> Any:
        captured["status"] = status
        captured["started"] = True
        headers = list(headers)
        if not any(key.lower() == "x-request-id" for key, _ in headers):
            headers.append(("X-Request-Id", request_id))
        return start_response(status, headers, exc_info)

    try:
        result = _dispatch(environ, wrapped_start)
    except Exception:
        _log(
            "error",
            "unhandled_exception",
            request_id=request_id,
            path=environ.get("PATH_INFO"),
            traceback=traceback.format_exc()[-2000:],
        )
        if captured.get("started"):
            raise
        result = _json_response(
            wrapped_start,
            "500 Internal Server Error",
            {"error": "internal error", "request_id": request_id},
        )

    method = environ.get("REQUEST_METHOD", "GET").upper()
    path = environ.get("PATH_INFO") or "/"
    client = _client_ip(environ)

    def logged() -> Iterable[bytes]:
        try:
            for chunk in result:
                yield chunk
        finally:
            close = getattr(result, "close", None)
            if close is not None:
                close()
            _log(
                "info",
                "request",
                request_id=request_id,
                method=method,
                path=path,
                status=captured["status"].split(" ", 1)[0],
                duration_ms=round((time.monotonic() - started) * 1000, 1),
                client=client,
            )

    return logged()


def serve(host: str = "127.0.0.1", port: int = 8000) -> None:
    """Launch a threaded local WSGI server using only the standard library."""
    import socketserver
    from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

    # Auth gates run before any store access, so .env must be loaded at startup.
    _load_dotenv()

    class Server(socketserver.ThreadingMixIn, WSGIServer):
        daemon_threads = True

    class Handler(WSGIRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    with make_server(host, port, app, server_class=Server, handler_class=Handler) as httpd:
        print(f"ValuePilot running at http://{host}:{port}  (Ctrl+C to stop)", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nStopped.", flush=True)
