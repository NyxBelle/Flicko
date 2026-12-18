"""
SQL tests for the P0.4 job queue (frontend/supabase/migrations/*_p0_job_queue.sql).

They apply every migration to a throwaway Postgres, with a small stub for the
Supabase `auth` schema and roles, and exercise the real functions: claiming,
leases, fencing, retries, one-running/one-queued per project, quota charging,
the per-user cap and queue position.

Run: FLICKO_TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/postgres \
     python -m pytest tests/test_queue_sql.py -q
Skipped when FLICKO_TEST_DATABASE_URL is unset. CI runs them against a postgres service.
"""

import glob
import os
import threading
import uuid

import pytest

try:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb
except ImportError:  # pragma: no cover
    psycopg = None

DB_URL = os.getenv("FLICKO_TEST_DATABASE_URL", "")
MIGRATIONS = os.path.join(os.path.dirname(__file__), "..", "..", "frontend", "supabase", "migrations")

pytestmark = pytest.mark.skipif(not DB_URL or psycopg is None, reason="needs FLICKO_TEST_DATABASE_URL and psycopg")

# Just enough of Supabase for the migrations: roles, auth.users, auth.uid().
SUPABASE_STUB = """
do $$ begin
  if not exists (select 1 from pg_roles where rolname = 'anon') then create role anon nologin; end if;
  if not exists (select 1 from pg_roles where rolname = 'authenticated') then create role authenticated nologin; end if;
  if not exists (select 1 from pg_roles where rolname = 'service_role') then create role service_role nologin; end if;
end $$;
create schema if not exists auth;
create table if not exists auth.users (
  id uuid primary key,
  email text,
  raw_user_meta_data jsonb not null default '{}'::jsonb
);
create or replace function auth.uid() returns uuid language sql stable as $$
  select nullif(current_setting('request.jwt.claim.sub', true), '')::uuid
$$;
"""

DECISION = {
    "segments": [{"start": 0, "end": 2, "order": 0, "reason": "hook"}],
    "pacing": "fast", "transition_type": "cut", "audio_treatment": "keep_original",
    "caption_style": "bold_center", "energy_level": 7, "hook_moment": 0, "rationale": "r",
}


# ─── Fixtures and helpers ─────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def schema():
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute(SUPABASE_STUB)
        for path in sorted(glob.glob(os.path.join(MIGRATIONS, "*.sql"))):
            with open(path, encoding="utf-8") as f:
                c.execute(f.read())
    yield


@pytest.fixture
def conn(schema):
    c = psycopg.connect(DB_URL, autocommit=True, row_factory=dict_row)
    c.execute("truncate auth.users, public.profiles, public.projects, public.jobs, "
              "public.media_assets, public.usage_counters cascade")
    c.execute("select set_config('request.jwt.claim.sub', '', false)")
    yield c
    c.close()


def connect():
    return psycopg.connect(DB_URL, autocommit=True, row_factory=dict_row)


def make_user(conn, tier="free"):
    uid = uuid.uuid4()
    conn.execute("insert into auth.users (id, email) values (%s, %s)", (uid, f"{uid}@example.test"))
    conn.execute("update public.profiles set tier = %s where id = %s", (tier, uid))
    return uid


def make_project(conn, uid, decided=False):
    return conn.execute(
        """insert into public.projects
             (user_id, title, content_context, desired_outcome, target_platform, video_urls, edit_decisions, status)
           values (%s, 't', 'c', 'o', 'tiktok', array['clip.mp4'], %s::jsonb, %s)
           returning id""",
        (uid, Jsonb(DECISION) if decided else None, "done" if decided else "transcribing"),
    ).fetchone()["id"]


def enqueue(conn, uid, pid, kind="process", patch=None, payload=None):
    r = conn.execute(
        "select public.enqueue_job(%s::uuid, %s::uuid, %s::text, %s::jsonb, %s::jsonb) as r",
        (uid, pid, kind, Jsonb(payload or {}), Jsonb(patch or {})),
    ).fetchone()["r"]
    if r.get("job_id"):
        r["job_id"] = uuid.UUID(r["job_id"])  # jsonb carries it as a string
    return r


def claim(conn, worker, lease=120):
    rows = conn.execute(
        "select * from public.claim_job(%s::text, %s::int, %s::text)", (worker, lease, None)
    ).fetchall()
    return rows[0] if rows else None


def renew(conn, job_id, worker):
    return conn.execute("select public.renew_lease(%s::uuid, %s::text, 120) as r", (job_id, worker)).fetchone()["r"]


def write(conn, job_id, worker, project=None, stage=None):
    return conn.execute(
        "select public.job_write(%s::uuid, %s::text, %s::jsonb, %s::text, %s::jsonb) as r",
        (job_id, worker, Jsonb(project or {}), stage, None),
    ).fetchone()["r"]


def finish(conn, job_id, worker, outcome, error=None, kind=None, project=None, retry_seconds=30):
    return conn.execute(
        "select public.finish_job(%s::uuid, %s::text, %s::text, %s::text, %s::text, %s::jsonb, %s::int) as r",
        (job_id, worker, outcome, error, kind, Jsonb(project or {}), retry_seconds),
    ).fetchone()["r"]


def job(conn, job_id):
    return conn.execute("select * from public.jobs where id = %s", (job_id,)).fetchone()


def project(conn, pid):
    return conn.execute("select * from public.projects where id = %s", (pid,)).fetchone()


def expire(conn, job_id):
    conn.execute("update public.jobs set lease_expires_at = now() - interval '1 second' where id = %s", (job_id,))


def make_due(conn, job_id):
    conn.execute("update public.jobs set run_after = now() where id = %s", (job_id,))


def edits_used(conn, uid):
    row = conn.execute("select coalesce(sum(edits_used), 0) as n from public.usage_counters where user_id = %s",
                       (uid,)).fetchone()
    return int(row["n"])


# ─── Claiming ─────────────────────────────────────────────────────────────────

def test_concurrent_claims_never_share_a_job(conn):
    uid = make_user(conn, "pro")
    for _ in range(50):
        pid = make_project(conn, uid)
        conn.execute("insert into public.jobs (project_id, user_id, kind) values (%s, %s, 'process')", (pid, uid))

    claimed, errors, lock = [], [], threading.Lock()

    def worker(n):
        try:
            with connect() as c:
                while True:
                    j = claim(c, f"w{n}")
                    if j is None:
                        return
                    with lock:
                        claimed.append(j["id"])
        except Exception as e:  # pragma: no cover - reported below
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)

    assert not errors
    assert len(claimed) == 50
    assert len(set(claimed)) == 50


def test_claim_is_fifo_and_sets_lease(conn):
    uid = make_user(conn, "pro")
    first = enqueue(conn, uid, make_project(conn, uid))["job_id"]
    enqueue(conn, uid, make_project(conn, uid))
    j = claim(conn, "A")
    assert j["id"] == first
    assert j["status"] == "running" and j["locked_by"] == "A" and j["attempts"] == 1
    assert j["lease_expires_at"] is not None


# ─── Leases and fencing ───────────────────────────────────────────────────────

def test_stale_worker_late_write_is_rejected(conn):
    uid = make_user(conn)
    pid = make_project(conn, uid)
    jid = enqueue(conn, uid, pid)["job_id"]

    assert claim(conn, "A")["id"] == jid
    assert write(conn, jid, "A", {"status": "transcribing"}) is True

    expire(conn, jid)
    taken = claim(conn, "B")
    assert taken["id"] == jid and taken["locked_by"] == "B" and taken["attempts"] == 2

    # A wakes up late: every write is refused and nothing changes.
    before = project(conn, pid)
    assert renew(conn, jid, "A") is False
    assert write(conn, jid, "A", {"status": "deciding", "transcript": "stale"}, stage="transcribed") is False
    res = finish(conn, jid, "A", "succeeded", project={"render_url": "stale.mp4"})
    assert res["ok"] is False
    after = project(conn, pid)
    assert after["transcript"] == before["transcript"]
    assert after["status"] == before["status"]
    assert after["render_url"] is None
    assert job(conn, jid)["stage"] is None
    assert edits_used(conn, uid) == 0

    # B still owns it.
    assert renew(conn, jid, "B") is True
    assert write(conn, jid, "B", {"status": "deciding"}) is True


def test_expired_lease_with_attempts_exhausted_fails_job_and_project(conn):
    uid = make_user(conn)
    pid = make_project(conn, uid)
    jid = enqueue(conn, uid, pid)["job_id"]
    claim(conn, "A")
    conn.execute("update public.jobs set attempts = max_attempts where id = %s", (jid,))
    expire(conn, jid)

    assert claim(conn, "B") is None

    j = job(conn, jid)
    assert j["status"] == "failed" and j["error_kind"] == "lost" and j["finished_at"] is not None
    p = project(conn, pid)
    assert p["status"] == "failed"
    assert p["error_message"] == (
        "Flicko stopped while working on this edit and could not finish after 3 tries. Please retry."
    )


def test_expired_lease_with_attempts_left_is_requeued(conn):
    uid = make_user(conn)
    pid = make_project(conn, uid)
    jid = enqueue(conn, uid, pid)["job_id"]
    claim(conn, "A")
    expire(conn, jid)
    j = claim(conn, "B")
    assert j["id"] == jid and j["attempts"] == 2 and j["error_kind"] == "lost"


# ─── Retries ──────────────────────────────────────────────────────────────────

def test_transient_failures_back_off_then_fail_after_third_attempt(conn):
    uid = make_user(conn)
    pid = make_project(conn, uid)
    jid = enqueue(conn, uid, pid)["job_id"]

    claim(conn, "A")
    res = finish(conn, jid, "A", "retry", "TimeoutError: claude", "transient", retry_seconds=30)
    assert res["status"] == "queued"
    j = job(conn, jid)
    assert j["locked_by"] is None
    delay = conn.execute("select extract(epoch from run_after - now()) as s from public.jobs where id = %s",
                         (jid,)).fetchone()["s"]
    assert 20 < float(delay) <= 30
    assert project(conn, pid)["status"] == "queued"
    assert claim(conn, "A") is None  # still backing off

    make_due(conn, jid)
    assert claim(conn, "A")["attempts"] == 2
    assert finish(conn, jid, "A", "retry", "boom", "transient", retry_seconds=120)["status"] == "queued"

    make_due(conn, jid)
    assert claim(conn, "A")["attempts"] == 3
    res = finish(conn, jid, "A", "retry", "Supabase is unreachable", "transient")
    assert res["status"] == "failed"
    p = project(conn, pid)
    assert p["status"] == "failed" and p["error_message"] == "Supabase is unreachable"


def test_permanent_failure_fails_at_once(conn):
    uid = make_user(conn)
    pid = make_project(conn, uid)
    jid = enqueue(conn, uid, pid)["job_id"]
    claim(conn, "A")
    res = finish(conn, jid, "A", "failed", "Clip 1 has no video track.", "permanent")
    assert res["status"] == "failed"
    assert job(conn, jid)["attempts"] == 1
    p = project(conn, pid)
    assert p["status"] == "failed" and p["error_message"] == "Clip 1 has no video track."


# ─── One running + one queued per project ─────────────────────────────────────

def test_refine_while_render_is_running(conn):
    uid = make_user(conn, "pro")
    pid = make_project(conn, uid, decided=True)

    r1 = enqueue(conn, uid, pid, "render")
    assert r1["ok"]
    assert claim(conn, "A")["id"] == r1["job_id"]

    # Refine while r1 renders: the new decision is saved and a render queued.
    refined = {**DECISION, "caption_style": "none"}
    r2 = enqueue(conn, uid, pid, "render", patch={"edit_decisions": refined, "refinement_history": [{"feedback": "x"}]})
    assert r2["ok"] and r2["job_id"] != r1["job_id"]
    p = project(conn, pid)
    assert p["status"] == "queued" and p["edit_decisions"]["caption_style"] == "none"
    assert p["refinement_history"] == [{"feedback": "x"}]

    # Another change replaces the queued render, not the running one.
    r3 = enqueue(conn, uid, pid, "render")
    assert r3["ok"]
    assert job(conn, r2["job_id"])["status"] == "cancelled"
    assert job(conn, r1["job_id"])["status"] == "running"

    # Nothing else is claimable while the project has a running job.
    assert claim(conn, "B") is None

    # r1's progress does not hide that a newer render is waiting.
    assert write(conn, r1["job_id"], "A", {"status": "rendering"}) is True
    assert project(conn, pid)["status"] == "queued"

    res = finish(conn, r1["job_id"], "A", "succeeded", project={"render_url": "u/p/r1.mp4"})
    assert res["status"] == "succeeded" and res["charged"] is False
    p = project(conn, pid)
    assert p["status"] == "queued" and p["render_url"] == "u/p/r1.mp4"

    assert claim(conn, "B")["id"] == r3["job_id"]


def test_second_process_request_returns_the_active_job(conn):
    uid = make_user(conn)
    pid = make_project(conn, uid)
    a = enqueue(conn, uid, pid)
    b = enqueue(conn, uid, pid)
    assert b["ok"] and b["existing"] is True and b["job_id"] == a["job_id"]
    assert conn.execute("select count(*) as n from public.jobs").fetchone()["n"] == 1


def test_render_refused_while_first_edit_is_queued(conn):
    uid = make_user(conn, "pro")
    pid = make_project(conn, uid, decided=True)
    enqueue(conn, uid, pid, "process")
    r = enqueue(conn, uid, pid, "render", patch={"edit_decisions": {**DECISION, "pacing": "slow"}})
    assert r["ok"] is False and r["code"] == "busy"
    assert project(conn, pid)["edit_decisions"]["pacing"] == "fast"  # patch not applied


def test_plan_jobs_cannot_be_enqueued_yet(conn):
    uid = make_user(conn)
    pid = make_project(conn, uid, decided=True)
    assert enqueue(conn, uid, pid, "plan")["code"] == "bad_kind"


# ─── Quota and caps ───────────────────────────────────────────────────────────

def test_edit_is_charged_exactly_once(conn):
    uid = make_user(conn)
    pid = make_project(conn, uid)
    jid = enqueue(conn, uid, pid)["job_id"]

    claim(conn, "A")
    finish(conn, jid, "A", "retry", "blip", "transient", retry_seconds=0)
    assert edits_used(conn, uid) == 0

    make_due(conn, jid)
    claim(conn, "B")
    res = finish(conn, jid, "B", "succeeded", project={"render_url": "x.mp4"})
    assert res["charged"] is True
    assert job(conn, jid)["charged_at"] is not None
    assert edits_used(conn, uid) == 1
    assert project(conn, pid)["status"] == "done"

    # A repeated finish (or a stale worker's) cannot charge again.
    assert finish(conn, jid, "B", "succeeded")["ok"] is False
    assert edits_used(conn, uid) == 1

    # Re-renders are never charged.
    rid = enqueue(conn, uid, pid, "render", patch={"edit_decisions": DECISION})["job_id"]
    claim(conn, "B")
    assert finish(conn, rid, "B", "succeeded", project={"render_url": "y.mp4"})["charged"] is False
    assert edits_used(conn, uid) == 1


def test_quota_counts_completed_and_in_flight_edits(conn):
    uid = make_user(conn)  # free: 2 edits for life
    conn.execute("insert into public.usage_counters (user_id, period, edits_used) values (%s, 'lifetime', 1)", (uid,))
    assert enqueue(conn, uid, make_project(conn, uid))["ok"]
    r = enqueue(conn, uid, make_project(conn, uid))
    assert r["ok"] is False and r["code"] == "quota"
    assert "(1 still processing)" in r["message"]


def test_fourth_active_job_is_refused(conn):
    uid = make_user(conn, "pro")
    pids = [make_project(conn, uid) for _ in range(4)]
    for pid in pids[:3]:
        assert enqueue(conn, uid, pid)["ok"]
    r = enqueue(conn, uid, pids[3])
    assert r["ok"] is False and r["code"] == "user_cap"
    assert r["message"].startswith("You already have 3 edits in progress")


def test_replacing_a_queued_render_does_not_count_against_the_cap(conn):
    uid = make_user(conn, "pro")
    decided = make_project(conn, uid, decided=True)
    assert enqueue(conn, uid, decided, "render")["ok"]
    for _ in range(2):
        assert enqueue(conn, uid, make_project(conn, uid))["ok"]
    assert enqueue(conn, uid, decided, "render")["ok"]


# ─── Queue position, orphans, retention ───────────────────────────────────────

def test_queue_position_counts_jobs_ahead_for_the_owner_only(conn):
    u1, u2 = make_user(conn, "pro"), make_user(conn, "pro")
    p1, p2, p3 = make_project(conn, u1), make_project(conn, u2), make_project(conn, u1)
    for uid, pid in ((u1, p1), (u2, p2), (u1, p3)):
        enqueue(conn, uid, pid)

    def position(as_user, pid):
        conn.execute("select set_config('request.jwt.claim.sub', %s, false)", (str(as_user),))
        return conn.execute("select public.queue_position(%s::uuid) as n", (pid,)).fetchone()["n"]

    assert position(u1, p1) == 0
    assert position(u1, p3) == 2
    assert position(u1, p2) is None  # not theirs
    claim(conn, "A")                 # p1 starts running: still ahead of p3
    assert position(u1, p3) == 2
    assert position(u1, p1) is None  # no longer queued


def test_projects_left_mid_pipeline_without_a_job_are_failed(conn):
    uid = make_user(conn)
    stuck, active = make_project(conn, uid), make_project(conn, uid)
    enqueue(conn, uid, active)
    conn.execute("set session_replication_role = replica")  # keep the backdated updated_at
    conn.execute("update public.projects set updated_at = now() - interval '2 hours'")
    conn.execute("set session_replication_role = origin")

    assert conn.execute("select public.fail_orphaned_projects(60) as n").fetchone()["n"] == 1
    assert project(conn, stuck)["status"] == "failed"
    assert project(conn, active)["status"] == "queued"


def test_deleting_a_project_orphans_its_media_for_the_sweep(conn):
    uid = make_user(conn)
    pid = make_project(conn, uid)
    conn.execute(
        """insert into public.media_assets (project_id, user_id, source_path, mezzanine_path, proxy_path, info)
           values (%s, %s, 'clip.mp4', 'u/p/k/mezzanine.mp4', 'u/p/k/proxy_540p.mp4', '{}'::jsonb)""",
        (pid, uid),
    )
    conn.execute("delete from public.projects where id = %s", (pid,))
    row = conn.execute("select project_id from public.media_assets").fetchone()
    assert row["project_id"] is None
