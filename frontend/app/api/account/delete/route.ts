import { NextResponse } from "next/server";
import { createClient as createServerClient } from "@/lib/supabase/server";
import { createClient as createServiceSupabase, type SupabaseClient } from "@supabase/supabase-js";

// Buckets whose objects are stored under a `${userId}/...` prefix.
const USER_BUCKETS = ["videos", "renders", "voice-samples", "media"] as const;
const PAGE_SIZE = 100;

/** List every object path under `prefix` in a bucket, descending into folders. */
async function listAllPaths(db: SupabaseClient, bucket: string, prefix: string): Promise<string[]> {
  const paths: string[] = [];
  for (let offset = 0; ; offset += PAGE_SIZE) {
    const { data, error } = await db.storage.from(bucket).list(prefix, { limit: PAGE_SIZE, offset });
    if (error) throw new Error(`list ${bucket}/${prefix}: ${error.message}`);
    if (!data || data.length === 0) break;
    for (const entry of data) {
      const full = `${prefix}/${entry.name}`;
      // Folders are returned without an id; files have one.
      if (entry.id === null) paths.push(...(await listAllPaths(db, bucket, full)));
      else paths.push(full);
    }
    if (data.length < PAGE_SIZE) break;
  }
  return paths;
}

/**
 * Permanently delete the signed-in user's account: their stored files first,
 * then the auth user. Every table row is removed by the ON DELETE CASCADE
 * chain from auth.users -> profiles -> projects, subscriptions, usage, etc.
 */
export async function DELETE() {
  const supabase = await createServerClient();
  const { data: { user } } = await supabase.auth.getUser();
  if (!user) return NextResponse.json({ error: "Unauthorized" }, { status: 401 });

  const db = createServiceSupabase(
    process.env.NEXT_PUBLIC_SUPABASE_URL!,
    process.env.SUPABASE_SERVICE_ROLE_KEY!,
    { auth: { persistSession: false } }
  );

  try {
    for (const bucket of USER_BUCKETS) {
      const paths = await listAllPaths(db, bucket, user.id);
      for (let i = 0; i < paths.length; i += PAGE_SIZE) {
        const { error } = await db.storage.from(bucket).remove(paths.slice(i, i + PAGE_SIZE));
        if (error) throw new Error(`remove from ${bucket}: ${error.message}`);
      }
    }

    const { error: delError } = await db.auth.admin.deleteUser(user.id);
    if (delError) throw new Error(`delete user: ${delError.message}`);

    // Clear the session cookies on this response.
    await supabase.auth.signOut().catch(() => undefined);

    return NextResponse.json({ ok: true });
  } catch (err) {
    console.error("[account delete]", err);
    // Nothing is deleted from auth until storage is clean, so a retry is safe.
    return NextResponse.json({ error: "Account deletion failed. Please try again or contact support." }, { status: 500 });
  }
}
