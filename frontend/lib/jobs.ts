import type { SupabaseClient } from "@supabase/supabase-js";

/**
 * Enqueue a worker job (roadmap P0.4). One RPC = one transaction: the quota
 * check, the 3-active-jobs cap, replacing a queued render and the insert all
 * happen together in public.enqueue_job (migration 20261218000000_p0_job_queue.sql).
 * The worker claims the job from public.jobs; nothing calls the worker over HTTP.
 *
 * `projectPatch` (edit_decisions, refinement_history) is saved only if the job
 * is accepted, so a refused re-render never leaves an unrendered decision.
 */

export type JobKind = "process" | "render";

interface EnqueueRow {
  ok: boolean;
  code: string;
  message: string | null;
  job_id: string | null;
  existing: boolean;
}

export type EnqueueResult =
  | { ok: true; jobId: string; existing: boolean }
  | { ok: false; status: number; code: string; message: string };

const HTTP_STATUS: Record<string, number> = {
  not_found: 404,
  bad_kind: 400,
  not_ready: 400,
  busy: 409,
  quota: 402,
  user_cap: 429,
};

export async function enqueueJob(
  db: SupabaseClient,
  args: {
    userId: string;
    projectId: string;
    kind: JobKind;
    payload?: Record<string, unknown>;
    projectPatch?: { edit_decisions?: unknown; refinement_history?: unknown };
  },
): Promise<EnqueueResult> {
  const { data, error } = await db.rpc("enqueue_job", {
    p_user_id: args.userId,
    p_project_id: args.projectId,
    p_kind: args.kind,
    p_payload: args.payload ?? {},
    p_project_patch: args.projectPatch ?? {},
  });
  if (error) throw new Error(`enqueue_job: ${error.message}`);

  const row = data as EnqueueRow;
  if (row.ok && row.job_id) return { ok: true, jobId: row.job_id, existing: row.existing };
  return {
    ok: false,
    status: HTTP_STATUS[row.code] ?? 400,
    code: row.code,
    message: row.message ?? "Could not start this edit.",
  };
}
