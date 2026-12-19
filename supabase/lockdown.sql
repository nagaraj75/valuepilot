-- Existing installs that previously ran the anon-key schema: paste this in the
-- Supabase SQL editor to remove public access. Re-run is safe.
drop policy if exists valuepilot_anon_select on public.valuepilot_assessments;
drop policy if exists valuepilot_anon_insert on public.valuepilot_assessments;
alter table public.valuepilot_assessments enable row level security;
revoke all on table public.valuepilot_assessments from anon, authenticated;
grant select, insert, update, delete on table public.valuepilot_assessments to service_role;
