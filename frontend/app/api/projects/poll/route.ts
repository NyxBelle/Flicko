import { NextRequest, NextResponse } from "next/server";
import { createClient } from "@/lib/supabase/server";
import type { EditDecision } from "@/types";
import type { EditDocument } from "@/types/edit-document";
import { decisionView, listVersions, loadHead } from "@/lib/edit-document/versions";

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
      .select("id, status, head_version_id, render_url, error_message, updated_at")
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

    // The current edit and its history (RLS: owners read their own versions).
    let editDocument: EditDocument | null = null;
    let editDecisions: EditDecision | null = null;
    if (project.head_version_id) {
      const head = await loadHead(supabase, project.head_version_id);
      editDocument = head.document;
      editDecisions = decisionView(head.document);
    }
    const versions = await listVersions(supabase, projectId);

    return NextResponse.json({
      ...project,
      edit_document: editDocument,
      edit_decisions: editDecisions,
      versions,
      queue_ahead: queueAhead,
    });
  } catch (err) {
    console.error("[Poll route error]", err);
    return NextResponse.json({ error: "Internal server error" }, { status: 500 });
  }
}
