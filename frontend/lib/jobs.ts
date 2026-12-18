import type { SupabaseClient } from "@supabase/supabase-js";
import type { EditDocument } from "@/types/edit-document";

/**
 * Enqueue a worker job (roadmap P0.4, versions P0.5). One RPC = one transaction:
 * the quota check, the 3-active-jobs cap, replacing a queued render, saving a new
 * edit version and the insert all happen together in public.enqueue_job
 * (migration 20261219000000_p0_edit_versions.sql). The worker claims the job from
 * public.jobs; nothing calls the worker over HTTP.
 *
 * `version` saves a new immutable edit version and renders it. It is refused with
 * code "stale" (409) unless the project's head is still `baseVersionId`, so two
 * tabs cannot overwrite each other's edits. A refused job saves nothing.
 */

export type JobKind = "process" | "render";

export interface NewVersion {
  baseVersionId: string;
  document: EditDocument;
  source: "refine" | "adjust" | "studio";
  feedback?: string | null;
}

interface EnqueueRow {
  ok: boolean;
  code: string;
  message: string | null;
  job_id: string | null;
  existing: boolean;
  version_id?: string | null;
  rendered?: boolean;
}

export type EnqueueResult =
  | { ok: true; jobId: string | null; existing: boolean; versionId: string | null; rendered?: boolean }
  | { ok: false; status: number; code: string; message: string };

const HTTP_STATUS: Record<string, number> = {
  not_found: 404,
  bad_kind: 400,
  not_ready: 400,
  busy: 409,
  stale: 409,
  quota: 402,
  user_cap: 429,
};

function toResult(row: EnqueueRow, fallback: string): EnqueueResult {
  if (row.ok) {
    return {
      ok: true,
      jobId: row.job_id,
      existing: row.existing,
      versionId: row.version_id ?? null,
      rendered: row.rendered,
    };
  }
  return {
    ok: false,
    status: HTTP_STATUS[row.code] ?? 400,
    code: row.code,
    message: row.message ?? fallback,
  };
}

export async function enqueueJob(
  db: SupabaseClient,
  args: {
    userId: string;
    projectId: string;
    kind: JobKind;
    payload?: Record<string, unknown>;
    version?: NewVersion;
  },
): Promise<EnqueueResult> {
  const v = args.version;
  const { data, error } = await db.rpc("enqueue_job", {
    p_user_id: args.userId,
    p_project_id: args.projectId,
    p_kind: args.kind,
    p_payload: args.payload ?? {},
    p_version: v
      ? { base_version_id: v.baseVersionId, document: v.document, source: v.source, feedback: v.feedback ?? null }
      : null,
  });
  if (error) throw new Error(`enqueue_job: ${error.message}`);
  return toResult(data as EnqueueRow, "Could not start this edit.");
}

/**
 * Make an earlier version the current one (undo / redo / restore). If that
 * version was rendered before, its video is shown at once (jobId null);
 * otherwise a render is queued.
 */
export async function restoreVersion(
  db: SupabaseClient,
  args: { userId: string; projectId: string; versionId: string },
): Promise<EnqueueResult> {
  const { data, error } = await db.rpc("restore_version", {
    p_user_id: args.userId,
    p_project_id: args.projectId,
    p_version_id: args.versionId,
  });
  if (error) throw new Error(`restore_version: ${error.message}`);
  return toResult(data as EnqueueRow, "Could not restore that version.");
}
