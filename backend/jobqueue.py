"""
Job queue consumer for the Flicko worker (roadmap P0.4).

Jobs live in public.jobs (migration 20261218000000_p0_job_queue.sql). This module
claims them through Supabase RPCs, keeps the lease alive, runs the right handler
and records the outcome. Every database change is one RPC, so each is one
transaction; nothing here relies on a transaction spanning two REST calls.

  claim_job    take the oldest claimable job (reaps expired leases first)
  renew_lease  heartbeat; False means another worker owns the job now
  job_write    fenced project update + stage checkpoint
  create_version  the process job's first edit version (fenced)
  finish_job   outcome + render record + project state + quota charge, in one transaction

The pipeline itself (download, Whisper, Claude, render) is passed in as `ops`,
so the stage and retry logic here is tested with fakes (tests/test_jobqueue.py).
"""

from __future__ import annotations

import threading
import time
import traceback
from typing import Any, Callable, Dict, Optional, Sequence, Tuple

import requests

from procs import Guard, LeaseLost, guarded

STAGES = ("ingested", "transcribed", "decided", "rendered")


class PermanentError(Exception):
    """Fail the job now, without retrying. str(exc) is shown to the user."""


class SupabaseRpc:
    """Minimal PostgREST RPC client using the worker's service-role key."""

    def __init__(self, url: str, key: str, session: Optional[requests.Session] = None) -> None:
        self.url = url.rstrip("/")
        self.key = key
        self.http = session or requests.Session()

    def call(self, fn: str, args: Dict[str, Any], timeout: float = 30) -> Any:
        r = self.http.post(
            f"{self.url}/rest/v1/rpc/{fn}",
            headers={
                "apikey": self.key,
                "Authorization": f"Bearer {self.key}",
                "Content-Type": "application/json",
            },
            json=args,
            timeout=timeout,
        )
        if not r.ok:
            raise RuntimeError(f"rpc {fn} failed ({r.status_code}): {r.text[:300]}")
        return r.json() if r.content else None


class JobContext:
    """One claimed job. All project writes go through write(), which is fenced."""

    def __init__(self, rpc: SupabaseRpc, job: Dict[str, Any], worker_id: str, guard: Guard) -> None:
        self.rpc = rpc
        self.job = job
        self.worker_id = worker_id
        self.guard = guard
        self.stage: Optional[str] = job.get("stage")
        self.checkpoint: Dict[str, Any] = dict(job.get("checkpoint") or {})

    @property
    def id(self) -> str:
        return self.job["id"]

    @property
    def kind(self) -> str:
        return self.job["kind"]

    @property
    def project_id(self) -> str:
        return self.job["project_id"]

    @property
    def user_id(self) -> str:
        return self.job["user_id"]

    @property
    def attempts(self) -> int:
        return int(self.job.get("attempts") or 1)

    @property
    def payload(self) -> Dict[str, Any]:
        return self.job.get("payload") or {}

    def reached(self, stage: str) -> bool:
        return self.stage is not None and STAGES.index(self.stage) >= STAGES.index(stage)

    def write(
        self,
        project: Optional[Dict[str, Any]] = None,
        stage: Optional[str] = None,
        checkpoint: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Update the project row and/or record a finished stage. Raises LeaseLost if fenced out."""
        self.guard.check()
        ok = self.rpc.call("job_write", {
            "p_job_id": self.id,
            "p_worker_id": self.worker_id,
            "p_project": project or {},
            "p_stage": stage,
            "p_checkpoint": checkpoint,
        })
        if ok is not True:
            self.guard.abort()
            raise LeaseLost()
        if stage:
            self.stage = stage
        if checkpoint:
            self.checkpoint.update(checkpoint)

    def create_version(self, document: Dict[str, Any]) -> str:
        """
        Save the first version of the edit (process jobs). Fenced like write(); the
        same RPC records stage 'decided' and the version id, so a retry renders it.
        """
        self.guard.check()
        version_id = self.rpc.call("create_version", {
            "p_job_id": self.id,
            "p_worker_id": self.worker_id,
            "p_document": document,
        })
        if not version_id:
            self.guard.abort()
            raise LeaseLost()
        self.stage = "decided"
        self.checkpoint["version_id"] = version_id
        return version_id

    @property
    def version_id(self) -> Optional[str]:
        """The version this job renders: named in the payload, or saved by this job."""
        return self.payload.get("version_id") or self.checkpoint.get("version_id")


# ─── Stage logic ──────────────────────────────────────────────────────────────
#
# `ops` provides:
#   ingest(ctx) -> media                   local mezzanines + proxies (reuses stored ones)
#   transcribe(ctx, media) -> dict         {"text", "words", "duration", "clip_boundaries"}
#   decide(ctx, media, tx) -> dict         the first edit document (Claude + planner adapter)
#   load_version(ctx) -> dict              {"id", "document"}: ctx.version_id, else the head
#   render(ctx, media, version) -> dict    {"path", "resolved"} for finish_job's p_render

def run_process(ctx: JobContext, ops: Any) -> Dict[str, Any]:
    """First edit: ingest -> transcribe -> decide -> render, resuming after the last finished stage."""
    ctx.write({"status": "rendering" if ctx.reached("decided") else "transcribing"})

    media = ops.ingest(ctx)
    if not ctx.reached("ingested"):
        ctx.write(stage="ingested")

    if ctx.reached("transcribed"):
        tx = ctx.checkpoint["transcript"]
    else:
        tx = ops.transcribe(ctx, media)
        ctx.write({"transcript": tx["text"]}, stage="transcribed", checkpoint={"transcript": tx})

    if ctx.reached("decided"):
        version = ops.load_version(ctx)
    else:
        ctx.write({"status": "analyzing"})
        ctx.write({"status": "deciding"})
        document = ops.decide(ctx, media, tx)
        version = {"id": ctx.create_version(document), "document": document}

    ctx.write({"status": "rendering"})
    return ops.render(ctx, media, version)


def run_render(ctx: JobContext, ops: Any) -> Dict[str, Any]:
    """Re-render (refine / adjust / restore): exactly the version the job names."""
    ctx.write({"status": "rendering"})
    version = ops.load_version(ctx)
    media = ops.ingest(ctx)
    return ops.render(ctx, media, version)


# ─── Runner ───────────────────────────────────────────────────────────────────

Handler = Callable[[JobContext], Optional[Dict[str, Any]]]


class Runner:
    """Claims and runs jobs on `concurrency` threads until stop() is called."""

    def __init__(
        self,
        rpc: SupabaseRpc,
        handlers: Dict[str, Handler],
        worker_id: str,
        *,
        concurrency: int = 1,
        queue: Optional[str] = None,
        poll_seconds: float = 2.0,
        lease_seconds: int = 120,
        heartbeat_seconds: float = 30.0,
        retry_delays: Sequence[int] = (30, 120),
        permanent: Tuple[type, ...] = (PermanentError,),
        describe: Callable[[BaseException, str], str] = lambda exc, tb: str(exc),
    ) -> None:
        self.rpc = rpc
        self.handlers = handlers
        self.worker_id = worker_id
        self.concurrency = max(1, int(concurrency))
        self.queue = queue
        self.poll_seconds = poll_seconds
        self.lease_seconds = lease_seconds
        self.heartbeat_seconds = heartbeat_seconds
        self.retry_delays = list(retry_delays) or [30]
        self.permanent = permanent
        self.describe = describe
        self._stop = threading.Event()
        self._threads: list = []
        self._held_lock = threading.Lock()
        self.held: Dict[str, str] = {}  # job id -> kind, for logs and the internal status route

    # lifecycle
    def start(self) -> None:
        for i in range(self.concurrency):
            t = threading.Thread(target=self._loop, name=f"job-consumer-{i}", daemon=True)
            t.start()
            self._threads.append(t)
        print(f"[queue] {self.worker_id}: {self.concurrency} consumer(s) started")

    def stop(self, timeout: Optional[float] = None) -> None:
        """Stop claiming. A job still running is resumed elsewhere once its lease expires."""
        self._stop.set()
        for t in self._threads:
            t.join(timeout)

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                job = self.claim()
            except Exception as e:
                print(f"[queue] claim failed: {e}")
                self._stop.wait(self.poll_seconds * 5)
                continue
            if job is None:
                self._stop.wait(self.poll_seconds)
                continue
            self.execute(job)

    def claim(self) -> Optional[Dict[str, Any]]:
        rows = self.rpc.call("claim_job", {
            "p_worker_id": self.worker_id,
            "p_lease_seconds": self.lease_seconds,
            "p_queue": self.queue,
        })
        return rows[0] if rows else None

    # one job
    def execute(self, job: Dict[str, Any]) -> None:
        guard = Guard()
        ctx = JobContext(self.rpc, job, self.worker_id, guard)
        done = threading.Event()
        hb = threading.Thread(target=self._heartbeat, args=(ctx, done), daemon=True)
        with self._held_lock:
            self.held[ctx.id] = ctx.kind
        print(f"[queue] {ctx.id} claimed: {ctx.kind} attempt {ctx.attempts} stage={ctx.stage}")
        hb.start()
        try:
            with guarded(guard):
                handler = self.handlers.get(ctx.kind)
                if handler is None:
                    raise PermanentError(f"Jobs of kind '{ctx.kind}' are not supported yet.")
                render = handler(ctx) or {}
            self._finish(ctx, "succeeded", render=render)
        except LeaseLost:
            print(f"[queue] {ctx.id} lease lost; stopped without writing")
        except Exception as exc:
            if guard.lost.is_set():
                print(f"[queue] {ctx.id} lease lost during failure ({type(exc).__name__}); not writing")
                return
            tb = traceback.format_exc()
            permanent = isinstance(exc, self.permanent)
            print(f"[queue] {ctx.id} {'failed' if permanent else 'error, will retry'}:\n{tb}")
            delay = self.retry_delays[min(ctx.attempts - 1, len(self.retry_delays) - 1)]
            self._finish(
                ctx,
                "failed" if permanent else "retry",
                error=self.describe(exc, tb),
                error_kind="permanent" if permanent else "transient",
                retry_seconds=delay,
            )
        finally:
            done.set()
            hb.join(5)
            with self._held_lock:
                self.held.pop(ctx.id, None)

    def _heartbeat(self, ctx: JobContext, done: threading.Event) -> None:
        while not done.wait(self.heartbeat_seconds):
            try:
                ok = self.rpc.call("renew_lease", {
                    "p_job_id": ctx.id,
                    "p_worker_id": self.worker_id,
                    "p_lease_seconds": self.lease_seconds,
                })
            except Exception as e:
                # The lease still has time left; try again on the next beat.
                print(f"[queue] {ctx.id} heartbeat error: {e}")
                continue
            if ok is not True:
                print(f"[queue] {ctx.id} lease taken over; killing child processes")
                ctx.guard.abort()
                return

    def _finish(self, ctx: JobContext, outcome: str, *, render: Optional[dict] = None,
                error: Optional[str] = None, error_kind: Optional[str] = None,
                retry_seconds: int = 30) -> None:
        args = {
            "p_job_id": ctx.id,
            "p_worker_id": self.worker_id,
            "p_outcome": outcome,
            "p_error": error,
            "p_error_kind": error_kind,
            "p_render": render,
            "p_retry_seconds": retry_seconds,
        }
        for attempt in range(3):
            try:
                res = self.rpc.call("finish_job", args) or {}
                break
            except Exception as e:
                print(f"[queue] {ctx.id} finish_job error (try {attempt + 1}/3): {e}")
                if attempt == 2:
                    # The lease expires and another worker resumes from the last stage.
                    return
                time.sleep(2)
        if res.get("ok"):
            charged = " (edit charged)" if res.get("charged") else ""
            print(f"[queue] {ctx.id} -> {res.get('status')}{charged}")
        else:
            print(f"[queue] {ctx.id} finish rejected: job is no longer ours")
