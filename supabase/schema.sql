-- ValuePilot persistence schema (run in the Supabase SQL editor).
-- Server-side access uses SUPABASE_SERVICE_ROLE_KEY, which bypasses RLS.
-- RLS stays enabled with no client policies, and anon/authenticated privileges
-- are revoked, so publishable/anon keys cannot read or write these records.
create table if not exists public.valuepilot_assessments (
  id uuid primary key,
  initiative_id text not null,
  scenario_id text,
  disposition text not null,
  outcome_state text,
  primary_metric text,
  confidence double precision,
  attribution text,
  net_value double precision,
  roi_pct double precision,
  composite_score double precision,
  hard_gate_failed boolean not null default false,
  owner text,
  created_at timestamptz not null default now(),
  assessment jsonb not null,
  markdown text
);

create index if not exists valuepilot_assessments_created_at_idx
  on public.valuepilot_assessments (created_at desc);

alter table public.valuepilot_assessments enable row level security;

drop policy if exists valuepilot_anon_select on public.valuepilot_assessments;
drop policy if exists valuepilot_anon_insert on public.valuepilot_assessments;
revoke all on table public.valuepilot_assessments from anon, authenticated;
grant select, insert, update, delete on table public.valuepilot_assessments to service_role;
