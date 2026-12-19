"""WSGI app for ValuePilot (used by Vercel and the local `serve` command).

Stdlib only: serves the UI, the streaming/live demo, the Scenario Lab, the
assess/portfolio API with cookie auth, rate limiting, and structured logs.
Run locally with:  python3 -m valuepilot serve
"""

from __future__ import annotations

import json
import os
import queue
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
STATIC_TYPES = {
    "logo.png": "image/png",
}
MAX_BODY_BYTES = 1_000_000
RATE_LIMITS = {
    "demo": (60, 60),
    "assess": (20, 60),
    "login": (10, 300),
}
SECURITY_HEADERS = [
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("Permissions-Policy", "camera=(), microphone=(), geolocation=()"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
    (
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data:; style-src 'unsafe-inline'; "
        "script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; "
        "base-uri 'self'; form-action 'self'",
    ),
]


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
    """Run the assessment pipeline on a worker thread and yield each audit event as SSE."""
    events: queue.Queue[tuple[str, dict[str, Any]] | None] = queue.Queue()

    def work() -> None:
        try:
            # Validate payload before starting
            if "fixture" in payload:
                name = payload["fixture"]
                raw = _raw_fixture(name) if isinstance(name, str) and name else None
                if raw is None:
                    events.put(("error", {"error": f"unknown fixture '{name}'", "request_id": request_id}))
                    events.put(None)
                    return
                scenario = scenario_io.fixture(name)
            elif "scenario" in payload:
                raw = payload["scenario"]
                scenario = scenario_io.from_dict(raw)
            else:
                events.put(("error", {"error": "provide either 'fixture' or 'scenario'", "request_id": request_id}))
                events.put(None)
                return

            assessment = Orchestrator(on_event=lambda entry: events.put(("audit", entry))).run(scenario)
            events.put(
                (
                    "result",
                    {
                        "assessment": to_dict(assessment, scenario),
                        "markdown": to_markdown(assessment),
                        "fixture": raw,
                        "persisted": False,
                    },
                )
            )
        except (ValueError, FileNotFoundError) as exc:
            _log("warning", "assess_stream_validation_failed", request_id=request_id, error=str(exc))
            events.put(("error", {"error": str(exc), "request_id": request_id}))
        except Exception:
            _log("error", "assess_stream_failed", request_id=request_id, traceback=traceback.format_exc()[-2000:])
            events.put(("error", {"error": "pipeline failed", "request_id": request_id}))
        finally:
            events.put(None)

    threading.Thread(target=work, daemon=True, name=f"vp-assess-stream-{request_id}").start()
    yield b": stream-open\n\n"
    while True:
        item = events.get()
        if item is None:
            break
        kind, data = item
        yield _sse(kind, data)
    yield _sse("done", {})


def _route(environ: dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
    method = environ.get("REQUEST_METHOD", "GET").upper()
    raw_path = environ.get("PATH_INFO") or "/"
    path = raw_path.rstrip("/") or "/"
    segments = [parse.unquote(s) for s in path.split("/") if s]
    request_id = environ.get("valuepilot.request_id", "")

    if path == "/healthz":
        return _json_response(start_response, "200 OK", {"status": "ok"})

    if method in ("GET", "HEAD") and path in ("/", "/index.html"):
        body = UI_HTML.encode("utf-8")
        headers = [
            ("Content-Type", "text/html; charset=utf-8"),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"),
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
