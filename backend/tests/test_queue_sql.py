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
grant usage on schema auth to anon, authenticated, service_role;
create table if not exists auth.users (
  id uuid primary key,
  email text,
  raw_user_meta_data jsonb not null default '{}'::jsonb
);
create or replace function auth.uid() returns uuid language sql stable as $$
  select nullif(current_setting('request.jwt.claim.sub', true), '')::uuid
$$;
"""

def doc(marker="v"):
    """Stands in for an edit document: the SQL stores it as given (validation is in the apps)."""
    return {"schema_version": 1, "marker": marker}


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
    """decided=True: the project has a first version (as a finished process job leaves it)."""
    pid = conn.execute(
        """insert into public.projects
             (user_id, title, content_context, desired_outcome, target_platform, video_urls, status)
           values (%s, 't', 'c', 'o', 'tiktok', array['clip.mp4'], %s)
           returning id""",
        (uid, "done" if decided else "transcribing"),
    ).fetchone()["id"]
    if decided:
        conn.execute("select public._add_version(%s::uuid, %s::uuid, %s::jsonb, 'process')",
                     (pid, uid, Jsonb(doc("v1"))))
    return pid


def enqueue(conn, uid, pid, kind="process", version=None, payload=None):
    r = conn.execute(
        "select public.enqueue_job(%s::uuid, %s::uuid, %s::text, %s::jsonb, %s::jsonb) as r",
        (uid, pid, kind, Jsonb(payload or {}), Jsonb(version) if version is not None else None),
    ).fetchone()["r"]
    for k in ("job_id", "version_id"):
        if r.get(k):
            r[k] = uuid.UUID(r[k])  # jsonb carries ids as strings
    return r


def head(conn, pid):
    return conn.execute("select head_version_id as h from public.projects where id = %s", (pid,)).fetchone()["h"]


def new_version(base, marker="v", source="refine", feedback=None):
    return {"base_version_id": str(base) if base else None, "document": doc(marker),
            "source": source, "feedback": feedback}


def versions(conn, pid):
    return conn.execute("select * from public.edit_versions where project_id = %s order by number",
                        (pid,)).fetchall()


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


def finish(conn, job_id, worker, outcome, error=None, kind=None, render=None, retry_seconds=30):
    if outcome == "succeeded" and render is None:
        render = {"path": f"u/p/{job_id}.mp4"}
    return conn.execute(
        "select public.finish_job(%s::uuid, %s::text, %s::text, %s::text, %s::text, %s::jsonb, %s::int) as r",
        (job_id, worker, outcome, error, kind, Jsonb(render) if render is not None else None, retry_seconds),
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
    res = finish(conn, jid, "A", "succeeded", render={"path": "stale.mp4"})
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

    # Refine while r1 renders: version 2 is saved, becomes the head, and its render is queued.
    v1 = head(conn, pid)
    r2 = enqueue(conn, uid, pid, "render", version=new_version(v1, "v2", feedback="shorter"))
    assert r2["ok"] and r2["job_id"] != r1["job_id"]
    v2 = r2["version_id"]
    assert head(conn, pid) == v2
    assert job(conn, r2["job_id"])["payload"]["version_id"] == str(v2)
    vs = versions(conn, pid)
    assert [(v["number"], v["source"], v["feedback"]) for v in vs] == [(1, "process", None), (2, "refine", "shorter")]
    assert vs[1]["parent_id"] == v1 and vs[1]["document"] == doc("v2")
    assert project(conn, pid)["status"] == "queued"

    # Another change replaces the queued render, not the running one. Version 2
    # stays in history, unrendered.
    r3 = enqueue(conn, uid, pid, "render", version=new_version(v2, "v3", source="adjust"))
    assert r3["ok"]
    assert job(conn, r2["job_id"])["status"] == "cancelled"
    assert job(conn, r1["job_id"])["status"] == "running"
    assert [v["number"] for v in versions(conn, pid)] == [1, 2, 3]

    # Nothing else is claimable while the project has a running job.
    assert claim(conn, "B") is None

    # r1's progress does not hide that a newer render is waiting.
    assert write(conn, r1["job_id"], "A", {"status": "rendering"}) is True
    assert project(conn, pid)["status"] == "queued"

    # r1 rendered version 1, which is no longer the head: the render is recorded
    # against version 1 but the project's video does not switch to it.
    res = finish(conn, r1["job_id"], "A", "succeeded", render={"path": "u/p/r1.mp4", "resolved": {"music": None}})
    assert res["status"] == "succeeded" and res["charged"] is False
    p = project(conn, pid)
    assert p["status"] == "queued" and p["render_url"] is None
    renders = conn.execute("select * from public.edit_renders where project_id = %s", (pid,)).fetchall()
    assert [(r["version_id"], r["path"], r["resolved"]) for r in renders] == [(v1, "u/p/r1.mp4", {"music": None})]
    assert not conn.execute("select 1 from public.edit_renders where version_id = %s", (v2,)).fetchall()

    j3 = claim(conn, "B")
    assert j3["id"] == r3["job_id"] and j3["payload"]["version_id"] == str(r3["version_id"])
    finish(conn, j3["id"], "B", "succeeded", render={"path": "u/p/r3.mp4"})
    p = project(conn, pid)
    assert p["status"] == "done" and p["render_url"] == "u/p/r3.mp4"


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
    r = enqueue(conn, uid, pid, "render", version=new_version(head(conn, pid), "slow"))
    assert r["ok"] is False and r["code"] == "busy"
    assert len(versions(conn, pid)) == 1  # the refused version was not saved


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
    res = finish(conn, jid, "B", "succeeded", render={"path": "x.mp4"})
    assert res["charged"] is True
    assert job(conn, jid)["charged_at"] is not None
    assert edits_used(conn, uid) == 1
    assert project(conn, pid)["status"] == "done"

    # A repeated finish (or a stale worker's) cannot charge again.
    assert finish(conn, jid, "B", "succeeded")["ok"] is False
    assert edits_used(conn, uid) == 1

    # Re-renders are never charged.
    conn.execute("select public._add_version(%s::uuid, %s::uuid, %s::jsonb, 'process')", (pid, uid, Jsonb(doc())))
    rid = enqueue(conn, uid, pid, "render")["job_id"]
    claim(conn, "B")
    assert finish(conn, rid, "B", "succeeded")["charged"] is False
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


# ─── P0.5: edit versions ──────────────────────────────────────────────────────

def test_versions_number_in_order_and_chain_to_their_parent(conn):
    uid = make_user(conn, "pro")
    pid = make_project(conn, uid, decided=True)
    for n in (2, 3):
        base = head(conn, pid)
        r = enqueue(conn, uid, pid, "render", version=new_version(base, f"v{n}"))
        assert r["ok"], r
        conn.execute("update public.jobs set status = 'cancelled' where id = %s", (r["job_id"],))
    vs = versions(conn, pid)
    assert [v["number"] for v in vs] == [1, 2, 3]
    assert [v["parent_id"] for v in vs] == [None, vs[0]["id"], vs[1]["id"]]
    assert head(conn, pid) == vs[2]["id"]


def test_concurrent_refines_on_the_same_head_save_exactly_one_version(conn):
    uid = make_user(conn, "pro")
    pid = make_project(conn, uid, decided=True)
    base = head(conn, pid)
    results, errors, lock = [], [], threading.Lock()

    def refine(n):
        try:
            with connect() as c:
                r = enqueue(c, uid, pid, "render", version=new_version(base, f"r{n}"))
                with lock:
                    results.append(r)
        except Exception as e:  # pragma: no cover - reported below
            errors.append(e)

    threads = [threading.Thread(target=refine, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)

    assert not errors
    assert sorted(r["code"] for r in results) == ["queued"] + ["stale"] * 7
    assert [v["number"] for v in versions(conn, pid)] == [1, 2]


def test_stale_base_version_is_refused_and_saves_nothing(conn):
    uid = make_user(conn, "pro")
    pid = make_project(conn, uid, decided=True)
    r = enqueue(conn, uid, pid, "render", version=new_version(uuid.uuid4(), "late"))
    assert r["ok"] is False and r["code"] == "stale"
    assert len(versions(conn, pid)) == 1
    assert conn.execute("select count(*) as n from public.jobs").fetchone()["n"] == 0


def test_render_needs_a_version(conn):
    uid = make_user(conn)
    pid = make_project(conn, uid)
    assert enqueue(conn, uid, pid, "render")["code"] == "not_ready"
    assert enqueue(conn, uid, pid, "render", version=new_version(None))["code"] == "not_ready"
    other = make_project(conn, uid, decided=True)
    r = enqueue(conn, uid, pid, "render", payload={"version_id": str(head(conn, other))})
    assert r["code"] == "not_found"  # another project's version


def test_process_job_saves_its_first_version_once_and_fenced(conn):
    uid = make_user(conn)
    pid = make_project(conn, uid)
    jid = enqueue(conn, uid, pid)["job_id"]
    claim(conn, "A")

    def create(worker, marker):
        return conn.execute("select public.create_version(%s::uuid, %s::text, %s::jsonb) as v",
                            (jid, worker, Jsonb(doc(marker)))).fetchone()["v"]

    assert create("B", "intruder") is None
    v = create("A", "first")
    assert v is not None and create("A", "again") == v  # a retry does not add a version
    j = job(conn, jid)
    assert j["stage"] == "decided"
    assert j["checkpoint"]["version_id"] == str(v) and j["payload"]["version_id"] == str(v)
    vs = versions(conn, pid)
    assert [(x["number"], x["source"], x["job_id"], x["document"]) for x in vs] == [(1, "process", jid, doc("first"))]
    assert head(conn, pid) == v and project(conn, pid)["status"] == "editing"

    finish(conn, jid, "A", "succeeded", render={"path": "u/p/first.mp4", "resolved": {"faces": {"c1": 0.4}}})
    r = conn.execute("select * from public.edit_renders").fetchone()
    assert r["version_id"] == v and r["resolved"] == {"faces": {"c1": 0.4}}
    assert project(conn, pid)["render_url"] == "u/p/first.mp4"


def test_versions_cannot_be_changed_or_deleted_but_go_with_their_project(conn):
    uid = make_user(conn)
    pid = make_project(conn, uid, decided=True)
    v = head(conn, pid)
    with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
        conn.execute("update public.edit_versions set feedback = 'x' where id = %s", (v,))
    with pytest.raises(psycopg.errors.RaiseException, match="only with their project or account"):
        conn.execute("delete from public.edit_versions where id = %s", (v,))

    # A second version (its parent is the first) goes too.
    conn.execute("select public._add_version(%s::uuid, %s::uuid, %s::jsonb, 'refine')", (pid, uid, Jsonb(doc("v2"))))
    conn.execute("delete from public.projects where id = %s", (pid,))
    assert conn.execute("select count(*) as n from public.edit_versions").fetchone()["n"] == 0

    # Deleting the account removes projects, and with them their versions.
    pid2 = make_project(conn, uid, decided=True)
    assert pid2
    conn.execute("select public._add_version(%s::uuid, %s::uuid, %s::jsonb, 'refine')", (pid2, uid, Jsonb(doc("v2"))))
    conn.execute("delete from auth.users where id = %s", (uid,))
    assert conn.execute("select count(*) as n from public.edit_versions").fetchone()["n"] == 0


def test_owners_read_their_versions_and_nobody_writes_them(conn):
    u1, u2 = make_user(conn), make_user(conn)
    p1 = make_project(conn, u1, decided=True)
    with connect() as c:
        c.execute("set role authenticated")
        c.execute("select set_config('request.jwt.claim.sub', %s, false)", (str(u1),))
        assert len(c.execute("select id from public.edit_versions").fetchall()) == 1
        c.execute("select set_config('request.jwt.claim.sub', %s, false)", (str(u2),))
        assert c.execute("select id from public.edit_versions").fetchall() == []
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("insert into public.edit_versions (project_id, user_id, number, source, schema_version, document)"
                      " values (%s, %s, 9, 'refine', 1, '{\"schema_version\": 1}')", (p1, u2))
    with connect() as c:
        c.execute("set role authenticated")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("select public.restore_version(%s::uuid, %s::uuid, %s::uuid)", (u1, p1, head(conn, p1)))


def _restore(conn, uid, pid, vid):
    r = conn.execute("select public.restore_version(%s::uuid, %s::uuid, %s::uuid) as r", (uid, pid, vid)).fetchone()["r"]
    if r.get("job_id"):
        r["job_id"] = uuid.UUID(r["job_id"])
    return r


def test_restore_moves_the_head_and_reuses_a_stored_render(conn):
    uid = make_user(conn, "pro")
    pid = make_project(conn, uid, decided=True)
    v1 = head(conn, pid)
    j1 = enqueue(conn, uid, pid, "render")["job_id"]
    claim(conn, "A")
    finish(conn, j1, "A", "succeeded", render={"path": "u/p/v1.mp4"})

    r2 = enqueue(conn, uid, pid, "render", version=new_version(v1, "v2"))
    claim(conn, "A")
    assert _restore(conn, uid, pid, v1)["code"] == "busy"  # a render is running
    finish(conn, r2["job_id"], "A", "succeeded", render={"path": "u/p/v2.mp4"})
    assert project(conn, pid)["render_url"] == "u/p/v2.mp4"

    # Undo: back to version 1, whose render exists: shown at once, no job.
    r = _restore(conn, uid, pid, v1)
    assert r["ok"] and r["rendered"] is True
    p = project(conn, pid)
    assert p["head_version_id"] == v1 and p["render_url"] == "u/p/v1.mp4" and p["status"] == "done"
    assert conn.execute("select count(*) as n from public.jobs where status = 'queued'").fetchone()["n"] == 0
    assert [v["number"] for v in versions(conn, pid)] == [1, 2]  # nothing deleted

    # Redo to version 2 works the same way.
    assert _restore(conn, uid, pid, r2["version_id"])["rendered"] is True
    assert project(conn, pid)["render_url"] == "u/p/v2.mp4"


def test_restoring_an_unrendered_version_queues_its_render(conn):
    uid = make_user(conn, "pro")
    pid = make_project(conn, uid, decided=True)
    v1 = head(conn, pid)
    r2 = enqueue(conn, uid, pid, "render", version=new_version(v1, "v2"))
    conn.execute("update public.jobs set status = 'cancelled' where id = %s", (r2["job_id"],))

    r = _restore(conn, uid, pid, v1)
    assert r["ok"] and r["rendered"] is False
    j = job(conn, r["job_id"])
    assert j["kind"] == "render" and j["payload"]["version_id"] == str(v1)
    assert head(conn, pid) == v1 and project(conn, pid)["status"] == "queued"

    other = make_user(conn)
    assert _restore(conn, other, pid, v1)["code"] == "not_found"
