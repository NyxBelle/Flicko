import { NextRequest, NextResponse } from "next/server";
import { createClient as createServerClient } from "@/lib/supabase/server";
import { createClient as createServiceSupabase } from "@supabase/supabase-js";
import { checkUsage } from "@/lib/usage";
import { rateLimit } from "@/lib/rate-limit";
import { callWorker } from "@/lib/worker";
import type { Project } from "@/types";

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
      .from("projects").select("*").eq("id", projectId).eq("user_id", user.id).single();

    if (pErr || !project) return NextResponse.json({ error: "Project not found" }, { status: 404 });

    const p = project as Project;

    // Tier enforcement. Nothing is charged here: the worker records the edit
    // only after the first render succeeds, so failures and retries are free.
    const usageCheck = await checkUsage(user.id, projectId);
    const svc = serviceClient();
    if (!usageCheck.allowed) {
      await svc.from("projects")
        .update({ status: "failed", error_message: usageCheck.reason }).eq("id", projectId);
      return NextResponse.json({ error: usageCheck.reason, upgradeRequired: true }, { status: 402 });
    }

    // Fetch creator patterns + voice clone status in parallel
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
    const hasVoiceClone = (voiceClones?.length ?? 0) > 0;

    // Generate 7-hour signed URLs for the worker
    const videoSignedUrls: string[] = [];
    for (const path of p.video_urls) {
      const { data: signed } = await supabase.storage.from("videos").createSignedUrl(path, 25200);
      if (signed) videoSignedUrls.push(signed.signedUrl);
    }

    if (videoSignedUrls.length === 0) {
      await svc.from("projects")
        .update({ status: "failed", error_message: "No video files found." }).eq("id", projectId);
      return NextResponse.json({ error: "No video files found" }, { status: 400 });
    }

    // Set status immediately so the UI shows EditingView right away
    await svc.from("projects").update({ status: "transcribing", error_message: null }).eq("id", projectId);

    // Hand off the full pipeline to the worker. It holds its own credentials,
    // reads the user's tier itself and updates Supabase directly.
    const workerRes = await callWorker("/process", {
      video_urls:       videoSignedUrls,
      content_context:  p.content_context,
      desired_outcome:  p.desired_outcome,
      target_platform:  p.target_platform,
      audio_preference: p.audio_preference,
      project_id:       projectId,
      user_id:          user.id,
      has_voice_clone:  hasVoiceClone,
      creator_patterns: creatorPatterns ?? [],
      style_preset:     p.style_preset ?? null,
    });

    if (!workerRes.ok) {
      const errText = await workerRes.text();
      await svc.from("projects")
        .update({ status: "failed", error_message: `Worker error: ${errText.slice(0, 300)}` })
        .eq("id", projectId);
      return NextResponse.json({ error: "Worker failed to start" }, { status: 500 });
    }

    return NextResponse.json({ ok: true, projectId });
  } catch (err) {
    console.error("[process route]", err);
    return NextResponse.json({ error: "Internal server error" }, { status: 500 });
  }
}
