import { NextRequest, NextResponse } from "next/server";
import { createClient as createServerClient } from "@/lib/supabase/server";
import { createClient as createServiceSupabase } from "@supabase/supabase-js";
import type { Project } from "@/types";
import type { EditDocument } from "@/types/edit-document";
import { enqueueJob } from "@/lib/jobs";
import { check, InvalidDocument } from "@/lib/edit-document";
import { loadHead } from "@/lib/edit-document/versions";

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

/** The head document with the accepted settings applied (a new object; the head is not touched). */
function applyChanges(doc: EditDocument, changes: Partial<Record<AdjustableField, string>>): EditDocument {
  const next = structuredClone(doc);
  if (changes.caption_style) {
    next.captions.style = changes.caption_style as EditDocument["captions"]["style"];
  }
  if (changes.audio_treatment === "keep_original") {
    next.audio.music = null;
    next.audio.original.mute = false; // muting only ever applied under music
  } else if (changes.audio_treatment) {
    next.audio.music = next.audio.music ?? { energy_level: next.notes.energy_level, track: null };
  }
  return next;
}

export async function POST(req: NextRequest) {
  try {
    const supabase = await createServerClient();
    const { data: { user } } = await supabase.auth.getUser();
    if (!user) return NextResponse.json({ error: "Unauthorized" }, { status: 401 });

    const { projectId, changes, baseVersionId } = await req.json() as {
      projectId: string;
      changes: Partial<Record<string, unknown>>;
      baseVersionId?: string;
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
    if (!p.head_version_id) return NextResponse.json({ error: "No edit to adjust yet" }, { status: 400 });
    if (baseVersionId && baseVersionId !== p.head_version_id) {
      return NextResponse.json(
        { error: "This edit changed since you opened it. Reload and try again.", code: "stale" },
        { status: 409 },
      );
    }

    const db = serviceClient();
    const head = await loadHead(db, p.head_version_id);
    let document: EditDocument;
    try {
      document = check(applyChanges(head.document, accepted));
    } catch (e) {
      if (!(e instanceof InvalidDocument)) throw e;
      console.error("[adjust route] adjusted document is invalid", e.errors);
      return NextResponse.json({ error: "That change could not be applied." }, { status: 422 });
    }

    // Save the new version and queue its render in one transaction (public.enqueue_job).
    const result = await enqueueJob(db, {
      userId: user.id,
      projectId,
      kind: "render",
      version: { baseVersionId: head.id, document, source: "adjust" },
    });
    if (!result.ok) {
      return NextResponse.json({ error: result.message, code: result.code }, { status: result.status });
    }

    return NextResponse.json({ ok: true, jobId: result.jobId, versionId: result.versionId });
  } catch (err) {
    console.error("[adjust route]", err);
    return NextResponse.json({ error: "Internal server error" }, { status: 500 });
  }
}
