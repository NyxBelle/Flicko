import { NextRequest, NextResponse } from "next/server";
import { createClient as createServerClient } from "@/lib/supabase/server";
import { createClient as createServiceSupabase } from "@supabase/supabase-js";
import type { EditDecision, Project } from "@/types";
import { callWorker } from "@/lib/worker";

function serviceClient() {
  return createServiceSupabase(
    process.env.NEXT_PUBLIC_SUPABASE_URL!,
    process.env.SUPABASE_SERVICE_ROLE_KEY!,
    { auth: { persistSession: false } }
  );
}

/**
 * Settings the renderer actually applies. Pacing, colour grade and music mood are
 * not executed by the worker yet (roadmap P1.6, P1.7), so they are rejected here
 * rather than triggering a re-render that changes nothing.
 */
const ADJUSTABLE_FIELDS = ["caption_style", "audio_treatment"] as const;
type AdjustableField = (typeof ADJUSTABLE_FIELDS)[number];

const ALLOWED_VALUES: Record<AdjustableField, readonly string[]> = {
  caption_style:   ["bold_center", "minimal_bottom", "viral_highlight", "professional", "none"],
  audio_treatment: ["trending_sound", "keep_original", "flicko_decides"],
};

export async function POST(req: NextRequest) {
  try {
    const supabase = await createServerClient();
    const { data: { user } } = await supabase.auth.getUser();
    if (!user) return NextResponse.json({ error: "Unauthorized" }, { status: 401 });

    const { projectId, changes } = await req.json() as {
      projectId: string;
      changes: Partial<Record<string, unknown>>;
    };

    if (!projectId || !changes || typeof changes !== "object") {
      return NextResponse.json({ error: "Missing required fields" }, { status: 400 });
    }

    const accepted: Partial<Record<AdjustableField, string>> = {};
    for (const [field, value] of Object.entries(changes)) {
      if (!(ADJUSTABLE_FIELDS as readonly string[]).includes(field)) {
        return NextResponse.json({ error: `"${field}" cannot be adjusted yet` }, { status: 400 });
      }
      const f = field as AdjustableField;
      if (typeof value !== "string" || !ALLOWED_VALUES[f].includes(value)) {
        return NextResponse.json({ error: `Invalid value for ${field}` }, { status: 400 });
      }
      accepted[f] = value;
    }
    if (Object.keys(accepted).length === 0) {
      return NextResponse.json({ error: "No changes" }, { status: 400 });
    }

    const { data: project } = await supabase
      .from("projects").select("*").eq("id", projectId).eq("user_id", user.id).single();

    if (!project) return NextResponse.json({ error: "Project not found" }, { status: 404 });

    const p = project as Project;
    if (!p.edit_decisions) return NextResponse.json({ error: "No edit decisions to adjust" }, { status: 400 });

    const videoSignedUrls: string[] = [];
    for (const path of p.video_urls) {
      const { data: signed } = await supabase.storage
        .from("videos")
        .createSignedUrl(path, 25200);
      if (signed) videoSignedUrls.push(signed.signedUrl);
    }

    if (videoSignedUrls.length === 0) {
      return NextResponse.json({ error: "No video files found" }, { status: 400 });
    }

    // The stored decision also carries transcript_words and video_duration_seconds;
    // spreading it keeps them, so captions survive the re-render.
    const stored = p.edit_decisions as EditDecision & {
      transcript_words?: Array<{ word: string; start: number; end: number }>;
    };
    const updatedDecision = { ...stored, ...accepted } as EditDecision & {
      transcript_words?: Array<{ word: string; start: number; end: number }>;
    };

    const db = serviceClient();
    await db.from("projects").update({
      edit_decisions: updatedDecision as unknown as Record<string, unknown>,
      status: "rendering",
      render_url: null,
      error_message: null,
    }).eq("id", projectId);

    // Fire render to worker — worker updates Supabase directly on completion.
    // Client-side polling in project/[id]/page.tsx handles the rest.
    const renderRes = await callWorker("/render", {
      video_urls:       videoSignedUrls,
      edit_decision:    updatedDecision,
      target_platform:  p.target_platform,
      project_id:       projectId,
      user_id:          user.id,
      transcript_words: stored.transcript_words ?? null,
    });

    if (!renderRes.ok) {
      const errText = await renderRes.text();
      await db.from("projects")
        .update({ status: "failed", error_message: `Worker error: ${errText.slice(0, 300)}` })
        .eq("id", projectId);
      return NextResponse.json({ error: "Worker failed to start render" }, { status: 500 });
    }

    return NextResponse.json({ ok: true });
  } catch (err) {
    console.error("[adjust route]", err);
    return NextResponse.json({ error: "Internal server error" }, { status: 500 });
  }
}
