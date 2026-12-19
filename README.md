# ValuePilot

An 8-stage, 10-agent value-intelligence pipeline that helps enterprises measure the
real business value of shipped work and tune delivery agents toward verified
customer and business outcomes.

It implements the mandatory operating model from the PRD:

```
Understand → Decompose → Plan → [contract approved?] → Execute → Challenge
→ [material issues?] → Refine → Verify → [verification passed?] → Final Gate
→ Agent learning feedback
```

No agent, and no initiative, is treated as successful because work was shipped.
Success requires measurable, independently verified outcomes.

## Quickstart

Requires Python 3.10+ and no third-party packages.

```bash
python3 -m valuepilot list                     # bundled scenarios
python3 -m valuepilot demo onboarding          # conditional_accept path
python3 -m valuepilot demo vanity              # reject path (vanity metric)
python3 -m valuepilot assess my-scenario.json  # your own initiative
python3 -m valuepilot demo onboarding --json --out ./reports
python3 -m unittest discover -s tests -v       # 60 unit tests
python3 -m valuepilot serve                    # local web UI + API on :8000
python3 -m valuepilot capabilities             # configured backends & roadmap options
```

Exit code is `0` for `accept` / `conditional_accept`, `1` for `defer` / `reject`,
`2` for invalid input.

## Web UI & API

`python3 -m valuepilot serve [--host 127.0.0.1] [--port 8000]` starts a stdlib
threaded WSGI server at `http://127.0.0.1:8000` with four tabs:

- **Demo** — the live pipeline tour: pick the onboarding or vanity scenario and the
  real engine streams its audit trail over SSE while the stage rail lights up. After
  the run, step through recorded events with Prev/Next or Replay (explicitly recorded,
  never faked as live), inspect per-stage agent outputs, and read the decision,
  metric bars, findings, verification checks, contract, and raw observations. The
  **Scenario Lab** re-runs the deterministic engine live through `POST /api/demo` for
  any edit you make to the contract, post-release observations, and evidence context
  (clean-evidence preset included). Nothing in the demo ever writes to the portfolio.
- **Assess** — run a bundled fixture or paste a custom scenario JSON; shows the
  decision, value/ROI, verification checks, metrics, findings, refinements, agent
  feedback, audit trail, and Markdown/JSON reports.
- **Portfolio** — stored assessment summaries, aggregate stats, and saved report view.
- **Extensions** — persistence/LLM status, reserved connector contracts, and roadmap options.

| Route | Method | Purpose |
|---|---|---|
| `/` | GET | Single-page UI (`valuepilot/ui.html`) |
| `/healthz` | GET | Health check |
| `/static/logo.png` | GET | The only static asset served (logo + favicon) |
| `/api/demo?fixture=<name>` | GET | Run a bundled fixture for the demo (assessment + raw fixture), without persisting |
| `/api/demo/stream?fixture=<name>` | GET | SSE stream: one `audit` event per orchestrator event, then `result`, then `done` |
| `/api/demo` | POST | `{"scenario": {...}}` — Scenario Lab live re-run; never persists |
| `/api/assess` | POST | `{"fixture": "onboarding"}` or `{"scenario": {...}}`; runs the pipeline and persists (**protected**) |
| `/api/assessments` | GET | Last 100 stored assessment summaries + store status (**protected**) |
| `/api/assessments/<id>` | GET | One stored record (full assessment + Markdown) (**protected**) |
| `/api/fixtures/<name>` | GET | Raw bundled fixture JSON (`onboarding`, `vanity`) |
| `/api/auth/status` · `/api/auth/login` · `/api/auth/logout` | GET/POST | Session status, sign in with the access token, sign out |
| `/api/capabilities` | GET | Store, LLM, connector and roadmap status |

Request bodies are capped at 1 MB; every POST must send `Content-Type: application/json`
(`415` otherwise); malformed JSON and unknown fixtures return `400`; oversized bodies
return `413`. Fixture names are allowlisted so they cannot escape `scenarios/`.
In-memory sliding-window rate limits: demo 60/min, assess 20/min, login 10/5min
(`429` + `Retry-After`). Every response carries an `X-Request-Id`, and the server logs
one JSON line per request (method, path, status, duration, client) — bodies and tokens
are never logged.

## Access control

Set `VALUEPILOT_ACCESS_TOKEN` to protect `/api/assess` and the portfolio routes.
Sign-in issues an HMAC-SHA256 signed `vp_session` cookie (12h, `HttpOnly; SameSite=Strict`,
`Secure` on Vercel/HTTPS); optionally set `VALUEPILOT_SESSION_SECRET` for a dedicated
signing key. The demo, fixtures, capabilities, and health endpoints stay public.
Locally without a token everything stays open; **on Vercel the protected routes fail
closed with `503` when the token is missing** so a misconfigured deploy never leaks
the portfolio.

## Persistence

- **Local default:** JSON files under `.valuepilot-data/assessments/` (gitignored).
- **Supabase:** set `SUPABASE_SERVICE_ROLE_KEY` only (and optionally `SUPABASE_URL`,
  default `https://agivswajpfdmyifrtyua.supabase.co`). Apply `supabase/schema.sql`
  (new installs) or `supabase/lockdown.sql` (existing installs) in the Supabase SQL
  editor first: RLS is enabled, all `anon`/`authenticated` policies and grants are
  dropped, and only `service_role` may read or write. Publishable/anon keys are
  **rejected** for server persistence — the API reports why via `store.reason` instead
  of silently degrading. Records are written via PostgREST
  (`/rest/v1/valuepilot_assessments`). Locally, a project-root `.env` (gitignored) is
  loaded automatically when running `serve`; real environment variables win.
- **On Vercel:** the local filesystem is not durable. Persistence stays disabled until
  `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY` are set in project env vars;
  `/api/capabilities` and the UI show why. `VALUEPILOT_STORE=file|supabase|none`
  overrides auto-selection.

Never commit real keys; `.env.example` lists the variables. Assessment failures are
still returned if persistence fails, with a `persistence_error` field.

## Deploy to Vercel

The repo is a zero-dependency Python WSGI app:

- `app.py` exports `app`; `pyproject.toml` selects the Python preset and
  `[tool.vercel] entrypoint = "app:app"`.
- `vercel.json` uses `app.py` as the function key and excludes docs/images/tests/
  reports/supabase/local data from the bundle. `scenarios/` and `valuepilot/` are kept.
- Env vars to set in Vercel: `VALUEPILOT_ACCESS_TOKEN` (required — protected routes
  fail closed without it), `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`.
  Optional LLM narration vars are listed in `.env.example`.

```bash
vercel login
vercel --prod
```

`shortcut: rate limiting is per-process in-memory; move to a shared store (e.g.
Upstash/Redis) before running multiple Vercel instances behind one limit.`

## Agents

| Stage | Agent | What it produces |
|---|---|---|
| Understand | `understanding` | Problem statement, alignment, assumptions, open questions, confidence |
| Decompose | `decomposition` | Outcome hypotheses, metric tree, leading/lagging indicators, guardrails |
| Plan | `planning` | Measurement contract checks, expected impact, cost, risks, proceed/delay/reject |
| Execute | `execution` | Execution ladder: completed → accepted → released → available → used → outcomes |
| Execute | `attribution` | Baseline-vs-actual deltas, confounders, attribution kind (`correlation`/`contribution`/`causation`), confidence |
| Challenge | `challenge` | Adversarial findings: vanity metrics, weak baselines, timing-only attribution, missing segments, gaming, guardrail breaches, cost justification |
| Refine | `refinement` | Finding-to-action proposals; never changes the approved target |
| Verify | `verification` | Independent recomputation from raw observations; provenance, window, freshness, policy checks |
| Final Gate | `final_gate` | `accept` / `conditional_accept` / `reject` / `defer` with rationale, owner, follow-ups, human-approval flag |
| Learning | `agent_performance` | Plan accuracy, cost, findings, rework, and verified-outcome feedback |

Every agent output follows the PRD output contract: objective/task, method,
findings, evidence ids, confidence, limitations, risks, recommendation, status,
traceability, and a unique instance id.

## What is enforced

- **Producers never judge their own work.** Challenge, Verification, and Final Gate
  are always separate instances; the orchestrator raises if any judge shares an
  instance with a producer.
- **Output/delivery metrics are never value.** A primary metric in `output` or
  `delivery` is a critical challenge finding and forces rejection.
- **Numbers are deterministic.** Deltas, target progress, ROI, and verification
  recomputation come from code, never from an LLM. The optional LLM only narrates.
- **Uncertainty stays visible.** `uncertain` and `not_yet_measurable` can never be
  accepted; timing-only attribution yields `uncertain`.
- **Guardrails are hard gates.** A breached guardrail makes the composite score
  irrelevant and blocks acceptance, even when baseline equals target.
- **Contracts are versioned preconditions.** An unapproved or incomplete measurement
  contract blocks the workflow before Execute and ends in `defer`.
- **No retroactive success.** Refinement keeps the approved target fixed; a contract
  amended after release fails verification.
- **Audit everything.** Every stage start/complete, gate decision, finding, and
  refinement is recorded with timestamps and instance ids.

### Gate precedence

```
blocked → contract approved → verification passed → no critical findings
→ material findings (conditional acceptance allowed by policy?)
→ outcome state (realized / partially_realized / not_realized / uncertain /
   not_yet_measurable)
→ human approval required?
```

## Scenario JSON

See `scenarios/onboarding.json` and `scenarios/vanity.json`. Key sections:

- `objective`, `problem`, `initiative` — context, owner, approval, work items,
  releases, exposure, cost components, optional `verified_benefit`
- `contract` — primary metric, baseline/target, window, attribution method,
  guardrails, failure criteria, approval
- `metrics[]` — name, category (`output|delivery|quality|customer_outcome|business_outcome`),
  direction (`up|down`), baseline, target, unit, source, owner, guardrail flag, freshness
- `observations[]` — metric, value, period (`pre|post`), observed_at, source, segment
- `evidence[]`, `costs{}`
- `context` — `as_of`, `baseline_period_days`, `confounders[]`, `experiments[]`,
  `instrumentation[]`, `assumptions[]`, `conflicting_objectives[]`
- `policies` — `allow_conditional_acceptance` (opt-in; default `false`),
  `require_human_approval`, `require_human_above_value`
- `weights` — optional composite-score overrides (`customer`, `financial`, `operational`,
  `risk`, `strategic`)

Input is validated at load: unknown metric categories, invalid directions/periods,
duplicate metric names, and observations referencing undeclared metrics are rejected.

## Optional LLM narration

Off by default (fully offline). To add narrative summaries that never alter numbers:

```bash
export VALUE_PILOT_LLM=openai
export OPENAI_API_KEY=...
export OPENAI_BASE_URL=https://api.openai.com/v1   # any OpenAI-compatible endpoint
export VALUE_PILOT_MODEL=gpt-4o-mini
export VALUE_PILOT_LLM_COST=0.002                  # per-call cost estimate for tracking
python3 -m valuepilot llm-check                    # verify the endpoint (none configured = offline)
```

## Value model

- Direction-aware improvement: positive always means better for both `up` and `down` metrics.
- `target_progress = improvement / target_gap`; `>= 0.95` → realized, `> 0` → partial, `<= 0` → not realized.
- `Net Realized Value = verified_benefit − total_cost`; `ROI = net / total_cost × 100` (only when a benefit is supplied).
- Composite score = weighted average of dimension progress. Hard gate on guardrail breach.
- Expected impact is the approved target gap; a plan is never treated as realized value.

## Layout

```
valuepilot/
  models.py        entities + agent output contract
  value.py         deterministic measurement math
  agents.py        the 10 agents
  orchestrator.py  state machine, gates, independence, audit
  scenario.py      scenario loading + validation
  llm.py           optional narration adapter
  report.py        Markdown/JSON rendering
  store.py         file / Supabase / disabled persistence backends
  extensions.py    reserved connectors + planned capability registry
  web.py           WSGI app: UI, JSON API, local server
  ui.html          single-page UI (vanilla JS/CSS, no external assets)
  static/logo.png  ValuePilot mark (the only static asset served)
  cli.py           python -m valuepilot demo|assess|list|serve|capabilities|llm-check
app.py             Vercel entrypoint (exports WSGI app)
pyproject.toml     Python version + Vercel entrypoint
vercel.json        Function config + bundle excludes
scenarios/         onboarding.json, vanity.json (bundled at runtime)
supabase/schema.sql  Assessments table + locked-down RLS (new installs)
supabase/lockdown.sql  Same lockdown for existing installs
.github/workflows/ci.yml  Unit tests, JS syntax check, Playwright e2e + axe
tests/             60 unittest cases + e2e_demo.py (Playwright, axe-core a11y)
```

## Extension points (planned, not implemented)

`GET /api/capabilities` and the UI **Extensions** tab expose these behind env vars:

| Option | Env | Contract |
|---|---|---|
| Live connectors | `GITHUB_TOKEN`, `JIRA_*`, `ANALYTICS_*`, `WAREHOUSE_DSN` | `Connector.fetch_observations()` in `extensions.py` (raises `NotImplementedError` today) |
| Auto re-execution after refinement | `VALUEPILOT_AUTO_REFINE` | Apply an approved proposal to new observations, re-run with targets locked |
| Agent behavior rollout / rollback | `VALUEPILOT_AGENT_POLICY_DIR` | Version and promote agent policies; current build only emits recommendations |
| Live LLM narration test | `VALUE_PILOT_LLM`, `OPENAI_API_KEY`, ... | `python3 -m valuepilot llm-check` already wired; offline by default |
| Real experiment creation/execution | `VALUEPILOT_EXPERIMENT_RUNNER` | Runner that creates holdouts and attaches evidence ids |

## Not built in this MVP

- Live connectors (GitHub, Jira, analytics, warehouse) — contracts reserved, no I/O yet
- Auto re-execution, agent policy rollout/rollback, experiment runner — reserved options only
- Full PRD dashboards (Executive, Traceability, Workflow Monitor, Evidence & Audit views);
  the single-page UI covers assess, portfolio summary, and extension status
- RBAC beyond the single operator token, tenant isolation, multi-user accounts
- LLM narration is implemented but untested against a live endpoint (no API key supplied)

`shortcut: single-process persistence via PostgREST or local JSON files; move to
background jobs and row-level ownership before multi-tenant production use.`
