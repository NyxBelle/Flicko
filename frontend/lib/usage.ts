import { createClient } from "@supabase/supabase-js";
import type { UserTier } from "@/types";
import { TIER_LIMITS } from "@/types";
import { getCurrentPeriod } from "./utils";

// Uses service role to bypass RLS for server-side enforcement
function getServiceClient() {
  return createClient(
    process.env.NEXT_PUBLIC_SUPABASE_URL!,
    process.env.SUPABASE_SERVICE_ROLE_KEY!,
    { auth: { persistSession: false } }
  );
}

// Statuses of a first edit that is still running and will be charged when it finishes.
const IN_FLIGHT_STATUSES = ["transcribing", "analyzing", "deciding", "editing"];

export interface UsageCheckResult {
  allowed: boolean;
  reason?: string;
  editsUsed: number;
  editsLimit: number;
  tier: UserTier;
}

/**
 * Check whether the user may start a new edit. Does NOT charge it: the worker
 * charges via public.record_completed_edit only after the first render succeeds,
 * so failed jobs and retries do not consume quota.
 *
 * Edits already running count against the limit, so a user cannot start many
 * jobs in parallel to exceed it.
 */
export async function checkUsage(userId: string, excludeProjectId?: string): Promise<UsageCheckResult> {
  const supabase = getServiceClient();

  const { data: profile } = await supabase
    .from("profiles")
    .select("tier")
    .eq("id", userId)
    .single();

  const tier = ((profile as { tier?: string } | null)?.tier ?? "free") as UserTier;
  const limits = TIER_LIMITS[tier] ?? TIER_LIMITS.free;
  const period = limits.period === "lifetime" ? "lifetime" : getCurrentPeriod();

  let inFlightQuery = supabase
    .from("projects")
    .select("id", { count: "exact", head: true })
    .eq("user_id", userId)
    .in("status", IN_FLIGHT_STATUSES);
  if (excludeProjectId) inFlightQuery = inFlightQuery.neq("id", excludeProjectId);

  const [{ data: counter }, { count: inFlight }] = await Promise.all([
    supabase
      .from("usage_counters")
      .select("edits_used")
      .eq("user_id", userId)
      .eq("period", period)
      .maybeSingle(),
    inFlightQuery,
  ]);

  const editsUsed = (counter as { edits_used: number } | null)?.edits_used ?? 0;
  const committed = editsUsed + (inFlight ?? 0);

  if (committed >= limits.edits) {
    const running = inFlight ? ` (${inFlight} still processing)` : "";
    return {
      allowed: false,
      reason: `You have used all ${limits.edits} edit${limits.edits === 1 ? "" : "s"} for your ${tier} plan${limits.period === "monthly" ? " this month" : ""}${running}. Upgrade to get more.`,
      editsUsed,
      editsLimit: limits.edits,
      tier,
    };
  }

  return { allowed: true, editsUsed, editsLimit: limits.edits, tier };
}
