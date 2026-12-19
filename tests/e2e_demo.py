"""End-to-end browser tests for the ValuePilot demo UI.

Requires: playwright (Python) with a Chrome/Chromium browser available.

    python3 -m pip install playwright
    python3 -m playwright install chrome      # or: chromium

Usage (server must already be running):

    VALUEPILOT_ACCESS_TOKEN=secret python3 -m valuepilot serve --port 8000 &
    python3 tests/e2e_demo.py [--base-url http://127.0.0.1:8000] [--token secret]

Exit code 0 means every check passed.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

AXE_CDN = "https://cdnjs.cloudflare.com/ajax/libs/axe-core/4.10.2/axe.min.js"
PASS, FAIL, WARN = "PASS", "FAIL", "WARN"
results: list[tuple[str, str, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((PASS if ok else FAIL, name, detail))


def warn(name: str, detail: str) -> None:
    results.append((WARN, name, detail))


def run(base_url: str, token: str) -> int:
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page_errors: list[str] = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.on(
            "console",
            lambda msg: page_errors.append(msg.text)
            if msg.type == "error" and "401 (Unauthorized)" not in msg.text
            else None,
        )

        try:
            _run_checks(page, base_url, token, page_errors)
        finally:
            browser.close()

    failed = [r for r in results if r[0] == FAIL]
    for status, name, detail in results:
        line = f"[{status}] {name}"
        if detail:
            line += f" — {detail}"
        print(line)
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed"
          + (f", {len(failed)} failed" if failed else "") + ".")
    return 1 if failed else 0


def _run_checks(page, base_url: str, token: str, page_errors: list[str]) -> None:
    page.goto(base_url, wait_until="domcontentloaded")

    # --- Gallery removal -------------------------------------------------
    body_html = page.content()
    check("no gallery markup", "demo-gallery" not in body_html and "lightbox" not in body_html)
    check("no static JPEG references", ".jpg" not in body_html and ".jpeg" not in body_html)
    static_srcs = {
        src for src in (
            page.locator("img").evaluate_all("els => els.map(e => e.getAttribute('src'))") or []
        )
        if src and not src.startswith("data:")
    }
    check("only logo.png is served as static image", static_srcs <= {"/static/logo.png"}, str(sorted(static_srcs)))

    # --- Live stream ------------------------------------------------------
    expect(page.locator("#live-mode-label")).to_have_text("Live run complete", timeout=20000)
    event_items = page.locator("#demo-event-log .event-item").count()
    check("live stream completed with events", event_items >= 20, f"{event_items} events")
    stage_buttons = page.locator("#demo-stages .stage-btn").count()
    check("stage rail rendered", stage_buttons == 9, f"{stage_buttons} stages")
    expect(page.locator("#demo-decision .pill")).to_have_text("conditional_accept", timeout=5000)
    check("onboarding decision rendered", True)
    check("no page errors during demo", not page_errors, "; ".join(page_errors[:3]))

    # --- Replay / stepping ------------------------------------------------
    page.locator("#demo-play").click()
    time.sleep(0.4)
    check("replay starts", page.locator("#live-mode-label").inner_text() == "Replaying recorded events")
    check("replay button toggles to pause", page.locator("#demo-play").inner_text() == "Pause replay")
    page.locator("#demo-play").click()
    check("replay pauses", page.locator("#live-mode-label").inner_text() == "Replay paused")
    check("replay resume label", page.locator("#demo-play").inner_text() == "Resume replay")
    page.locator("#demo-reset").click()
    check("reset view", "View reset" in page.locator("#demo-status").inner_text())

    # --- Stage inspection -------------------------------------------------
    page.locator('.stage-btn[data-stage-index="4"]').click()
    check("stage detail opens on click", "Challenge" in page.locator("#demo-stage-detail").inner_text())

    # --- Vanity fixture ---------------------------------------------------
    page.locator('[data-demo-fixture="vanity"]').click()
    expect(page.locator("#live-mode-label")).to_have_text("Live run complete", timeout=20000)
    expect(page.locator("#demo-decision .pill")).to_have_text("reject", timeout=5000)
    check("vanity fixture streams to reject", True)

    # --- Scenario Lab -----------------------------------------------------
    page.locator('[data-demo-fixture="onboarding"]').click()
    expect(page.locator("#lab-result .pill")).to_be_visible(timeout=20000)
    check("lab initial result", page.locator("#lab-result .pill").inner_text().upper() == "CONDITIONAL_ACCEPT")

    page.locator("#lab-clean").click()
    expect(page.locator("#lab-result .pill")).to_have_text("accept", timeout=15000)
    check("clean-evidence preset reaches accept", True)

    page.locator("#lab-post-primary").fill("60")
    expect(page.locator("#lab-result .pill")).to_have_text("reject", timeout=15000)
    check("weak post value flips to reject", True)

    page.locator("#lab-reset").click()
    expect(page.locator("#lab-result .pill")).to_have_text("conditional_accept", timeout=15000)
    check("reset edits restores baseline", True)

    # --- Auth -------------------------------------------------------------
    auth_status = page.evaluate("async () => (await fetch('/api/auth/status')).json()")
    auth_btn = page.locator("#auth-btn")
    if not auth_status.get("required"):
        warn("auth flow", "server runs without VALUEPILOT_ACCESS_TOKEN; auth checks skipped")
    else:
        check("auth button visible when token configured", auth_btn.is_visible())
        auth_btn.click()
        check("auth dialog opens", page.locator("#auth-dialog").evaluate("d => d.open"))
        page.locator("#auth-token").fill("definitely-wrong")
        page.locator("#auth-submit").click()
        expect(page.locator("#auth-error")).not_to_have_text("", timeout=8000)
        check("wrong token rejected", "Invalid access token" in page.locator("#auth-error").inner_text())
    if token and auth_status.get("required"):
        page.locator("#auth-token").fill(token)
        page.locator("#auth-submit").click()
        expect(auth_btn).to_have_text("Sign out", timeout=8000)
        check("valid token signs in", True)
        page.locator("#tabbtn-portfolio").click()
        expect(page.locator("#tab-portfolio")).not_to_contain_text("Sign in to open", timeout=20000)
        check("portfolio opens after sign-in", True)
        auth_btn.click()
        expect(auth_btn).to_have_text("Sign in", timeout=8000)
        check("sign out works", True)
    else:
        warn("auth login flow", "no VALUEPILOT_ACCESS_TOKEN supplied; skipped login test")

    # --- Accessibility ----------------------------------------------------
    _axe_check(page, base_url)
    _manual_a11y_checks(page)


def _axe_check(page, base_url: str) -> None:
    try:
        # The page CSP allows only inline scripts, so fetch axe and inject its source.
        axe_source = page.request.get(AXE_CDN).text()
        page.add_script_tag(content=axe_source)
        axe_available = page.evaluate("typeof window.axe !== 'undefined'")
    except Exception as exc:  # offline runner, blocked CDN, etc.
        warn("axe-core", f"could not load axe from CDN: {exc}")
        return
    if not axe_available:
        warn("axe-core", "axe did not initialize")
        return
    report = page.evaluate(
        """async () => {
            const r = await window.axe.run(document, {
                runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'best-practice'] },
            });
            return {
                violations: r.violations.map(v => ({
                    id: v.id, impact: v.impact, nodes: v.nodes.length,
                    help: v.help, targets: v.nodes.slice(0, 3).map(n => n.target.join(' ')),
                })),
            };
        }"""
    )
    violations = report["violations"]
    blocking = [v for v in violations if v["impact"] in ("critical", "serious")]
    for v in violations:
        detail = f"{v['id']} ({v['impact']}, {v['nodes']} nodes) — {v['help']}; e.g. {v['targets'][:2]}"
        if v["impact"] in ("critical", "serious"):
            check(f"a11y: {v['id']}", False, detail)
        else:
            warn(f"a11y: {v['id']}", detail)
    if not violations:
        check("a11y: axe-core clean", True)
    elif not blocking:
        check("a11y: no critical/serious axe violations", True, f"{len(violations)} minor findings")


def _manual_a11y_checks(page) -> None:
    bad_images = page.locator("img:not([alt])").count()
    check("all images have alt text", bad_images == 0, f"{bad_images} missing")
    unlabeled_inputs = page.evaluate(
        """() => Array.from(document.querySelectorAll('input:not([type=hidden])')).filter(
            el => !el.labels?.length && !el.getAttribute('aria-label') && !el.getAttribute('aria-labelledby')
        ).map(el => el.id || el.name || el.type)"""
    )
    check("all inputs labeled", not unlabeled_inputs, str(unlabeled_inputs))
    tabs = page.locator('.tab[role="tab"]')
    tab_ok = page.evaluate(
        """() => Array.from(document.querySelectorAll('.tab[role="tab"]')).every(
            t => t.getAttribute('aria-selected') !== null && document.getElementById(t.getAttribute('aria-controls'))
        )"""
    )
    check("tabs expose aria-selected + aria-controls", tab_ok and tabs.count() == 4)
    lang = page.evaluate("document.documentElement.lang")
    check("html lang attribute set", bool(lang), lang or "missing")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=os.getenv("VP_BASE_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--token", default=os.getenv("VALUEPILOT_ACCESS_TOKEN", ""))
    args = parser.parse_args()
    return run(args.base_url, args.token)


if __name__ == "__main__":
    sys.exit(main())