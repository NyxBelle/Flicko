-- ============================================================
-- P0: charge edits on success, and sync columns the app already uses
-- Idempotent. Apply after 20240101000000_initial_schema.sql.
-- ============================================================

-- Columns read and written by the app but missing from the initial migration.
alter table public.projects add column if not exists style_preset text;
alter table public.projects add column if not exists refinement_history jsonb not null default '[]'::jsonb;

-- Count one completed edit for a user, atomically.
-- Period rules match frontend/lib/usage.ts: free = 'lifetime', paid = 'YYYY-MM' (UTC).
-- Called by the worker (service role) only after a first render succeeds.
create or replace function public.record_completed_edit(p_user_id uuid)
returns integer
language plpgsql
security definer
set search_path = public
as $$
declare
  v_tier   text;
  v_period text;
  v_used   integer;
begin
  select tier into v_tier from public.profiles where id = p_user_id;
  if v_tier is null then
    raise exception 'profile % not found', p_user_id;
  end if;

  v_period := case when v_tier = 'free' then 'lifetime'
                   else to_char(now() at time zone 'utc', 'YYYY-MM') end;

  insert into public.usage_counters (user_id, period, edits_used)
  values (p_user_id, v_period, 1)
  on conflict (user_id, period)
  do update set edits_used = public.usage_counters.edits_used + 1
  returning edits_used into v_used;

  return v_used;
end;
$$;

revoke all on function public.record_completed_edit(uuid) from public, anon, authenticated;
grant execute on function public.record_completed_edit(uuid) to service_role;
