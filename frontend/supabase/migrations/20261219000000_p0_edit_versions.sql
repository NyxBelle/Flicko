-- ============================================================
-- P0.5: versioned edit documents
-- Apply after 20261218000000_p0_job_queue.sql. Idempotent.
--
-- Every edit is an immutable row in public.edit_versions holding one edit
-- document (schema/edit-document.v1.json). projects.head_version_id points at
-- the current one. A render job renders exactly payload.version_id, and each
-- finished render is recorded in public.edit_renders with what the worker
-- picked at render time (music track, face positions), so rendering the same
-- version again gives the same video.
--
-- Projects from before this migration have no version and cannot be refined
-- or re-rendered; there is no backfill (only test projects exist). Delete them
-- before applying this migration.
--
-- projects.edit_decisions and projects.refinement_history are no longer
-- written. They stay for rollback and are dropped in P0.8.
-- ============================================================

-- ── media_assets: source frame rate, per-clip transcript ──────────────────────

-- Frame rate of the upload (the mezzanine is always 30 fps). info->>'fps' is the
-- mezzanine's rate, so there is nothing to backfill from: older rows stay null.
alter table public.media_assets add column if not exists source_fps numeric;

-- Transcript words of this clip, on its own timeline: [{text, frame, end_frame}]
-- at 30 fps. Refine reads them to caption clips the previous version did not use.
alter table public.media_assets add column if not exists words jsonb not null default '[]'::jsonb;

-- ── edit_versions ─────────────────────────────────────────────────────────────

create table if not exists public.edit_versions (
  id              uuid primary key default gen_random_uuid(),
  project_id      uuid not null references public.projects(id) on delete cascade,
  -- Account deletion reaches versions twice (profiles -> projects -> versions and
  -- profiles -> versions); both cascade, and the trigger below allows either.
  user_id         uuid not null references public.profiles(id) on delete cascade,
  number          integer not null check (number >= 1),
  parent_id       uuid references public.edit_versions(id),
  source          text not null check (source in ('process', 'refine', 'adjust', 'studio')),
  schema_version  integer not null check (schema_version in (1)),
  document        jsonb not null,
  feedback        text,
  job_id          uuid,
  created_at      timestamptz not null default now(),
  unique (project_id, number),
  check ((document->>'schema_version')::integer = schema_version)
);

create index if not exists edit_versions_project_idx on public.edit_versions(project_id, number desc);

alter table public.projects
  add column if not exists head_version_id uuid
  references public.edit_versions(id) deferrable initially deferred;

-- Versions never change. They go only when their project is deleted (cascade).
create or replace function public.edit_versions_immutable()
returns trigger
language plpgsql
set search_path = public
as $$
begin
  if tg_op = 'UPDATE' then
    raise exception 'edit_versions rows are immutable';
  end if;
  if exists (select 1 from public.projects where id = old.project_id)
     and exists (select 1 from public.profiles where id = old.user_id) then
    raise exception 'edit_versions rows are removed only with their project or account';
  end if;
  return old;
end;
$$;

drop trigger if exists edit_versions_immutable on public.edit_versions;
create trigger edit_versions_immutable
  before update or delete on public.edit_versions
  for each row execute procedure public.edit_versions_immutable();

-- ── edit_renders ──────────────────────────────────────────────────────────────

create table if not exists public.edit_renders (
  id          uuid primary key default gen_random_uuid(),
  version_id  uuid not null references public.edit_versions(id) on delete cascade,
  project_id  uuid not null references public.projects(id) on delete cascade,
  user_id     uuid not null references public.profiles(id) on delete cascade,
  job_id      uuid references public.jobs(id) on delete set null,
  path        text not null,
  -- What the worker chose while rendering: {"music": {source, ref, title} | null,
  -- "faces": {clip_id: x fraction | null}}. Reused when this version renders again.
  resolved    jsonb not null default '{}'::jsonb,
  created_at  timestamptz not null default now()
);

create index if not exists edit_renders_version_idx on public.edit_renders(version_id, created_at desc);

-- ── RLS: owners read; only the service role writes ────────────────────────────

alter table public.edit_versions enable row level security;
alter table public.edit_renders enable row level security;

do $$ begin
  if not exists (select 1 from pg_policies where tablename='edit_versions' and policyname='Users can read own edit versions') then
    create policy "Users can read own edit versions" on public.edit_versions for select using (auth.uid() = user_id);
  end if;
  if not exists (select 1 from pg_policies where tablename='edit_renders' and policyname='Users can read own edit renders') then
    create policy "Users can read own edit renders" on public.edit_renders for select using (auth.uid() = user_id);
  end if;
end $$;

revoke insert, update, delete, truncate on public.edit_versions from public, anon, authenticated;
revoke insert, update, delete, truncate on public.edit_renders from public, anon, authenticated;
grant select on public.edit_versions, public.edit_renders to authenticated, service_role;

-- ── _add_version: insert the next version and move the head ───────────────────
-- Internal. The caller holds the project row lock, so numbers cannot race.

create or replace function public._add_version(
  p_project_id uuid,
  p_user_id    uuid,
  p_document   jsonb,
  p_source     text,
  p_feedback   text default null,
  p_job_id     uuid default null
)
returns uuid
language plpgsql
security definer
set search_path = public
as $$
declare
  v_id     uuid;
  v_number integer;
  v_parent uuid;
begin
  select head_version_id into v_parent from public.projects where id = p_project_id;
  select coalesce(max(number), 0) + 1 into v_number from public.edit_versions where project_id = p_project_id;
  insert into public.edit_versions
    (project_id, user_id, number, parent_id, source, schema_version, document, feedback, job_id)
  values
    (p_project_id, p_user_id, v_number, v_parent, p_source,
     (p_document->>'schema_version')::integer, p_document, p_feedback, p_job_id)
  returning id into v_id;
  update public.projects set head_version_id = v_id where id = p_project_id;
  return v_id;
end;
$$;

-- ── create_version: the process job saves its first version (fenced) ──────────
-- Returns the version id, or null when p_worker_id no longer holds the job.
-- Also records stage 'decided' and the version in the job's checkpoint and
-- payload, so a retry renders that version instead of asking Claude again.

create or replace function public.create_version(p_job_id uuid, p_worker_id text, p_document jsonb)
returns uuid
language plpgsql
security definer
set search_path = public
as $$
declare
  j    public.jobs%rowtype;
  v_id uuid;
begin
  select * into j from public.jobs
   where id = p_job_id and locked_by = p_worker_id and status = 'running'
   for update;
  if not found then
    return null;
  end if;
  if j.kind <> 'process' then
    raise exception 'create_version: % jobs do not create versions', j.kind;
  end if;
  if j.checkpoint ? 'version_id' then
    return (j.checkpoint->>'version_id')::uuid;
  end if;

  perform 1 from public.projects where id = j.project_id for update;
  v_id := public._add_version(j.project_id, j.user_id, p_document, 'process', null, j.id);

  update public.jobs
     set stage      = 'decided',
         checkpoint = checkpoint || jsonb_build_object('version_id', v_id),
         payload    = payload || jsonb_build_object('version_id', v_id)
   where id = p_job_id;

  if not exists (select 1 from public.jobs q where q.project_id = j.project_id and q.status = 'queued') then
    perform public.apply_project_patch(j.project_id, jsonb_build_object('status', 'editing'));
  end if;
  return v_id;
end;
$$;

-- ── enqueue_job: p_project_patch is replaced by p_version ─────────────────────
-- Render jobs name the version they render (payload.version_id):
--   p_version {base_version_id, document, source, feedback}: refine / adjust.
--     Refused with code 'stale' unless the head is still base_version_id; the
--     version is inserted, the head moved and the job queued in this transaction.
--   payload.version_id: render that existing version (restore).
--   neither: render the head.
-- Codes when ok = false: not_found, bad_kind, not_ready, busy, stale, quota, user_cap.

drop function if exists public.enqueue_job(uuid, uuid, text, jsonb, jsonb);

create function public.enqueue_job(
  p_user_id    uuid,
  p_project_id uuid,
  p_kind       text,
  p_payload    jsonb default '{}'::jsonb,
  p_version    jsonb default null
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
  v_version   uuid;
  v_payload   jsonb := coalesce(p_payload, '{}'::jsonb);
  v_patch     jsonb;
begin
  if p_kind not in ('process', 'render') then
    return public._job_result(false, 'bad_kind', format('Jobs of kind %s cannot be enqueued yet.', p_kind));
  end if;
  if p_version is not null and p_kind <> 'render' then
    raise exception 'enqueue_job: only render jobs take a new version';
  end if;
  if p_version is not null and (p_version->>'source') not in ('refine', 'adjust', 'studio') then
    raise exception 'enqueue_job: bad version source %', p_version->>'source';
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
    if p_version is not null then
      if v_project.head_version_id is null then
        return public._job_result(false, 'not_ready', 'This project has no edit to change yet.');
      end if;
      if v_project.head_version_id is distinct from (p_version->>'base_version_id')::uuid then
        return public._job_result(false, 'stale', 'This edit changed since you opened it. Reload and try again.');
      end if;
    elsif v_payload ? 'version_id' then
      if not exists (select 1 from public.edit_versions
                      where id = (v_payload->>'version_id')::uuid and project_id = p_project_id) then
        return public._job_result(false, 'not_found', 'That version of this edit does not exist.');
      end if;
      v_version := (v_payload->>'version_id')::uuid;
    elsif v_project.head_version_id is null then
      return public._job_result(false, 'not_ready', 'This project has no edit to render yet.');
    else
      v_version := v_project.head_version_id;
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

  if p_version is not null then
    v_version := public._add_version(p_project_id, p_user_id, p_version->'document',
                                     p_version->>'source', p_version->>'feedback', null);
  end if;
  if v_version is not null then
    v_payload := v_payload || jsonb_build_object('version_id', v_version);
  end if;

  insert into public.jobs (project_id, user_id, kind, queue, payload)
  values (p_project_id, p_user_id, p_kind, 'render', v_payload)
  returning id into v_job_id;

  v_patch := jsonb_build_object('status', 'queued', 'error_message', null);
  if p_kind = 'render' then
    v_patch := v_patch || jsonb_build_object('render_url', null);
  end if;
  perform public.apply_project_patch(p_project_id, v_patch);

  return public._job_result(true, 'queued', null, v_job_id, false)
         || jsonb_build_object('version_id', v_version);
end;
$$;

-- ── job_write: edit_decisions is no longer a project key jobs write ───────────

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
              where k not in ('status', 'transcript', 'error_message')) then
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

-- ── finish_job: p_project is replaced by p_render ─────────────────────────────
-- p_render {path, resolved}, on success: recorded in edit_renders for the job's
-- version. projects.render_url follows it only while that version is the head
-- (a restore may have moved the head meanwhile).

drop function if exists public.finish_job(uuid, text, text, text, text, jsonb, integer);

create function public.finish_job(
  p_job_id        uuid,
  p_worker_id     text,
  p_outcome       text,
  p_error         text default null,
  p_error_kind    text default null,
  p_render        jsonb default null,
  p_retry_seconds integer default 30
)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  j         public.jobs%rowtype;
  v_status  text;
  v_newer   boolean;
  v_charge  boolean := false;
  v_patch   jsonb := '{}'::jsonb;
  v_version uuid;
  v_head    uuid;
begin
  if p_outcome not in ('succeeded', 'failed', 'retry') then
    raise exception 'finish_job: bad outcome %', p_outcome;
  end if;

  select * into j from public.jobs
   where id = p_job_id and locked_by = p_worker_id and status = 'running'
   for update;
  if not found then
    return jsonb_build_object('ok', false, 'status', null, 'charged', false);
  end if;

  if p_outcome = 'succeeded' and coalesce(p_render->>'path', '') = '' then
    raise exception 'finish_job: a succeeded job needs p_render.path';
  end if;
  v_version := coalesce(j.payload->>'version_id', j.checkpoint->>'version_id')::uuid;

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
    if v_version is not null then
      insert into public.edit_renders (version_id, project_id, user_id, job_id, path, resolved)
      values (v_version, j.project_id, j.user_id, j.id, p_render->>'path',
              coalesce(p_render->'resolved', '{}'::jsonb));
    end if;
    select head_version_id into v_head from public.projects where id = j.project_id;
    if v_version is null or v_version = v_head then
      v_patch := jsonb_build_object('render_url', p_render->>'path');
    end if;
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

-- ── restore_version: undo / redo / restore by moving the head ─────────────────
-- Nothing is deleted. If the version has a render, it is shown at once;
-- otherwise a render of it is queued (same checks as enqueue_job).
-- Refused with 'busy' while a job is queued or running for the project.

create or replace function public.restore_version(p_user_id uuid, p_project_id uuid, p_version_id uuid)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_render public.edit_renders%rowtype;
begin
  -- Same lock order as enqueue_job: profile, then project.
  perform 1 from public.profiles where id = p_user_id for update;
  perform 1 from public.projects where id = p_project_id and user_id = p_user_id for update;
  if not found then
    return public._job_result(false, 'not_found', 'Project not found.');
  end if;
  if not exists (select 1 from public.edit_versions where id = p_version_id and project_id = p_project_id) then
    return public._job_result(false, 'not_found', 'That version of this edit does not exist.');
  end if;
  if exists (select 1 from public.jobs where project_id = p_project_id and status in ('queued', 'running')) then
    return public._job_result(false, 'busy', 'Wait for the current render to finish, then try again.');
  end if;

  update public.projects set head_version_id = p_version_id where id = p_project_id;

  select * into v_render from public.edit_renders
   where version_id = p_version_id order by created_at desc limit 1;
  if found then
    perform public.apply_project_patch(p_project_id, jsonb_build_object(
      'render_url', v_render.path, 'status', 'done', 'error_message', null));
    return public._job_result(true, 'restored', null) || jsonb_build_object('rendered', true, 'version_id', p_version_id);
  end if;

  return public.enqueue_job(p_user_id, p_project_id, 'render', jsonb_build_object('version_id', p_version_id), null)
         || jsonb_build_object('rendered', false);
end;
$$;

-- ── Grants ────────────────────────────────────────────────────────────────────

revoke all on function public._add_version(uuid, uuid, jsonb, text, text, uuid) from public, anon, authenticated;
revoke all on function public.create_version(uuid, text, jsonb) from public, anon, authenticated;
revoke all on function public.enqueue_job(uuid, uuid, text, jsonb, jsonb) from public, anon, authenticated;
revoke all on function public.finish_job(uuid, text, text, text, text, jsonb, integer) from public, anon, authenticated;
revoke all on function public.restore_version(uuid, uuid, uuid) from public, anon, authenticated;
revoke all on function public.edit_versions_immutable() from public, anon, authenticated;

grant execute on function public.create_version(uuid, text, jsonb) to service_role;
grant execute on function public.enqueue_job(uuid, uuid, text, jsonb, jsonb) to service_role;
grant execute on function public.finish_job(uuid, text, text, text, text, jsonb, integer) to service_role;
grant execute on function public.restore_version(uuid, uuid, uuid) to service_role;
