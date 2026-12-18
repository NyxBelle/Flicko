import { NextRequest, NextResponse } from "next/server";
import { createClient } from "@/lib/supabase/server";

export async function GET(req: NextRequest) {
  try {
    const supabase = await createClient();
    const {
      data: { user },
    } = await supabase.auth.getUser();

    if (!user) {
      return NextResponse.json({ error: "Unauthorized" }, { status: 401 });
    }

    const { searchParams } = new URL(req.url);
    const projectId = searchParams.get("projectId");

    if (!projectId) {
      return NextResponse.json({ error: "projectId is required" }, { status: 400 });
    }

    const { data: project, error } = await supabase
      .from("projects")
      .select("id, status, edit_decisions, render_url, error_message, updated_at")
      .eq("id", projectId)
      .eq("user_id", user.id)
      .single();

    if (error || !project) {
      return NextResponse.json({ error: "Project not found" }, { status: 404 });
    }

    // "N ahead of you" while the project waits for a worker (public.queue_position).
    let queueAhead: number | null = null;
    if (project.status === "queued") {
      const { data: ahead } = await supabase.rpc("queue_position", { p_project_id: projectId });
      queueAhead = typeof ahead === "number" ? ahead : null;
    }

    return NextResponse.json({ ...project, queue_ahead: queueAhead });
  } catch (err) {
    console.error("[Poll route error]", err);
    return NextResponse.json({ error: "Internal server error" }, { status: 500 });
  }
}
