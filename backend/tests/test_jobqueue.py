"""
Consumer-side tests for jobqueue.py and procs.py (roadmap P0.4), with a fake RPC.
The SQL side (claiming, leases, fencing, charging) is in test_queue_sql.py.
"""

import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import jobqueue  # noqa: E402
import procs  # noqa: E402
from jobqueue import JobContext, PermanentError, Runner  # noqa: E402
from procs import Guard, LeaseLost  # noqa: E402


def make_job(i=1, kind="process", stage=None, attempts=1, checkpoint=None):
    return {
        "id": f"job-{i}", "kind": kind, "project_id": f"proj-{i}", "user_id": "user-1",
        "attempts": attempts, "stage": stage, "checkpoint": checkpoint or {}, "payload": {},
    }


class FakeRpc:
    def __init__(self, jobs=(), renew_ok=True, write_ok=True, version_ok=True):
        self.lock = threading.Lock()
        self.queue = list(jobs)
        self.calls = []
        self.renew_ok = renew_ok
        self.write_ok = write_ok
        self.version_ok = version_ok
        self.finished = []

    def call(self, fn, args, timeout=30):
        with self.lock:
            self.calls.append((fn, args))
            if fn == "claim_job":
                return [self.queue.pop(0)] if self.queue else []
            if fn == "renew_lease":
                return self.renew_ok
            if fn == "job_write":
                return self.write_ok
            if fn == "create_version":
                return "ver-1" if self.version_ok else None
            if fn == "finish_job":
                self.finished.append(args)
                return {"ok": True, "status": "done", "charged": False}
        raise AssertionError(f"unexpected rpc {fn}")

    def writes(self):
        return [a for fn, a in self.calls if fn == "job_write"]


class FakeOps:
    def __init__(self):
        self.calls = []

    def ingest(self, ctx):
        self.calls.append("ingest")
        return ["media"]

    def transcribe(self, ctx, media):
        self.calls.append("transcribe")
        return {"text": "hello", "words": [], "duration": 3.0, "clip_boundaries": [[0, 3]]}

    def decide(self, ctx, media, tx):
        self.calls.append("decide")
        return {"schema_version": 1}

    def load_version(self, ctx):
        self.calls.append("load_version")
        return {"id": ctx.version_id or "head", "document": {"schema_version": 1, "stored": True}}

    def render(self, ctx, media, version):
        self.calls.append("render")
        self.rendered = version
        return {"path": "u/p/out.mp4", "resolved": {}}


def ctx_for(rpc, job):
    return JobContext(rpc, job, "worker-a", Guard())


# ─── Stages and resume ────────────────────────────────────────────────────────

def test_fresh_process_runs_every_stage_and_checkpoints_each():
    rpc, ops = FakeRpc(), FakeOps()
    ctx = ctx_for(rpc, make_job())
    out = jobqueue.run_process(ctx, ops)
    assert out == {"path": "u/p/out.mp4", "resolved": {}}
    assert ops.calls == ["ingest", "transcribe", "decide", "render"]
    stages = [w["p_stage"] for w in rpc.writes() if w["p_stage"]]
    assert stages == ["ingested", "transcribed"]  # create_version records "decided"
    (cv,) = [a for fn, a in rpc.calls if fn == "create_version"]
    assert cv["p_document"] == {"schema_version": 1} and cv["p_worker_id"] == "worker-a"
    assert ops.rendered == {"id": "ver-1", "document": {"schema_version": 1}}
    assert ctx.stage == "decided" and ctx.version_id == "ver-1"
    statuses = [w["p_project"].get("status") for w in rpc.writes() if w["p_project"].get("status")]
    assert statuses == ["transcribing", "analyzing", "deciding", "rendering"]


def test_resumed_job_calls_neither_whisper_nor_claude():
    rpc, ops = FakeRpc(), FakeOps()
    job = make_job(stage="decided", attempts=2, checkpoint={"transcript": {"text": "x"}, "version_id": "ver-7"})
    jobqueue.run_process(ctx_for(rpc, job), ops)
    assert ops.calls == ["ingest", "load_version", "render"]
    assert ops.rendered["id"] == "ver-7"
    assert not [fn for fn, _ in rpc.calls if fn == "create_version"]
    assert all(w["p_stage"] is None for w in rpc.writes())


def test_resume_after_transcription_reuses_checkpoint():
    rpc, ops = FakeRpc(), FakeOps()
    job = make_job(stage="transcribed", checkpoint={"transcript": {"text": "saved", "words": []}})
    jobqueue.run_process(ctx_for(rpc, job), ops)
    assert ops.calls == ["ingest", "decide", "render"]


def test_render_job_renders_the_version_it_names():
    rpc, ops = FakeRpc(), FakeOps()
    job = {**make_job(kind="render"), "payload": {"version_id": "ver-3"}}
    jobqueue.run_render(ctx_for(rpc, job), ops)
    assert ops.calls == ["load_version", "ingest", "render"]
    assert ops.rendered["id"] == "ver-3"


def test_fenced_create_version_raises_lease_lost_and_aborts():
    rpc, ops = FakeRpc(version_ok=False), FakeOps()
    ctx = ctx_for(rpc, make_job(stage="transcribed", checkpoint={"transcript": {"text": "t"}}))
    with pytest.raises(LeaseLost):
        jobqueue.run_process(ctx, ops)
    assert ctx.guard.lost.is_set() and "render" not in ops.calls


def test_fenced_write_raises_lease_lost_and_aborts():
    rpc = FakeRpc(write_ok=False)
    ctx = ctx_for(rpc, make_job())
    with pytest.raises(LeaseLost):
        ctx.write({"status": "rendering"})
    assert ctx.guard.lost.is_set()


# ─── Runner outcomes ──────────────────────────────────────────────────────────

def runner(rpc, handler, **kw):
    return Runner(rpc, {"process": handler, "render": handler}, "worker-a",
                  heartbeat_seconds=kw.pop("heartbeat_seconds", 30), **kw)


def test_success_finishes_with_the_render_record():
    rpc = FakeRpc()
    runner(rpc, lambda ctx: {"path": "x.mp4", "resolved": {"music": None}}).execute(make_job())
    (f,) = rpc.finished
    assert f["p_outcome"] == "succeeded" and f["p_render"] == {"path": "x.mp4", "resolved": {"music": None}}


@pytest.mark.parametrize("attempts,delay", [(1, 30), (2, 120), (3, 120)])
def test_transient_error_retries_with_backoff(attempts, delay):
    rpc = FakeRpc()

    def boom(ctx):
        raise ConnectionError("supabase timeout")

    runner(rpc, boom).execute(make_job(attempts=attempts))
    (f,) = rpc.finished
    assert f["p_outcome"] == "retry"
    assert f["p_error_kind"] == "transient"
    assert f["p_retry_seconds"] == delay


def test_permanent_error_fails_with_plain_message():
    rpc = FakeRpc()

    def bad_clip(ctx):
        raise PermanentError("Clip 2 has no video track.")

    runner(rpc, bad_clip).execute(make_job())
    (f,) = rpc.finished
    assert f["p_outcome"] == "failed"
    assert f["p_error_kind"] == "permanent"
    assert f["p_error"] == "Clip 2 has no video track."


def test_unknown_kind_fails_permanently():
    rpc = FakeRpc()
    runner(rpc, lambda ctx: {}).execute(make_job(kind="plan"))
    (f,) = rpc.finished
    assert f["p_outcome"] == "failed" and "plan" in f["p_error"]


def test_lease_lost_during_handler_writes_nothing():
    rpc = FakeRpc()

    def lost(ctx):
        ctx.guard.abort()
        raise LeaseLost()

    runner(rpc, lost).execute(make_job())
    assert rpc.finished == []


@pytest.mark.skipif(os.name != "posix", reason="needs a POSIX sleep binary and process groups")
def test_lost_lease_kills_running_subprocess_and_skips_finish():
    rpc = FakeRpc(renew_ok=False)
    seen = {}

    def long_ffmpeg(ctx):
        seen["start"] = time.monotonic()
        procs.run(["sleep", "30"])
        seen["returned"] = True  # must not happen: LeaseLost is raised
        return {}

    t0 = time.monotonic()
    runner(rpc, long_ffmpeg, heartbeat_seconds=0.2).execute(make_job())
    assert time.monotonic() - t0 < 10
    assert "returned" not in seen
    assert rpc.finished == []


def test_lease_lost_is_not_swallowed_by_broad_except():
    # The render pipeline has `except Exception` fallbacks; a lost lease must pass through them.
    guard = Guard()
    guard.abort()
    with procs.guarded(guard):
        with pytest.raises(LeaseLost):
            try:
                procs.run(["ffmpeg", "-version"])
            except Exception:
                pytest.fail("LeaseLost was caught by except Exception")


# ─── Consumer loop ────────────────────────────────────────────────────────────

def test_concurrency_is_respected_and_every_job_runs():
    rpc = FakeRpc(jobs=[make_job(i) for i in range(6)])
    active, peak, done = [0], [0], []
    lock = threading.Lock()

    def work(ctx):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.2)
        with lock:
            active[0] -= 1
            done.append(ctx.id)
        return {}

    r = runner(rpc, work, concurrency=2, poll_seconds=0.05)
    r.start()
    deadline = time.monotonic() + 10
    while len(rpc.finished) < 6 and time.monotonic() < deadline:
        time.sleep(0.05)
    r.stop(timeout=5)
    assert sorted(done) == sorted(f"job-{i}" for i in range(6))
    assert 1 <= peak[0] <= 2


def test_stop_stops_claiming():
    rpc = FakeRpc()
    r = runner(rpc, lambda ctx: {}, poll_seconds=0.05)
    r.start()
    time.sleep(0.2)
    r.stop(timeout=5)
    assert all(not t.is_alive() for t in r._threads)
    rpc.queue.append(make_job(9))
    time.sleep(0.2)
    assert rpc.queue, "a stopped runner must not claim"
