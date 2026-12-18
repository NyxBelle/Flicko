import { NextRequest, NextResponse } from "next/server";
import { createClient as createServerClient } from "@/lib/supabase/server";
import { createClient as createServiceSupabase } from "@supabase/supabase-js";
import { makeEditDecision } from "@/lib/claude/editor";
import { enqueueJob } from "@/lib/jobs";
import { check, fromPlan, InvalidDocument, toPlan, FPS, type AssetWord, type Plan } from "@/lib/edit-document";
import { listVersions, loadHead, refinementHistory } from "@/lib/edit-document/versions";
import type { EditDecision, Project } from "@/types";

// Claude calls can take up to ~30s; give the function room to breathe
export const maxDuration = 90;

function serviceClient() {
  return createServiceSupabase(
    process.env.NEXT_PUBLIC_SUPABASE_URL!,
    process.env.SUPABASE_SERVICE_ROLE_KEY!,
    { auth: { persistSession: false } }
  );
}

export async function POST(req: NextRequest) {
  const db = serviceClient();
  let projectId: string | undefined;
  let previousStatus: string | undefined;

  try {
    const supabase = await createServerClient();
    const { data: { user } } = await supabase.auth.getUser();
    if (!user) return NextResponse.json({ error: "Unauthorized" }, { status: 401 });

    const body = await req.json() as { projectId: string; feedback: string };
    projectId = body.projectId;
    const feedback = body.feedback?.trim();
    if (!projectId || !feedback) {
      return NextResponse.json({ error: "Missing required fields" }, { status: 400 });
    }

    const { data: project } = await db
      .from("projects")
      .select("*")
      .eq("id", projectId)
      .eq("user_id", user.id)
      .single();

    if (!project) return NextResponse.json({ error: "Project not found" }, { status: 404 });

    const p = project as Project;
    if (!p.head_version_id || !p.transcript) {
      return NextResponse.json({ error: "Project not ready for refinement" }, { status: 400 });
    }
    previousStatus = p.status;

    const head = await loadHead(db, p.head_version_id);
    const history = refinementHistory(await listVersions(db, projectId));
    const assets = head.document.assets;
    const duration = assets.reduce((s, a) => s + a.duration_frames, 0) / FPS;

    // Each clip's own transcript words, so clips the last version left out can be captioned.
    const { data: rows } = await db
      .from("media_assets")
      .select("id, words")
      .eq("project_id", projectId);
    const wordsById = new Map((rows ?? []).map((r) => [r.id as string, (r.words ?? []) as AssetWord[]]));
    const assetWords = assets.map((a) => wordsById.get(a.id) ?? []);

    // Mark project as deciding so the UI immediately shows activity
    await db.from("projects").update({ status: "deciding" }).eq("id", projectId);

    // Planner adapter until P0.6: Claude still edits the old segment shape, on the
    // joined timeline. toPlan / fromPlan convert in and out of the document.
    const updated = await makeEditDecision({
      transcript: p.transcript,
      contentContext: p.content_context,
      desiredOutcome: p.desired_outcome,
      targetPlatform: p.target_platform,
      audioPreference: p.audio_preference,
      videoDurationSeconds: duration,
      hasVoiceClone: false,
      userId: user.id,
      stylePreset: p.style_preset,
      refinementFeedback: feedback,
      existingDecision: toPlan(head.document) as unknown as EditDecision,
      refinementHistory: history,
    });

    let document;
    try {
      document = check(fromPlan(updated as unknown as Plan, assets, assetWords, p.target_platform));
    } catch (e) {
      if (!(e instanceof InvalidDocument)) throw e;
      console.error("[refine route] planner answer is not a valid document", e.errors);
      await db.from("projects").update({ status: previousStatus }).eq("id", projectId);
      const message = e.errors[0]?.code === "no_clips"
        ? "Flicko's new cut didn't land inside your clips. Try rephrasing your feedback."
        : "Flicko couldn't turn that feedback into a valid edit. Please try again.";
      return NextResponse.json({ error: message }, { status: 422 });
    }

    // Save the new version and queue its render in one transaction. A render already
    // running carries on; a render still waiting is replaced by this one.
    const result = await enqueueJob(db, {
      userId: user.id,
      projectId,
      kind: "render",
      version: { baseVersionId: head.id, document, source: "refine", feedback },
    });

    if (!result.ok) {
      await db.from("projects").update({ status: previousStatus }).eq("id", projectId);
      return NextResponse.json({ error: result.message, code: result.code }, { status: result.status });
    }

    return NextResponse.json({ ok: true, jobId: result.jobId, versionId: result.versionId });
  } catch (err) {
    console.error("[refine route]", err);
    if (projectId && previousStatus) {
      // Nothing was queued: put the project back as it was, so the current video stays.
      try {
        await db.from("projects").update({ status: previousStatus }).eq("id", projectId);
      } catch { /* best-effort — don't mask the original error */ }
    }
    return NextResponse.json({ error: "Refinement failed. Please try again." }, { status: 500 });
  }
}
