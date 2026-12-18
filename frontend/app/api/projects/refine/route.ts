import { NextRequest, NextResponse } from "next/server";
import { createClient as createServerClient } from "@/lib/supabase/server";
import { createClient as createServiceSupabase } from "@supabase/supabase-js";
import { makeEditDecision } from "@/lib/claude/editor";
import { enqueueJob } from "@/lib/jobs";
import type { EditDecision, Project, RefinementEntry } from "@/types";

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
    const { feedback } = body;
    if (!projectId || !feedback?.trim()) {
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
    if (!p.edit_decisions || !p.transcript) {
      return NextResponse.json({ error: "Project not ready for refinement" }, { status: 400 });
    }
    previousStatus = p.status;

    const ed = p.edit_decisions as EditDecision & {
      video_duration_seconds?: number;
      transcript_words?: Array<{ word: string; start: number; end: number }>;
    };
    // Prefer stored duration; fall back to last segment end + buffer for old projects
    const duration = ed.video_duration_seconds
      ?? Math.max(...ed.segments.map(s => s.end), 30) + 15;

    // Word timings and duration are pipeline data, not creative choices. Keep them
    // out of the prompt (they can be thousands of tokens and would have to be echoed
    // back inside max_tokens) and re-attach them to the saved decision below.
    const { transcript_words: transcriptWords, video_duration_seconds: _omitDuration, ...decisionForClaude } = ed;
    void _omitDuration;

    // Mark project as deciding so the UI immediately shows activity
    await db.from("projects").update({ status: "deciding" }).eq("id", projectId);

    // Call Claude with refinement context (moves into the worker as a 'plan' job in P0.6)
    const updatedDecision = await makeEditDecision({
      transcript: p.transcript,
      contentContext: p.content_context,
      desiredOutcome: p.desired_outcome,
      targetPlatform: p.target_platform,
      audioPreference: p.audio_preference,
      videoDurationSeconds: duration,
      hasVoiceClone: false,
      userId: user.id,
      stylePreset: p.style_preset,
      refinementFeedback: feedback.trim(),
      existingDecision: decisionForClaude as EditDecision,
      refinementHistory: (p.refinement_history ?? []) as RefinementEntry[],
    });

    const newEntry: RefinementEntry = { feedback: feedback.trim(), applied_at: new Date().toISOString() };
    const history = [...((p.refinement_history ?? []) as RefinementEntry[]), newEntry];

    // Preserve stored duration and word timings so later re-renders keep captions
    const decisionToSave = {
      ...updatedDecision,
      video_duration_seconds: duration,
      ...(transcriptWords ? { transcript_words: transcriptWords } : {}),
    };

    // Save the decision and queue the render in one transaction. A render already
    // running carries on; a render still waiting is replaced by this one.
    const result = await enqueueJob(db, {
      userId: user.id,
      projectId,
      kind: "render",
      projectPatch: {
        edit_decisions: decisionToSave,
        refinement_history: history,
      },
    });

    if (!result.ok) {
      await db.from("projects").update({ status: previousStatus }).eq("id", projectId);
      return NextResponse.json({ error: result.message }, { status: result.status });
    }

    return NextResponse.json({ ok: true, jobId: result.jobId });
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
