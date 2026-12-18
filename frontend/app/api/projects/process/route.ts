import { NextRequest, NextResponse } from "next/server";
import { createClient as createServerClient } from "@/lib/supabase/server";
import { createClient as createServiceSupabase } from "@supabase/supabase-js";
import { rateLimit } from "@/lib/rate-limit";
import { enqueueJob } from "@/lib/jobs";

function serviceClient() {
  return createServiceSupabase(
    process.env.NEXT_PUBLIC_SUPABASE_URL!,
    process.env.SUPABASE_SERVICE_ROLE_KEY!,
    { auth: { persistSession: false } }
  );
}

export async function POST(req: NextRequest) {
  try {
    const supabase = await createServerClient();
    const { data: { user } } = await supabase.auth.getUser();
    if (!user) return NextResponse.json({ error: "Unauthorized" }, { status: 401 });

    const rl = await rateLimit(req, { limit: 5, windowSecs: 60, prefix: "process" }, user.id);
    if (!rl.allowed) return rl.response!;

    const { projectId } = await req.json() as { projectId: string };
    if (!projectId) return NextResponse.json({ error: "projectId required" }, { status: 400 });

    const { data: project, error: pErr } = await supabase
      .from("projects").select("id, video_urls").eq("id", projectId).eq("user_id", user.id).single();
    if (pErr || !project) return NextResponse.json({ error: "Project not found" }, { status: 404 });

    const svc = serviceClient();
    if (!project.video_urls?.length) {
      await svc.from("projects")
        .update({ status: "failed", error_message: "No video files found." }).eq("id", projectId);
      return NextResponse.json({ error: "No video files found" }, { status: 400 });
    }

    // Context for the edit prompt, read now and carried in the job payload.
    const [{ data: creatorPatterns }, { data: voiceClones }] = await Promise.all([
      svc.from("creator_patterns")
        .select("pattern_text, confidence, pattern_category")
        .eq("user_id", user.id)
        .order("confidence", { ascending: false })
        .limit(4),
      svc.from("voice_clones")
        .select("id")
        .eq("user_id", user.id)
        .eq("status", "ready")
        .limit(1),
    ]);

    // Quota, the 3-active-jobs cap and the insert happen in one transaction.
    // Nothing is charged here: finish_job charges the edit when the first render succeeds.
    const result = await enqueueJob(svc, {
      userId: user.id,
      projectId,
      kind: "process",
      payload: {
        creator_patterns: creatorPatterns ?? [],
        has_voice_clone: (voiceClones?.length ?? 0) > 0,
      },
    });

    if (!result.ok) {
      // The editor already marked the project as started; show why it did not.
      if (result.code === "quota" || result.code === "user_cap") {
        await svc.from("projects")
          .update({ status: "failed", error_message: result.message }).eq("id", projectId);
      }
      return NextResponse.json(
        { error: result.message, upgradeRequired: result.code === "quota" },
        { status: result.status },
      );
    }

    return NextResponse.json({ ok: true, projectId, jobId: result.jobId, existing: result.existing });
  } catch (err) {
    console.error("[process route]", err);
    return NextResponse.json({ error: "Internal server error" }, { status: 500 });
  }
}
