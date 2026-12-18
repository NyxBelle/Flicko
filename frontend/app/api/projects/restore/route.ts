import { NextRequest, NextResponse } from "next/server";
import { createClient as createServerClient } from "@/lib/supabase/server";
import { createClient as createServiceSupabase } from "@supabase/supabase-js";
import { restoreVersion } from "@/lib/jobs";

function serviceClient() {
  return createServiceSupabase(
    process.env.NEXT_PUBLIC_SUPABASE_URL!,
    process.env.SUPABASE_SERVICE_ROLE_KEY!,
    { auth: { persistSession: false } }
  );
}

/**
 * Make an earlier version of the edit the current one. Nothing is deleted: every
 * version stays in the history. A version rendered before plays at once; otherwise
 * its render is queued (and counts toward the 3-active-jobs cap, never the quota).
 */
export async function POST(req: NextRequest) {
  try {
    const supabase = await createServerClient();
    const { data: { user } } = await supabase.auth.getUser();
    if (!user) return NextResponse.json({ error: "Unauthorized" }, { status: 401 });

    const { projectId, versionId } = await req.json() as { projectId?: string; versionId?: string };
    if (!projectId || !versionId) {
      return NextResponse.json({ error: "Missing required fields" }, { status: 400 });
    }

    const result = await restoreVersion(serviceClient(), { userId: user.id, projectId, versionId });
    if (!result.ok) {
      return NextResponse.json({ error: result.message, code: result.code }, { status: result.status });
    }
    return NextResponse.json({ ok: true, jobId: result.jobId, rendered: result.rendered ?? false });
  } catch (err) {
    console.error("[restore route]", err);
    return NextResponse.json({ error: "Internal server error" }, { status: 500 });
  }
}
