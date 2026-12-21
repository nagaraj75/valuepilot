"""Web/API, streaming, auth, persistence, and extension-point tests."""

from __future__ import annotations

import copy
import importlib.util
import io
import json
import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib import error
from wsgiref.util import setup_testing_defaults

from valuepilot import auth
from valuepilot.extensions import CONNECTORS, capabilities
from valuepilot.store import FileStore, NullStore, StoreError, SupabaseStore, get_store
from valuepilot.web import MAX_BODY_BYTES, app, rate_limiter

_MISSING = object()
ROOT = Path(__file__).resolve().parent.parent


def parse_sse(raw: bytes) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in raw.decode("utf-8").split("\n\n"):
        if not block.strip() or block.startswith(":"):
            continue
        name = None
        data: list[str] = []
        for line in block.splitlines():
            if line.startswith("event: "):
                name = line[len("event: "):]
            elif line.startswith("data: "):
                data.append(line[len("data: "):])
        if name:
            events.append((name, json.loads("\n".join(data)) if data else {}))
    return events


class WebAppTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        rate_limiter.reset()
        self.addCleanup(rate_limiter.reset)
        self.patch = mock.patch.dict(
            os.environ,
            {
                "VALUEPILOT_STORE": "file",
                "VALUEPILOT_DATA_DIR": self.tmp.name,
                "VERCEL": "",
                "VALUEPILOT_ACCESS_TOKEN": "",
                "VALUEPILOT_SESSION_SECRET": "",
                "SUPABASE_SERVICE_ROLE_KEY": "",
                "SUPABASE_ANON_KEY": "",
                "SUPABASE_PUBLISHABLE_KEY": "",
                "SUPABASE_URL": "https://example.supabase.co",
                "SUPABASE_TABLE": "valuepilot_assessments",
                "VALUE_PILOT_LLM": "none",
            },
        )
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.log_patch = mock.patch("valuepilot.web._log")
        self.log = self.log_patch.start()
        self.addCleanup(self.log_patch.stop)

    def request(
        self,
        method: str,
        path: str,
        payload=_MISSING,
        raw: bytes | None = None,
        content_length: str | None = None,
        query: str = "",
        headers: dict[str, str] | None = None,
        content_type=_MISSING,
    ):
        if raw is not None:
            body = raw
        elif payload is not _MISSING:
            body = json.dumps(payload).encode("utf-8")
        else:
            body = b""
        environ: dict = {}
        setup_testing_defaults(environ)
        environ.update(
            {
                "REQUEST_METHOD": method,
                "PATH_INFO": path,
                "QUERY_STRING": query,
                "CONTENT_LENGTH": content_length if content_length is not None else str(len(body)),
                "REMOTE_ADDR": "127.0.0.1",
                "wsgi.input": io.BytesIO(body),
            }
        )
        if content_type is _MISSING:
            if raw is not None or payload is not _MISSING:
                environ["CONTENT_TYPE"] = "application/json"
        elif content_type:
            environ["CONTENT_TYPE"] = content_type
        for key, value in (headers or {}).items():
            environ["HTTP_" + key.upper().replace("-", "_")] = value
        captured: dict = {}

        def start_response(status, response_headers, exc_info=None):
            captured["status"] = status
            captured["headers"] = dict(response_headers)

        data = b"".join(app(environ, start_response))
        parsed = None
        if "application/json" in captured["headers"].get("Content-Type", ""):
            parsed = json.loads(data)
        return captured["status"], captured["headers"], data, parsed

    def login(self, token: str, headers: dict[str, str] | None = None):
        status, response_headers, _, data = self.request("POST", "/api/auth/login", {"token": token}, headers=headers)
        cookie = response_headers.get("Set-Cookie", "").split(";", 1)[0]
        return status, response_headers, data, cookie

    def test_index_serves_html_and_head(self) -> None:
        status, headers, body, _ = self.request("GET", "/")
        self.assertEqual(status, "200 OK")
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn(b"ValuePilot", body)
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertTrue(headers["X-Request-Id"])
        status, headers, body, _ = self.request("HEAD", "/")
        self.assertEqual(status, "200 OK")
        self.assertEqual(body, b"")
        self.assertTrue(headers["X-Request-Id"])

    def test_assess_persists_and_portfolio_lists(self) -> None:
        status, _, _, data = self.request("POST", "/api/assess", {"fixture": "onboarding"})
        self.assertEqual(status, "200 OK")
        self.assertTrue(data["persisted"])
        self.assertEqual(data["store"]["backend"], "file")
        record_id = data["record_id"]
        self.assertEqual(data["assessment"]["decision"]["disposition"], "conditional_accept")

        status, _, _, data2 = self.request("POST", "/api/assess", {"fixture": "vanity"})
        self.assertEqual(status, "200 OK")
        self.assertEqual(data2["assessment"]["decision"]["disposition"], "reject")

        status, _, _, listing = self.request("GET", "/api/assessments")
        self.assertEqual(status, "200 OK")
        self.assertEqual(listing["store"]["backend"], "file")
        self.assertEqual(len(listing["records"]), 2)
        self.assertTrue(all("assessment" not in r for r in listing["records"]))

        status, _, _, detail = self.request("GET", f"/api/assessments/{record_id}")
        self.assertEqual(status, "200 OK")
        self.assertEqual(detail["record"]["id"], record_id)
        self.assertIn("markdown", detail["record"])
        self.assertEqual(detail["record"]["assessment"]["decision"]["disposition"], "conditional_accept")

        status, _, _, missing = self.request("GET", "/api/assessments/does-not-exist")
        self.assertEqual(status, "404 Not Found")
        self.assertIn("error", missing)

    def test_bad_requests_are_rejected(self) -> None:
        status, _, _, data = self.request("POST", "/api/assess", raw=b"{not json")
        self.assertEqual(status, "400 Bad Request")
        status, _, _, data = self.request("POST", "/api/assess", {})
        self.assertEqual(status, "400 Bad Request")
        status, _, _, data = self.request("POST", "/api/assess", {"fixture": "ghost"})
        self.assertEqual(status, "400 Bad Request")
        status, _, _, data = self.request(
            "POST", "/api/assess", content_length=str(MAX_BODY_BYTES + 1), content_type="application/json"
        )
        self.assertEqual(status, "413 Payload Too Large")
        status, headers, _, data = self.request("GET", "/api/nope")
        self.assertEqual(status, "404 Not Found")
        self.assertEqual(data["request_id"], headers["X-Request-Id"])

    def test_post_endpoints_require_json_content_type(self) -> None:
        status, _, _, _ = self.request("POST", "/api/assess", raw=b'{"fixture":"onboarding"}', content_type=None)
        self.assertEqual(status, "415 Unsupported Media Type")
        status, _, _, _ = self.request("POST", "/api/demo", raw=b'{"fixture":"onboarding"}', content_type="text/plain")
        self.assertEqual(status, "415 Unsupported Media Type")
        status, _, _, _ = self.request("POST", "/api/auth/login", raw=b'{"token":"x"}', content_type=None)
        self.assertEqual(status, "415 Unsupported Media Type")
        status, _, _, _ = self.request("POST", "/api/auth/logout", content_type=None)
        self.assertEqual(status, "415 Unsupported Media Type")
        status, _, _, _ = self.request("POST", "/api/assess", {"fixture": "onboarding"}, content_type="application/json; charset=utf-8")
        self.assertEqual(status, "200 OK")

    def test_fixture_endpoint_and_capabilities(self) -> None:
        status, _, _, raw = self.request("GET", "/api/fixtures/vanity")
        self.assertEqual(status, "200 OK")
        self.assertEqual(raw["id"], "checkout-vanity-2026")
        status, _, _, _ = self.request("GET", "/api/fixtures/ghost")
        self.assertEqual(status, "404 Not Found")

        status, _, _, caps = self.request("GET", "/api/capabilities")
        self.assertEqual(status, "200 OK")
        names = {c["name"] for c in caps["connectors"]}
        self.assertEqual(names, {"github", "jira", "analytics", "warehouse"})
        planned = {p["id"] for p in caps["planned"]}
        self.assertTrue({"connectors", "auto_reexecution", "agent_rollout",
                         "live_llm_narration", "experiment_execution"} <= planned)
        self.assertEqual(caps["store"]["backend"], "file")
        self.assertIn("auth", caps)

    def test_healthz(self) -> None:
        status, headers, _, data = self.request("GET", "/healthz")
        self.assertEqual(status, "200 OK")
        self.assertEqual(data, {"status": "ok"})
        request_id = headers["X-Request-Id"]
        self.assertTrue(request_id)
        self.log.assert_any_call(
            "info", "request", request_id=request_id, method="GET", path="/healthz",
            status="200", duration_ms=mock.ANY, client="127.0.0.1",
        )

    def test_logo_served_and_only_logo_is_static(self) -> None:
        status, _, html, _ = self.request("GET", "/")
        self.assertEqual(status, "200 OK")
        self.assertIn(b"/static/logo.png", html)
        status, headers, body, _ = self.request("GET", "/static/logo.png")
        self.assertEqual(status, "200 OK")
        self.assertEqual(headers["Content-Type"], "image/png")
        self.assertTrue(body.startswith(b"\x89PNG\r\n\x1a\n"))
        status, _, head_body, _ = self.request("HEAD", "/static/logo.png")
        self.assertEqual(status, "200 OK")
        self.assertEqual(head_body, b"")
        for name in ("execution-architecture.jpg", "learning-loop.jpg", "ui.html", "app.py"):
            status, _, _, _ = self.request("GET", f"/static/{name}")
            self.assertEqual(status, "404 Not Found", name)
        status, _, _, _ = self.request("GET", "/static/../ui.html")
        self.assertEqual(status, "404 Not Found")
        left = sorted(p.name for p in (ROOT / "valuepilot" / "static").iterdir() if p.is_file())
        self.assertEqual(left, ["factory-engine.jpg", "logo.png"])

    def test_index_has_live_demo_lab_and_auth_no_gallery(self) -> None:
        status, _, body, _ = self.request("GET", "/")
        self.assertEqual(status, "200 OK")
        html = body.decode("utf-8")
        self.assertIn('id="tab-demo"', html)
        self.assertIn("/api/demo/stream?fixture=", html)
        self.assertIn('id="lab"', html)
        self.assertIn("Scenario Lab", html)
        self.assertIn('id="auth-dialog"', html)
        self.assertIn("/api/auth/status", html)
        self.assertIn('id="demo-event-log"', html)
        self.assertIn("Replay recorded events", html)
        self.assertNotIn("lightbox", html)
        self.assertNotIn("demo-gallery", html)
        self.assertNotIn("data-shot", html)
        images = sorted(set(re.findall(r"/static/([A-Za-z0-9_.-]+)", html)))
        self.assertEqual(images, ["logo.png"])
        self.assertIn('id="intro-ops-svg"', html)

    def test_assess_auth_gate_state_f01(self) -> None:
        status, _, body, _ = self.request("GET", "/")
        self.assertEqual(status, "200 OK")
        html = body.decode("utf-8")
        self.assertIn('phase: "idle", // idle | auth_required |', html)
        self.assertIn("function resetAssessToAuthRequired()", html)
        self.assertIn("Sign in to start an assessment.", html)
        self.assertIn("Sign in required to run and save assessments.", html)
        self.assertIn('if (assess.phase === "auth_required")', html)

    def test_logo_accessibility_and_seo_meta_f02_f03(self) -> None:
        status, _, body, _ = self.request("GET", "/")
        self.assertEqual(status, "200 OK")
        html = body.decode("utf-8")
        self.assertIn('class="logo" src="/static/logo.png" width="42" height="42" alt="" role="presentation" aria-hidden="true"', html)
        self.assertIn('<meta name="description"', html)
        self.assertIn('<link rel="canonical" href="/">', html)

    def test_robots_and_sitemap_f03(self) -> None:
        status, headers, body, _ = self.request("GET", "/robots.txt")
        self.assertEqual(status, "200 OK")
        self.assertIn("text/plain", headers["Content-Type"])
        robots = body.decode("utf-8")
        self.assertIn("Disallow: /api/", robots)
        self.assertIn("Sitemap:", robots)

        status, headers, body, _ = self.request("GET", "/sitemap.xml")
        self.assertEqual(status, "200 OK")
        self.assertIn("application/xml", headers["Content-Type"])
        sitemap = body.decode("utf-8")
        self.assertIn("<urlset", sitemap)
        self.assertIn("<loc>", sitemap)
        self.assertNotIn("/api/", sitemap)
        self.assertNotIn("/portfolio", sitemap)

    def test_csp_nonce_hardening_f04(self) -> None:
        status1, headers1, body1, _ = self.request("GET", "/")
        status2, headers2, _, _ = self.request("GET", "/")
        self.assertEqual(status1, "200 OK")
        self.assertEqual(status2, "200 OK")
        csp1 = headers1["Content-Security-Policy"]
        csp2 = headers2["Content-Security-Policy"]
        m1 = re.search(r"script-src 'self' 'nonce-([^']+)'", csp1)
        m2 = re.search(r"script-src 'self' 'nonce-([^']+)'", csp2)
        self.assertIsNotNone(m1)
        self.assertIsNotNone(m2)
        self.assertNotEqual(m1.group(1), m2.group(1))
        self.assertNotIn("script-src 'unsafe-inline'", csp1)
        self.assertIn(f"style-src-elem 'self' 'nonce-{m1.group(1)}'", csp1)
        html = body1.decode("utf-8")
        self.assertIn(f'<style nonce="{m1.group(1)}">', html)
        self.assertIn(f'<script nonce="{m1.group(1)}">', html)
        self.assertIsNone(re.search(r"\bon(click|change|input|submit|load|error|keydown|keyup)=", html, re.I))

    def test_factory_model_and_agent_grades_ui(self) -> None:
        status, _, body, _ = self.request("GET", "/")
        self.assertEqual(status, "200 OK")
        html = body.decode("utf-8")
        self.assertIn('id="factory-floor"', html)
        self.assertIn('id="factory-lane-1"', html)
        self.assertIn('id="factory-lane-2"', html)
        self.assertIn('id="factory-loop-btn"', html)
        self.assertIn('id="tabbtn-grades"', html)
        self.assertIn('id="tab-grades"', html)
        self.assertIn("function gradeAgentEntry(", html)
        self.assertIn("function computeRunGrades(", html)
        self.assertIn("function renderFactoryFloor(", html)
        self.assertIn("function renderGradesScreen(", html)
        self.assertIn("AGENT_POPUP_TTL_MS = 3500", html)

    def test_demo_returns_assessment_without_persisting(self) -> None:
        status, _, _, data = self.request("GET", "/api/demo", query="fixture=onboarding")
        self.assertEqual(status, "200 OK")
        self.assertEqual(data["assessment"]["decision"]["disposition"], "conditional_accept")
        self.assertEqual(data["fixture"]["id"], "onboarding-2026")
        self.assertIn("evidence", data["fixture"])
        status, _, _, listing = self.request("GET", "/api/assessments")
        self.assertEqual(status, "200 OK")
        self.assertEqual(listing["records"], [])
        status, _, _, _ = self.request("GET", "/api/demo")
        self.assertEqual(status, "200 OK")
        status, _, _, _ = self.request("GET", "/api/demo", query="fixture=ghost")
        self.assertEqual(status, "404 Not Found")
        status, _, _, _ = self.request("GET", "/api/demo", query="fixture=../scenarios/onboarding")
        self.assertEqual(status, "404 Not Found")

    def test_demo_stream_emits_audit_events_then_result_and_done(self) -> None:
        status, headers, raw, _ = self.request("GET", "/api/demo/stream", query="fixture=onboarding")
        self.assertEqual(status, "200 OK")
        self.assertTrue(headers["Content-Type"].startswith("text/event-stream"))
        self.assertEqual(headers["Cache-Control"], "no-cache, no-transform")
        self.assertTrue(raw.startswith(b": stream-open"))
        events = parse_sse(raw)
        names = [name for name, _ in events]
        self.assertEqual(names[-2:], ["result", "done"])
        audit = [data for name, data in events if name == "audit"]
        self.assertGreaterEqual(len(audit), 20)
        self.assertTrue(all({"at", "elapsed_ms", "stage", "event", "detail"} <= set(e) for e in audit))
        self.assertEqual(audit[0]["stage"], "workflow")
        result = events[-2][1]
        self.assertEqual(result["assessment"]["decision"]["disposition"], "conditional_accept")
        self.assertEqual(result["fixture"]["id"], "onboarding-2026")
        self.assertEqual(len(audit), len(result["assessment"]["audit"]))
        self.assertEqual(events[-1], ("done", {}))
        status, _, _, listing = self.request("GET", "/api/assessments")
        self.assertEqual(listing["records"], [])

        status, _, raw, _ = self.request("GET", "/api/demo/stream", query="fixture=vanity")
        self.assertEqual(status, "200 OK")
        events = parse_sse(raw)
        self.assertEqual(events[-2][0], "result")
        self.assertEqual(events[-2][1]["assessment"]["decision"]["disposition"], "reject")
        self.assertTrue(events[-2][1]["assessment"]["hard_gate_failed"])
        self.assertEqual(events[-1][0], "done")

        status, _, _, _ = self.request("GET", "/api/demo/stream", query="fixture=ghost")
        self.assertEqual(status, "404 Not Found")

    def test_post_demo_scenario_runs_engine_without_persisting(self) -> None:
        base = json.loads((ROOT / "scenarios" / "onboarding.json").read_text(encoding="utf-8"))
        weak = copy.deepcopy(base)
        for obs in weak["observations"]:
            if obs["metric"] == "onboarding_completion_pct" and obs["period"] == "post":
                obs["value"] = 60.0
        status, _, _, data = self.request("POST", "/api/demo", {"scenario": weak})
        self.assertEqual(status, "200 OK")
        self.assertFalse(data["persisted"])
        self.assertEqual(data["assessment"]["decision"]["disposition"], "reject")
        self.assertEqual(data["fixture"]["observations"][1]["value"], 60.0)

        clean = copy.deepcopy(base)
        clean["contract"]["approved"] = True
        clean["contract"]["attribution_method"] = "difference_in_differences"
        for obs in clean["observations"]:
            if obs["metric"] == "onboarding_completion_pct" and obs["period"] == "post":
                obs["value"] = 72.0
            obs["segment"] = "all"
        clean["problem"]["segment"] = "all"
        clean["context"]["confounders"] = []
        clean["context"]["experiments"] = [
            {"metric": "onboarding_completion_pct", "valid": True, "evidence_id": "EV-EXP"}
        ]
        clean["evidence"].append(
            {
                "id": "EV-EXP", "kind": "experiment", "source": "randomized holdout test",
                "captured_at": "2026-04-20", "quality": "high", "detail": "randomized holdout",
            }
        )
        clean["initiative"]["scope_added"] = []
        status, _, _, data = self.request("POST", "/api/demo", {"scenario": clean})
        self.assertEqual(status, "200 OK")
        self.assertEqual(data["assessment"]["decision"]["disposition"], "accept")
        self.assertEqual(data["assessment"]["outcome_state"], "realized")
        self.assertEqual(data["assessment"]["findings"], [])

        status, _, _, _ = self.request("POST", "/api/demo", {"scenario": {"id": "broken"}})
        self.assertEqual(status, "400 Bad Request")
        status, _, _, listing = self.request("GET", "/api/assessments")
        self.assertEqual(listing["records"], [])

    def test_fixture_name_cannot_escape_bundled_dir(self) -> None:
        for bad in ("../scenarios/onboarding", "../reports/assessment-init-101", "..", ""):
            status, _, _, data = self.request("POST", "/api/assess", {"fixture": bad})
            self.assertEqual(status, "400 Bad Request")
            self.assertIn("error", data)
            status, _, _, _ = self.request("GET", f"/api/fixtures/{bad}")
            self.assertIn(status, ("400 Bad Request", "404 Not Found"))

    def test_rate_limit_returns_429_with_retry_after(self) -> None:
        for i in range(60):
            status, _, _, _ = self.request("GET", "/api/demo", query="fixture=onboarding")
            self.assertEqual(status, "200 OK", f"request {i}")
        status, headers, _, data = self.request("GET", "/api/demo", query="fixture=onboarding")
        self.assertEqual(status, "429 Too Many Requests")
        self.assertIsInstance(int(headers["Retry-After"]), int)
        self.assertGreaterEqual(int(headers["Retry-After"]), 1)
        self.assertGreater(data["retry_after_seconds"], 0)
        self.assertIn("request_id", data)
        rate_limiter.reset()
        status, _, _, _ = self.request("GET", "/api/demo", query="fixture=onboarding")
        self.assertEqual(status, "200 OK")

    def test_auth_login_cookie_protects_assess_routes(self) -> None:
        with mock.patch.dict(os.environ, {"VALUEPILOT_ACCESS_TOKEN": "secret-token"}):
            status, _, _, info = self.request("GET", "/api/auth/status")
            self.assertEqual(status, "200 OK")
            self.assertEqual(info["required"], True)
            self.assertEqual(info["configured"], True)
            self.assertEqual(info["authenticated"], False)

            status, _, _, data = self.request("GET", "/api/assessments")
            self.assertEqual(status, "401 Unauthorized")
            self.assertTrue(data["auth_required"])
            status, _, _, _ = self.request("POST", "/api/assess", {"fixture": "onboarding"})
            self.assertEqual(status, "401 Unauthorized")
            status, _, _, _ = self.request("GET", "/api/assessments/abc")
            self.assertEqual(status, "401 Unauthorized")

            status, _, _, _ = self.login("wrong")
            self.assertEqual(status, "401 Unauthorized")
            self.log.assert_any_call("warning", "auth_failed", request_id=mock.ANY, client="127.0.0.1")

            status, headers, data, cookie = self.login("secret-token")
            self.assertEqual(status, "200 OK")
            self.assertTrue(cookie.startswith("vp_session="))
            set_cookie = headers["Set-Cookie"]
            self.assertIn("HttpOnly", set_cookie)
            self.assertIn("SameSite=Strict", set_cookie)
            self.assertIn("Path=/", set_cookie)
            self.assertNotIn("Secure", set_cookie)
            self.log.assert_any_call("info", "auth_login", request_id=mock.ANY, client="127.0.0.1")
            for call in self.log.call_args_list:
                self.assertNotIn("secret-token", repr(call))

            auth_headers = {"Cookie": cookie}
            status, _, _, info = self.request("GET", "/api/auth/status", headers=auth_headers)
            self.assertEqual(info["authenticated"], True)
            status, _, _, listing = self.request("GET", "/api/assessments", headers=auth_headers)
            self.assertEqual(status, "200 OK")
            self.assertEqual(listing["records"], [])
            status, _, _, data = self.request("POST", "/api/assess", {"fixture": "onboarding"}, headers=auth_headers)
            self.assertEqual(status, "200 OK")
            self.assertTrue(data["persisted"])

            status, _, _, _ = self.request("GET", "/api/assessments", headers={"Cookie": cookie + "tampered"})
            self.assertEqual(status, "401 Unauthorized")

            status, headers, _, data = self.request(
                "POST", "/api/auth/logout", {}, headers=auth_headers
            )
            self.assertEqual(status, "200 OK")
            self.assertIn("Max-Age=0", headers["Set-Cookie"])
            self.assertEqual(data["authenticated"], False)

    def test_vercel_fails_closed_without_access_token(self) -> None:
        with mock.patch.dict(os.environ, {"VERCEL": "1", "VALUEPILOT_ACCESS_TOKEN": ""}):
            status, _, _, info = self.request("GET", "/api/auth/status")
            self.assertEqual(status, "200 OK")
            self.assertTrue(info["required"])
            self.assertFalse(info["configured"])
            self.assertFalse(info["authenticated"])
            for method, path, payload in (
                ("GET", "/api/assessments", _MISSING),
                ("POST", "/api/assess", {"fixture": "onboarding"}),
                ("POST", "/api/auth/login", {"token": "anything"}),
            ):
                status, _, _, data = self.request(method, path, payload)
                self.assertEqual(status, "503 Service Unavailable", path)
                self.assertTrue(data["auth_required"])
                self.assertFalse(data["configured"])

    def test_secure_cookie_on_vercel_or_https_proxy(self) -> None:
        with mock.patch.dict(os.environ, {"VALUEPILOT_ACCESS_TOKEN": "t"}):
            status, headers, _, _ = self.login("t", headers={"X-Forwarded-Proto": "https"})
            self.assertEqual(status, "200 OK")
            self.assertIn("Secure", headers["Set-Cookie"])
        with mock.patch.dict(os.environ, {"VALUEPILOT_ACCESS_TOKEN": "t", "VERCEL": "1"}):
            status, headers, _, _ = self.login("t")
            self.assertEqual(status, "200 OK")
            self.assertIn("Secure", headers["Set-Cookie"])

    def test_unhandled_error_returns_json_with_request_id(self) -> None:
        with mock.patch("valuepilot.web._route", side_effect=RuntimeError("boom")):
            status, headers, _, data = self.request("GET", "/boom")
        self.assertEqual(status, "500 Internal Server Error")
        self.assertEqual(data["error"], "internal error")
        self.assertEqual(data["request_id"], headers["X-Request-Id"])
        error_calls = [c for c in self.log.call_args_list if c.args and c.args[1] == "unhandled_exception"]
        self.assertTrue(error_calls)


class AuthUnitTest(unittest.TestCase):
    def test_session_tamper_and_expiry(self) -> None:
        with mock.patch.dict(os.environ, {"VALUEPILOT_ACCESS_TOKEN": "unit-token", "VALUEPILOT_SESSION_SECRET": ""}):
            token = auth.make_session(ttl=60)
            self.assertIsNotNone(auth.verify_session(token))
            self.assertIsNone(auth.verify_session(token + "x"))
            self.assertIsNone(auth.verify_session(auth.make_session(ttl=-1)))
            self.assertTrue(auth.check_token("unit-token"))
            self.assertFalse(auth.check_token("nope"))
            self.assertFalse(auth.check_token(None))
            self.assertEqual(auth.parse_cookies("a=1; vp_session=abc")["vp_session"], "abc")


class StoreTest(unittest.TestCase):
    def test_store_selection(self) -> None:
        base = {
            "VALUEPILOT_STORE": "", "VALUEPILOT_DATA_DIR": "", "VERCEL": "",
            "SUPABASE_URL": "https://example.supabase.co", "SUPABASE_SERVICE_ROLE_KEY": "",
            "SUPABASE_ANON_KEY": "", "SUPABASE_PUBLISHABLE_KEY": "", "SUPABASE_TABLE": "",
        }
        with mock.patch.dict(os.environ, {**base, "SUPABASE_SERVICE_ROLE_KEY": "svc-test"}):
            store = get_store()
            self.assertIsInstance(store, SupabaseStore)
            self.assertEqual(store.backend, "supabase")
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {**base, "VALUEPILOT_DATA_DIR": tmp}):
                store = get_store()
                self.assertIsInstance(store, FileStore)
                self.assertTrue(store.enabled)
        with mock.patch.dict(os.environ, {**base, "VALUEPILOT_STORE": "none"}):
            self.assertIsInstance(get_store(), NullStore)
        with mock.patch.dict(os.environ, {**base, "SUPABASE_ANON_KEY": "sb_secret_legacy"}):
            store = get_store()
            self.assertIsInstance(store, NullStore)
            self.assertIn("not accepted", store.reason)
            self.assertIn("SUPABASE_SERVICE_ROLE_KEY", store.reason)
        with mock.patch.dict(os.environ, {**base, "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test"}):
            store = get_store()
            self.assertIsInstance(store, NullStore)
            self.assertIn("not accepted", store.reason)
        with mock.patch.dict(os.environ, {**base, "VERCEL": "1"}):
            store = get_store()
            self.assertIsInstance(store, NullStore)
            self.assertIn("SUPABASE_SERVICE_ROLE_KEY", store.reason)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {**base, "VALUEPILOT_DATA_DIR": tmp}
        ):
            store = get_store()
            self.assertIsInstance(store, FileStore)
            self.assertEqual(store.backend, "file")

    def test_file_store_rejects_path_traversal_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = FileStore(Path(tmp))
            self.assertIsNone(store.get("../escape"))
            self.assertIsNone(store.get("not-a-uuid-char$"))

    def test_supabase_store_request_shape(self) -> None:
        class FakeResponse:
            def __init__(self, payload):
                self.payload = payload

            def read(self):
                return json.dumps(self.payload).encode()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with mock.patch("valuepilot.store.request.urlopen", return_value=FakeResponse([])) as urlopen:
            store = SupabaseStore("https://example.supabase.co", "svc-key")
            store.save({"id": "rec-1", "initiative_id": "INIT-1"})
            req = urlopen.call_args[0][0]
            self.assertTrue(req.full_url.endswith("/rest/v1/valuepilot_assessments"))
            self.assertEqual(req.get_method(), "POST")
            self.assertEqual(req.get_header("Apikey"), "svc-key")
            self.assertEqual(req.get_header("Authorization"), "Bearer svc-key")
            self.assertIn('"initiative_id": "INIT-1"', req.data.decode())

            store.list()
            req = urlopen.call_args[0][0]
            self.assertIn("/rest/v1/valuepilot_assessments?select=", req.full_url)
            self.assertIn("order=created_at.desc", req.full_url)

    def test_supabase_store_raises_clean_error(self) -> None:
        http_error = error.HTTPError(
            "https://example.supabase.co/rest/v1/valuepilot_assessments",
            404, "Not Found", hdrs=None, fp=io.BytesIO(b'{"message":"relation does not exist"}'),
        )
        store = SupabaseStore("https://example.supabase.co", "svc-key")
        with mock.patch("valuepilot.store.request.urlopen", side_effect=http_error):
            with self.assertRaises(StoreError) as ctx:
                store.list()
        self.assertIn("404", str(ctx.exception))


class ExtensionsTest(unittest.TestCase):
    def test_connectors_are_reserved_and_report_status(self) -> None:
        caps = capabilities()
        for connector in CONNECTORS.values():
            with self.assertRaises(NotImplementedError):
                connector.fetch_observations({})
            self.assertEqual(connector.status()["status"], "planned")
        self.assertEqual(len(caps["planned"]), 5)
        self.assertIn("llm", caps)

    def test_vercel_entrypoint_exposes_wsgi_app(self) -> None:
        path = ROOT / "app.py"
        spec = importlib.util.spec_from_file_location("valuepilot_vercel_entry", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertTrue(callable(module.app))


if __name__ == "__main__":
    unittest.main()
