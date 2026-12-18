import type { SupabaseClient } from "@supabase/supabase-js";
import type { EditDecision, RefinementEntry } from "@/types";
import type { EditDocument } from "@/types/edit-document";
import { load } from "./index";
import { toPlan } from "./plan";

/** One row of a project's edit history (public.edit_versions), newest last. */
export interface VersionSummary {
  id: string;
  number: number;
  source: "process" | "refine" | "adjust" | "studio";
  feedback: string | null;
  created_at: string;
  rendered: boolean;
}

export interface HeadVersion {
  id: string;
  document: EditDocument;
}

/**
 * The project's current version, upgraded and validated. Works with the service
 * client or the user's own (RLS lets owners read their versions).
 */
export async function loadHead(db: SupabaseClient, headVersionId: string): Promise<HeadVersion> {
  const { data, error } = await db
    .from("edit_versions")
    .select("id, document")
    .eq("id", headVersionId)
    .single();
  if (error || !data) throw new Error(`edit version ${headVersionId} not found`);
  return { id: data.id as string, document: load(data.document) };
}

export async function listVersions(db: SupabaseClient, projectId: string): Promise<VersionSummary[]> {
  const [{ data: versions }, { data: renders }] = await Promise.all([
    db.from("edit_versions")
      .select("id, number, source, feedback, created_at")
      .eq("project_id", projectId)
      .order("number", { ascending: true }),
    db.from("edit_renders").select("version_id").eq("project_id", projectId),
  ]);
  const rendered = new Set((renders ?? []).map((r) => r.version_id as string));
  return (versions ?? []).map((v) => ({ ...(v as Omit<VersionSummary, "rendered">), rendered: rendered.has(v.id as string) }));
}

/** Refine feedback so far, oldest first, as the editor prompt expects it. */
export function refinementHistory(versions: VersionSummary[]): RefinementEntry[] {
  return versions
    .filter((v) => v.source === "refine" && v.feedback)
    .map((v) => ({ feedback: v.feedback as string, applied_at: v.created_at }));
}

/**
 * The document in the shape the result screen and the editor prompt still use
 * (planner adapter until P0.6 / P1 replace both).
 */
export function decisionView(doc: EditDocument): EditDecision {
  const plan = toPlan(doc);
  return { ...plan, hook_moment: 0, editorial_note: plan.editorial_note ?? "" } as unknown as EditDecision;
}
