-- ============================================================
-- P0.4: durable job queue + stored mezzanines
-- Apply after 20261216000000_p0_usage_and_schema_sync.sql. Idempotent.
--
-- Every edit and re-render is a row in public.jobs. Next.js inserts it through
-- enqueue_job(); worker processes claim it with claim_job() (FOR UPDATE SKIP
-- LOCKED), hold it with a lease they renew via renew_lease(), write project
-- state only through job_write() and end it with finish_job(). Each of those is
-- one RPC, so each runs in one transaction: nothing relies on a transaction
-- spanning two REST calls.
--
-- Fencing: job_write() and finish_job() only act while jobs.locked_by is the
-- calling worker and the job is still 'running'. A worker whose lease expired
-- and whose job was taken over can no longer change the project.
-- ============================================================

-- ── projects: new 'queued' status ─────────────────────────────────────────────

alter table public.projects drop constraint if exists projects_status_check;
alter table public.projects add constraint projects_status_check
  check (status in ('draft', 'queued', 'transcribing', 'analyzing', 'deciding', 'editing', 'rendering', 'done', 'failed'));

-- ── jobs ──────────────────────────────────────────────────────────────────────

create table if not exists public.jobs (
  id                uuid primary key default gen_random_uuid(),
  project_id        uuid not null references public.projects(id) on delete cascade,
  user_id           uuid not null references public.profiles(id) on delete cascade,
  -- 'plan' is reserved for P0.6 (refinement moves into the worker); nothing enqueues it yet.
  kind              text not null check (kind in ('process', 'render', 'plan')),
  -- Pool the job runs in. One pool today (claim_job with no filter); the column
  -- lets analysis and render pools split later without a migration.
  queue             text not null default 'render' check (queue in ('analysis', 'render')),
  status            text not null default 'queued'
                      check (status in ('queued', 'running', 'succeeded', 'failed', 'cancelled')),
  -- Last stage this job finished; a retry resumes after it.
  stage             text check (stage in ('ingested', 'transcribed', 'decided', 'rendered')),
  attempts          integer not null default 0,
  max_attempts      integer not null default 3 check (max_attempts >= 1),
  run_after         timestamptz not null default now(),
  locked_by         text,
  lease_expires_at  timestamptz,
  payload           jsonb not null default '{}'::jsonb,
  checkpoint        jsonb not null default '{}'::jsonb,
  last_error        text,
  error_kind        text check (error_kind in ('permanent', 'transient', 'lost')),
  charged_at        timestamptz,
  created_at        timestamptz not null default now(),
  started_at        timestamptz,
  finished_at       timestamptz,
  updated_at        timestamptz not null default now()
);

-- At most one running and one queued job per project. A new render request
-- replaces the queued one while another job keeps running.
create unique index if not exists jobs_one_running_per_project on public.jobs(project_id) where status = 'running';
create unique index if not exists jobs_one_queued_per_project  on public.jobs(project_id) where status = 'queued';
create index if not exists jobs_claim_idx       on public.jobs(created_at, id) where status = 'queued';
create index if not exists jobs_lease_idx       on public.jobs(lease_expires_at) where status = 'running';
create index if not exists jobs_user_active_idx on public.jobs(user_id) where status in ('queued', 'running');

alter table public.jobs enable row level security;

do $$ begin
  if not exists (select 1 from pg_policies where tablename='jobs' and policyname='Users can read own jobs') then
    create policy "Users can read own jobs" on public.jobs for select using (auth.uid() = user_id);
  end if;
end $$;

drop trigger if exists jobs_updated_at on public.jobs;
create trigger jobs_updated_at
  before update on public.jobs
  for each row execute procedure public.set_updated_at();

-- ── media_assets: stored mezzanines and proxies, reused on retry ──────────────
-- One row per uploaded clip. Objects live in the private 'media' bucket under
-- {user_id}/{project_id}/{asset_key}/. Deleting a project sets project_id to
-- null; the worker's retention sweep then deletes the objects and the row.
-- Deleting the account removes the whole {user_id}/ folder (account delete route).

create table if not exists public.media_assets (
  id              uuid primary key default gen_random_uuid(),
  project_id      uuid references public.projects(id) on delete set null,
  user_id         uuid not null references public.profiles(id) on delete cascade,
  source_path     text not null,
  mezzanine_path  text not null,
  proxy_path      text not null,
  info            jsonb not null,
  created_at      timestamptz not null default now(),
  unique (project_id, source_path)
);

create index if not exists media_assets_orphan_idx on public.media_assets(created_at) where project_id is null;

alter table public.media_assets enable row level security;

do $$ begin
  if not exists (select 1 from pg_policies where tablename='media_assets' and policyname='Users can read own media assets') then
    create policy "Users can read own media assets" on public.media_assets for select using (auth.uid() = user_id);
  end if;
end $$;

-- The bucket is private; only the worker (service role) reads and writes it.
do $$ begin
  if to_regclass('storage.buckets') is not null then
    insert into storage.buckets (id, name, public) values ('media', 'media', false) on conflict do nothing;
  end if;
end $$;

-- ── Helpers ───────────────────────────────────────────────────────────────────

-- Edits allowed per period. Must match TIER_LIMITS in frontend/types/index.ts.
create or replace function public.tier_edit_limit(p_tier text)
returns integer language sql immutable as $$
  select case p_tier when 'pro' then 50 when 'starter' then 10 else 2 end
$$;

-- Apply a whitelisted patch to a project row. Internal: not granted to clients.
create or replace function public.apply_project_patch(p_project_id uuid, p_patch jsonb)
returns void
language plpgsql
security definer
set search_path = public
as $$
begin
  if p_patch is null or p_patch = '{}'::jsonb then
    return;
  end if;
  if exists (
    select 1 from jsonb_object_keys(p_patch) k
    where k not in ('status', 'transcript', 'edit_decisions', 'render_url', 'error_message', 'refinement_history')
  ) then
    raise exception 'apply_project_patch: unsupported key in %', p_patch;
  end if;

  update public.projects set
    status             = case when p_patch ? 'status'             then p_patch->>'status'             else status end,
    transcript         = case when p_patch ? 'transcript'         then p_patch->>'transcript'         else transcript end,
    edit_decisions     = case when p_patch ? 'edit_decisions'     then p_patch->'edit_decisions'      else edit_decisions end,
    render_url         = case when p_patch ? 'render_url'         then p_patch->>'render_url'         else render_url end,
    error_message      = case when p_patch ? 'error_message'      then p_patch->>'error_message'      else error_message end,
    refinement_history = case when p_patch ? 'refinement_history' then p_patch->'refinement_history'  else refinement_history end
  where id = p_project_id;
end;
$$;

create or replace function public._job_result(p_ok boolean, p_code text, p_message text, p_job_id uuid default null, p_existing boolean default false)
returns jsonb language sql immutable as $$
  select jsonb_build_object('ok', p_ok, 'code', p_code, 'message', p_message, 'job_id', p_job_id, 'existing', p_existing)
$$;

-- ── enqueue_job: checks and insert in one transaction ─────────────────────────
-- Returns {ok, code, message, job_id, existing}. Codes when ok = false:
--   not_found, bad_kind, not_ready, busy, quota, user_cap
-- p_project_patch (edit_decisions, refinement_history) is applied only when the
-- job is accepted, so a refused refine never leaves a decision that was not rendered.

create or replace function public.enqueue_job(
  p_user_id       uuid,
  p_project_id    uuid,
  p_kind          text,
  p_payload       jsonb default '{}'::jsonb,
  p_project_patch jsonb default '{}'::jsonb
)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_tier      text;
  v_project   public.projects%rowtype;
  v_existing  public.jobs%rowtype;
  v_replace   uuid;
  v_used      integer;
  v_inflight  integer;
  v_active    integer;
  v_limit     integer;
  v_period    text;
  v_job_id    uuid;
  v_patch     jsonb := coalesce(p_project_patch, '{}'::jsonb);
begin
  if p_kind not in ('process', 'render') then
    return public._job_result(false, 'bad_kind', format('Jobs of kind %s cannot be enqueued yet.', p_kind));
  end if;
  if exists (select 1 from jsonb_object_keys(v_patch) k where k not in ('edit_decisions', 'refinement_history')) then
    raise exception 'enqueue_job: unsupported project patch %', v_patch;
  end if;

  -- Lock the user's profile: every enqueue for this user is serialised, so the
  -- quota and active-job checks below cannot race each other.
  select tier into v_tier from public.profiles where id = p_user_id for update;
  if not found then
    return public._job_result(false, 'not_found', 'Account not found.');
  end if;

  select * into v_project from public.projects
   where id = p_project_id and user_id = p_user_id for update;
  if not found then
    return public._job_result(false, 'not_found', 'Project not found.');
  end if;

  if p_kind = 'process' then
    -- Retry or a double click while a job is active returns that job.
    select * into v_existing from public.jobs
     where project_id = p_project_id and status in ('queued', 'running')
     order by created_at desc limit 1;
    if found then
      return public._job_result(true, 'existing', null, v_existing.id, true);
    end if;

    -- Quota: completed edits this period plus first edits still in flight.
    v_limit  := public.tier_edit_limit(v_tier);
    v_period := case when coalesce(v_tier, 'free') = 'free' then 'lifetime'
                     else to_char(now() at time zone 'utc', 'YYYY-MM') end;
    select edits_used into v_used from public.usage_counters
     where user_id = p_user_id and period = v_period;
    select count(*) into v_inflight from public.jobs
     where user_id = p_user_id and kind = 'process' and status in ('queued', 'running');
    if coalesce(v_used, 0) + v_inflight >= v_limit then
      return public._job_result(false, 'quota', format(
        'You have used all %s edit%s for your %s plan%s%s. Upgrade to get more.',
        v_limit,
        case when v_limit = 1 then '' else 's' end,
        coalesce(v_tier, 'free'),
        case when coalesce(v_tier, 'free') = 'free' then '' else ' this month' end,
        case when v_inflight > 0 then format(' (%s still processing)', v_inflight) else '' end));
    end if;
  else
    if v_project.edit_decisions is null and not (v_patch ? 'edit_decisions') then
      return public._job_result(false, 'not_ready', 'This project has no edit to render yet.');
    end if;
    -- A queued render is replaced by the newer request. A queued first edit is not.
    select * into v_existing from public.jobs where project_id = p_project_id and status = 'queued';
    if found then
      if v_existing.kind <> 'render' then
        return public._job_result(false, 'busy', 'This project is still being processed. Try again when it finishes.');
      end if;
      v_replace := v_existing.id;
    end if;
  end if;

  select count(*) into v_active from public.jobs
   where user_id = p_user_id and status in ('queued', 'running')
     and id is distinct from v_replace;
  if v_active >= 3 then
    return public._job_result(false, 'user_cap',
      'You already have 3 edits in progress. Wait for one to finish, then try again.');
  end if;

  if v_replace is not null then
    update public.jobs
       set status = 'cancelled', finished_at = now(), last_error = 'Replaced by a newer request'
     where id = v_replace;
  end if;

  insert into public.jobs (project_id, user_id, kind, queue, payload)
  values (p_project_id, p_user_id, p_kind, 'render', coalesce(p_payload, '{}'::jsonb))
  returning id into v_job_id;

  v_patch := v_patch || jsonb_build_object('status', 'queued', 'error_message', null);
  if p_kind = 'render' then
    v_patch := v_patch || jsonb_build_object('render_url', null);
  end if;
  perform public.apply_project_patch(p_project_id, v_patch);

  return public._job_result(true, 'queued', null, v_job_id, false);
end;
$$;

-- ── claim_job: reap expired leases, then take the oldest claimable job ────────

create or replace function public.claim_job(
  p_worker_id     text,
  p_lease_seconds integer default 120,
  p_queue         text default null
)
returns setof public.jobs
language plpgsql
security definer
set search_path = public
as $$
declare
  r public.jobs%rowtype;
  j public.jobs%rowtype;
begin
  -- 1. Jobs whose worker stopped renewing its lease.
  for r in
    select * from public.jobs
     where status = 'running' and lease_expires_at < now()
       and (p_queue is null or queue = p_queue)
     for update skip locked
  loop
    if exists (select 1 from public.jobs q where q.project_id = r.project_id and q.status = 'queued') then
      -- A newer request is waiting; it supersedes this one.
      update public.jobs
         set status = 'cancelled', locked_by = null, lease_expires_at = null, finished_at = now(),
             error_kind = 'lost', last_error = 'Worker stopped responding; replaced by a newer request'
       where id = r.id;
    elsif r.attempts >= r.max_attempts then
      update public.jobs
         set status = 'failed', locked_by = null, lease_expires_at = null, finished_at = now(),
             error_kind = 'lost', last_error = 'Worker stopped responding on the last attempt'
       where id = r.id;
      perform public.apply_project_patch(r.project_id, jsonb_build_object(
        'status', 'failed',
        'error_message', format('Flicko stopped while working on this edit and could not finish after %s tries. Please retry.', r.attempts)));
    else
      update public.jobs
         set status = 'queued', locked_by = null, lease_expires_at = null, run_after = now(),
             error_kind = 'lost', last_error = 'Worker stopped responding'
       where id = r.id;
      perform public.apply_project_patch(r.project_id, jsonb_build_object('status', 'queued'));
    end if;
  end loop;

  -- 2. Oldest queued job whose project has nothing running.
  select * into j from public.jobs q
   where q.status = 'queued' and q.run_after <= now()
     and (p_queue is null or q.queue = p_queue)
     and not exists (select 1 from public.jobs o where o.project_id = q.project_id and o.status = 'running')
   order by q.created_at, q.id
   limit 1
   for update skip locked;
  if not found then
    return;
  end if;

  update public.jobs
     set status = 'running', locked_by = p_worker_id,
         lease_expires_at = now() + make_interval(secs => p_lease_seconds),
         attempts = attempts + 1, started_at = coalesce(started_at, now())
   where id = j.id
  returning * into j;
  return next j;
end;
$$;

-- ── renew_lease: false means the job is no longer this worker's ───────────────

create or replace function public.renew_lease(p_job_id uuid, p_worker_id text, p_lease_seconds integer default 120)
returns boolean
language plpgsql
security definer
set search_path = public
as $$
begin
  update public.jobs
     set lease_expires_at = now() + make_interval(secs => p_lease_seconds)
   where id = p_job_id and locked_by = p_worker_id and status = 'running';
  return found;
end;
$$;

-- ── job_write: fenced project update + stage checkpoint ───────────────────────
-- Returns false, and changes nothing, unless p_worker_id still holds the job.

create or replace function public.job_write(
  p_job_id     uuid,
  p_worker_id  text,
  p_project    jsonb default '{}'::jsonb,
  p_stage      text default null,
  p_checkpoint jsonb default null
)
returns boolean
language plpgsql
security definer
set search_path = public
as $$
declare
  j       public.jobs%rowtype;
  v_patch jsonb := coalesce(p_project, '{}'::jsonb);
begin
  select * into j from public.jobs
   where id = p_job_id and locked_by = p_worker_id and status = 'running'
   for update;
  if not found then
    return false;
  end if;
  if exists (select 1 from jsonb_object_keys(v_patch) k
              where k not in ('status', 'transcript', 'edit_decisions', 'error_message')) then
    raise exception 'job_write: unsupported project key in %', v_patch;
  end if;

  update public.jobs
     set stage = coalesce(p_stage, stage),
         checkpoint = checkpoint || coalesce(p_checkpoint, '{}'::jsonb)
   where id = p_job_id;

  -- While a newer request waits, the project keeps showing 'queued'.
  if v_patch ? 'status'
     and exists (select 1 from public.jobs q where q.project_id = j.project_id and q.status = 'queued') then
    v_patch := v_patch - 'status';
  end if;
  perform public.apply_project_patch(j.project_id, v_patch);
  return true;
end;
$$;

-- ── finish_job: outcome, project state and quota charge in one transaction ────
-- p_outcome: 'succeeded' | 'failed' (permanent) | 'retry' (transient; becomes
-- 'failed' once attempts are used up). p_error is the user-facing message.
-- A succeeded 'process' job charges one edit, only if charged_at was null.
-- Returns {ok, status, charged}; ok = false when the job is no longer this worker's.

create or replace function public.finish_job(
  p_job_id        uuid,
  p_worker_id     text,
  p_outcome       text,
  p_error         text default null,
  p_error_kind    text default null,
  p_project       jsonb default '{}'::jsonb,
  p_retry_seconds integer default 30
)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  j        public.jobs%rowtype;
  v_status text;
  v_newer  boolean;
  v_charge boolean := false;
  v_patch  jsonb := coalesce(p_project, '{}'::jsonb);
begin
  if p_outcome not in ('succeeded', 'failed', 'retry') then
    raise exception 'finish_job: bad outcome %', p_outcome;
  end if;
  if exists (select 1 from jsonb_object_keys(v_patch) k where k not in ('render_url', 'edit_decisions')) then
    raise exception 'finish_job: unsupported project key in %', v_patch;
  end if;

  select * into j from public.jobs
   where id = p_job_id and locked_by = p_worker_id and status = 'running'
   for update;
  if not found then
    return jsonb_build_object('ok', false, 'status', null, 'charged', false);
  end if;

  v_newer := exists (select 1 from public.jobs q
                      where q.project_id = j.project_id and q.status = 'queued' and q.id <> j.id);

  v_status := case
    when p_outcome = 'succeeded' then 'succeeded'
    when p_outcome = 'failed' then 'failed'
    when v_newer then 'cancelled'
    when j.attempts >= j.max_attempts then 'failed'
    else 'queued'
  end;

  -- Finish and charge in one statement: charged_at is set only if it was null,
  -- and the RETURNING clause reports whether this statement set it.
  update public.jobs
     set status           = v_status,
         charged_at       = case when v_status = 'succeeded' and kind = 'process' and charged_at is null
                                 then now() else charged_at end,
         stage            = case when v_status = 'succeeded' then 'rendered' else stage end,
         locked_by        = case when v_status = 'queued' then null else locked_by end,
         lease_expires_at = null,
         run_after        = case when v_status = 'queued'
                                 then now() + make_interval(secs => greatest(p_retry_seconds, 0))
                                 else run_after end,
         last_error       = coalesce(p_error, last_error),
         error_kind       = coalesce(p_error_kind, error_kind),
         finished_at      = case when v_status in ('succeeded', 'failed', 'cancelled') then now() else null end
   where id = p_job_id
  returning (charged_at is not null and j.charged_at is null) into v_charge;

  if v_charge then
    perform public.record_completed_edit(j.user_id);
  end if;

  if v_status = 'succeeded' then
    perform public.apply_project_patch(j.project_id, v_patch || jsonb_build_object(
      'status', case when v_newer then 'queued' else 'done' end, 'error_message', null));
  elsif v_status = 'failed' and not v_newer then
    perform public.apply_project_patch(j.project_id, jsonb_build_object(
      'status', 'failed',
      'error_message', coalesce(p_error, 'Something went wrong processing your video. Please retry.')));
  elsif v_status = 'queued' then
    perform public.apply_project_patch(j.project_id, jsonb_build_object('status', 'queued'));
  end if;

  return jsonb_build_object('ok', true, 'status', v_status, 'charged', v_charge);
end;
$$;

-- ── queue_position: "N ahead of you" for the project's queued job ─────────────
-- Callable by the signed-in owner; null when the project has no queued job.

create or replace function public.queue_position(p_project_id uuid)
returns integer
language sql
stable
security definer
set search_path = public
as $$
  with mine as (
    select j.id, j.created_at
      from public.jobs j
      join public.projects p on p.id = j.project_id
     where j.project_id = p_project_id and j.status = 'queued' and p.user_id = auth.uid()
  )
  select (
    select count(*)::integer from public.jobs o
     where o.status = 'running'
        or (o.status = 'queued' and (o.created_at, o.id) < (mine.created_at, mine.id))
  )
  from mine
$$;

-- ── fail_orphaned_projects: projects left mid-pipeline with no job ────────────
-- Covers rows from before this migration and refine requests that died in Next.js.

create or replace function public.fail_orphaned_projects(p_minutes integer default 60)
returns integer
language sql
security definer
set search_path = public
as $$
  with f as (
    update public.projects p
       set status = 'failed', error_message = 'This edit stopped before it finished. Please retry.'
     where p.status in ('queued', 'transcribing', 'analyzing', 'deciding', 'editing', 'rendering')
       and p.updated_at < now() - make_interval(mins => p_minutes)
       and not exists (select 1 from public.jobs j where j.project_id = p.id and j.status in ('queued', 'running'))
    returning 1
  )
  select count(*)::integer from f
$$;

-- ── Grants: the worker and Next.js server use the service role ────────────────

revoke all on function public.apply_project_patch(uuid, jsonb) from public, anon, authenticated;
revoke all on function public.enqueue_job(uuid, uuid, text, jsonb, jsonb) from public, anon, authenticated;
revoke all on function public.claim_job(text, integer, text) from public, anon, authenticated;
revoke all on function public.renew_lease(uuid, text, integer) from public, anon, authenticated;
revoke all on function public.job_write(uuid, text, jsonb, text, jsonb) from public, anon, authenticated;
revoke all on function public.finish_job(uuid, text, text, text, text, jsonb, integer) from public, anon, authenticated;
revoke all on function public.fail_orphaned_projects(integer) from public, anon, authenticated;
revoke all on function public.queue_position(uuid) from public, anon;

grant execute on function public.enqueue_job(uuid, uuid, text, jsonb, jsonb) to service_role;
grant execute on function public.claim_job(text, integer, text) to service_role;
grant execute on function public.renew_lease(uuid, text, integer) to service_role;
grant execute on function public.job_write(uuid, text, jsonb, text, jsonb) to service_role;
grant execute on function public.finish_job(uuid, text, text, text, text, jsonb, integer) to service_role;
grant execute on function public.fail_orphaned_projects(integer) to service_role;
grant execute on function public.queue_position(uuid) to authenticated, service_role;
