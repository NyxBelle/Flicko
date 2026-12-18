"use client";

import Link from "next/link";
import { Suspense, useState, useEffect } from "react";
import { createClient } from "@/lib/supabase/client";
import { Plus, Play } from "lucide-react";
import type { Project, Profile, CreatorPattern } from "@/types";
import { formatRelativeTime } from "@/lib/utils";
import { TIER_LIMITS } from "@/types";
import PaymentSuccessToast from "@/components/dashboard/PaymentSuccessToast";

/* ── Status config ──────────────────────────────────────────── */
const STATUS_STYLE: Record<string, { label: string; bg: string; color: string; border: string; blink?: boolean }> = {
  draft:        { label: "Draft",     bg: "var(--paper-2)", color: "var(--muted)",   border: "var(--line)" },
  transcribing: { label: "Rendering", bg: "#fbf2d6",        color: "#8a6d10",        border: "#e8d88a", blink: true },
  analyzing:    { label: "Rendering", bg: "#fbf2d6",        color: "#8a6d10",        border: "#e8d88a", blink: true },
  deciding:     { label: "Rendering", bg: "#fbf2d6",        color: "#8a6d10",        border: "#e8d88a", blink: true },
  editing:      { label: "Rendering", bg: "#fbf2d6",        color: "#8a6d10",        border: "#e8d88a", blink: true },
  rendering:    { label: "Rendering", bg: "#fbf2d6",        color: "#8a6d10",        border: "#e8d88a", blink: true },
  done:         { label: "Ready",     bg: "var(--accent-soft)", color: "var(--accent-ink)", border: "color-mix(in oklab,var(--accent),#fff 60%)" },
  failed:       { label: "Failed",    bg: "#fce8e8",        color: "#c0392b",        border: "#f5c6c6" },
};

type FilterTab = "All" | "Ready" | "Rendering" | "Drafts";

function EditCard({ project }: { project: Project }) {
  const cfg = STATUS_STYLE[project.status] ?? STATUS_STYLE.draft;
  const isRendering = cfg.blink;
  const isDone = project.status === "done";

  return (
    <Link
      href={`/project/${project.id}`}
      style={{
        display: "block", textDecoration: "none",
        background: "var(--card)", border: "1px solid var(--line)",
        borderRadius: 16, overflow: "hidden",
        transition: "transform 0.18s cubic-bezier(.2,.7,.2,1), box-shadow 0.18s",
      }}
      onMouseEnter={(e) => {
        (e.currentTarget as HTMLElement).style.transform = "translateY(-3px)";
        (e.currentTarget as HTMLElement).style.boxShadow = "0 12px 32px -12px rgba(20,19,15,0.14)";
      }}
      onMouseLeave={(e) => {
        (e.currentTarget as HTMLElement).style.transform = "";
        (e.currentTarget as HTMLElement).style.boxShadow = "";
      }}
    >
      {/* Thumbnail */}
      <div style={{ aspectRatio: "16/10", background: "var(--noir)", position: "relative" }}>
        <div className="ph-dark" style={{ position: "absolute", inset: 0 }}>
          9:16 CUT
        </div>
        {/* Status badge */}
        <span style={{
          position: "absolute", top: 10, left: 10,
          background: cfg.bg, color: cfg.color, border: `1px solid ${cfg.border}`,
          borderRadius: 999, padding: "4px 10px",
          fontFamily: "var(--font-mono)", fontSize: 10, letterSpacing: "0.1em",
          textTransform: "uppercase", display: "inline-flex", alignItems: "center", gap: 5,
        }}>
          {isRendering && <span className="live-dot" style={{ width: 5, height: 5, borderRadius: "50%", background: "#8a6d10", flexShrink: 0 }} />}
          {cfg.label}
        </span>
        {/* Play button (done) */}
        {isDone && (
          <div style={{
            position: "absolute", inset: 0, display: "flex", alignItems: "center", justifyContent: "center",
          }}>
            <div style={{
              width: 44, height: 44, borderRadius: "50%",
              background: "rgba(247,245,239,0.9)", backdropFilter: "blur(6px)",
              display: "flex", alignItems: "center", justifyContent: "center",
            }}>
              <Play size={18} fill="var(--ink)" color="var(--ink)" />
            </div>
          </div>
        )}
      </div>

      {/* Body */}
      <div style={{ padding: "14px 16px" }}>
        <p style={{ fontSize: 15, fontWeight: 600, color: "var(--ink)", marginBottom: 4, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
          {project.title}
        </p>
        <p style={{ fontSize: 12.5, color: "var(--muted)", fontFamily: "var(--font-mono)", letterSpacing: "0.04em" }}>
          {project.target_platform} · {formatRelativeTime(project.created_at)}
        </p>
      </div>
    </Link>
  );
}

function StatsStrip({ editsThisMonth, editsLeft, tier }: { editsThisMonth: number; editsLeft: number; tier: string }) {
  const stats = [
    { value: String(editsThisMonth), label: "Edits this month" },
    { value: "—",      label: "Total views"        },
    { value: "—",      label: "Avg footage→post"   },
    { value: `${editsLeft} left · ${tier}`, label: "Remaining" },
  ];

  return (
    <div className="app-stats-strip" style={{
      border: "1px solid var(--line)", borderRadius: 16,
      display: "grid", gridTemplateColumns: "repeat(4,1fr)",
      overflow: "hidden", marginBottom: 20,
    }}>
      {stats.map((s, i) => (
        <div key={s.label} style={{
          padding: "22px 24px",
          borderLeft: i > 0 ? "1px solid var(--line)" : undefined,
        }}>
          <p style={{ fontFamily: "var(--font-serif)", fontSize: 38, color: "var(--ink)", lineHeight: 1, marginBottom: 6 }}>
            {s.value}
          </p>
          <p style={{ fontFamily: "var(--font-mono)", fontSize: 10.5, letterSpacing: "0.14em", textTransform: "uppercase", color: "var(--muted)" }}>
            {s.label}
          </p>
        </div>
      ))}
    </div>
  );
}

function LearningCard({ patterns }: { patterns: CreatorPattern[] }) {
  if (patterns.length === 0) return null;

  const categoryIcon: Record<string, string> = {
    hook_style: "⚡", pacing: "⏱", length: "📏", tone: "🎭",
    platform: "📱", audio: "🎵", caption: "💬",
  };

  return (
    <div style={{
      border: "1px solid var(--line)",
      borderRadius: 16,
      overflow: "hidden",
      marginBottom: 20,
    }}>
      <div style={{
        padding: "16px 22px",
        borderBottom: "1px solid var(--line)",
        background: "var(--paper-2)",
        display: "flex",
        alignItems: "center",
        gap: 10,
      }}>
        <div style={{
          width: 30, height: 30, borderRadius: 8,
          background: "var(--accent)", color: "#fff",
          display: "grid", placeItems: "center", fontSize: 14, flexShrink: 0,
        }}>
          ✦
        </div>
        <div>
          <div style={{ fontSize: 14.5, fontWeight: 600, color: "var(--ink)" }}>Flicko is learning your style</div>
          <div style={{ fontSize: 12, color: "var(--faint)", fontFamily: "var(--font-mono), monospace", letterSpacing: "0.05em" }}>
            Based on {patterns[0]?.based_on_clips_count ?? "your"} clips with performance data
          </div>
        </div>
      </div>
      <div style={{ padding: "14px 22px", display: "flex", flexDirection: "column", gap: 10 }}>
        {patterns.map((p) => (
          <div key={p.id} style={{ display: "flex", alignItems: "flex-start", gap: 10 }}>
            <span style={{ fontSize: 15, flexShrink: 0, marginTop: 1 }}>
              {categoryIcon[p.pattern_category] ?? "◆"}
            </span>
            <p style={{ margin: 0, fontSize: 14, color: "var(--ink-soft)", lineHeight: 1.5 }}>
              {p.pattern_text}
            </p>
            {p.confidence >= 0.75 && (
              <span style={{
                marginLeft: "auto", flexShrink: 0,
                fontFamily: "var(--font-mono), monospace",
                fontSize: 9.5, letterSpacing: "0.1em",
                color: "var(--accent-ink)", textTransform: "uppercase",
              }}>
                strong
              </span>
            )}
          </div>
        ))}
      </div>
    </div>
  );
}

export default function DashboardPage() {
  const [projects, setProjects] = useState<Project[] | null>(null);
  const [profile, setProfile] = useState<Profile | null>(null);
  const [patterns, setPatterns] = useState<CreatorPattern[]>([]);
  const [editsUsed, setEditsUsed] = useState(0);
  const [filter, setFilter] = useState<FilterTab>("All");

  useEffect(() => {

    const load = async () => {
      const supabase = createClient();
      const { data: { user } } = await supabase.auth.getUser();
      if (!user) return;

      const [{ data: proj }, { data: prof }, { data: pats }] = await Promise.all([
        supabase.from("projects").select("*").eq("user_id", user.id).order("created_at", { ascending: false }).limit(20),
        supabase.from("profiles").select("*").eq("id", user.id).single(),
        supabase.from("creator_patterns").select("*").eq("user_id", user.id).order("confidence", { ascending: false }).limit(4),
      ]);

      setProjects(proj as Project[] | null);
      setProfile(prof as Profile | null);
      setPatterns((pats as CreatorPattern[] | null) ?? []);

      const tier = (prof as Profile | null)?.tier ?? "free";
      const limits = TIER_LIMITS[tier];
      const period = limits.period === "lifetime" ? "lifetime" : new Date().toISOString().slice(0, 7);
      const { data: usage } = await supabase
        .from("usage_counters").select("edits_used")
        .eq("user_id", user.id).eq("period", period).maybeSingle();
      setEditsUsed((usage as { edits_used: number } | null)?.edits_used ?? 0);
    };
    load();
  }, []);

  const tier = profile?.tier ?? "free";
  const limits = TIER_LIMITS[tier];
  const editsLeft = Math.max(0, limits.edits - editsUsed);

  const firstName = profile?.full_name?.split(" ")[0] ?? "there";
  const now = new Date();
  const dateStr = now.toLocaleDateString("en-US", { weekday: "long", day: "numeric", month: "long" });
  const hour = now.getHours();
  const greeting = hour < 12 ? "Good morning" : hour < 18 ? "Good afternoon" : "Good evening";

  const FILTER_TABS: FilterTab[] = ["All", "Ready", "Rendering", "Drafts"];
  const filtered = (projects ?? []).filter((p) => {
    if (filter === "All") return true;
    if (filter === "Ready") return p.status === "done";
    if (filter === "Rendering") return ["queued","transcribing","analyzing","deciding","editing","rendering"].includes(p.status);
    if (filter === "Drafts") return p.status === "draft";
    return true;
  });

  return (
    <div style={{ maxWidth: 1200, margin: "0 auto", padding: "40px var(--gutter)" }}>
      <Suspense fallback={null}>
        <PaymentSuccessToast />
      </Suspense>

      {/* Header */}
      <div style={{ display: "flex", alignItems: "flex-start", justifyContent: "space-between", marginBottom: 32, gap: 16, flexWrap: "wrap" }}>
        <div>
          <p className="eyebrow" style={{ marginBottom: 10 }}>{dateStr}</p>
          {/* Server and browser clocks can differ by time zone; the browser's greeting wins. */}
          <h1 className="display" style={{ fontSize: "clamp(32px,5vw,54px)", color: "var(--ink)" }} suppressHydrationWarning>
            {greeting},{" "}
            <em className="serif-i" style={{ color: "var(--accent)" }}>{firstName}.</em>
          </h1>
        </div>
        <Link
          href="/editor"
          className="btn btn-accent"
          style={{ flexShrink: 0, marginTop: 8 }}
        >
          <Plus size={15} />
          New edit
        </Link>
      </div>

      {/* Stats strip */}
      <StatsStrip editsThisMonth={editsUsed} editsLeft={editsLeft} tier={tier} />

      {/* Learning card — only shown when patterns exist */}
      <LearningCard patterns={patterns} />

      {/* New-edit noir banner */}
      <Link
        href="/editor"
        style={{
          display: "flex", alignItems: "center", justifyContent: "space-between",
          background: "var(--noir)", borderRadius: 18, padding: "28px 32px",
          marginBottom: 40, textDecoration: "none", position: "relative", overflow: "hidden",
          cursor: "pointer",
          transition: "transform 0.2s cubic-bezier(.2,.7,.2,1), box-shadow 0.2s",
        }}
        onMouseEnter={(e) => {
          (e.currentTarget as HTMLElement).style.transform = "translateY(-2px)";
          (e.currentTarget as HTMLElement).style.boxShadow = "0 16px 48px -16px rgba(0,0,0,0.5)";
        }}
        onMouseLeave={(e) => {
          (e.currentTarget as HTMLElement).style.transform = "";
          (e.currentTarget as HTMLElement).style.boxShadow = "";
        }}
      >
        <div className="grain" style={{ position: "absolute", inset: 0, pointerEvents: "none" }} />
        <p style={{
          fontFamily: "var(--font-serif)", fontSize: "clamp(18px,2.5vw,26px)",
          color: "var(--noir-text)", position: "relative", zIndex: 1,
          letterSpacing: "-0.01em",
        }}>
          Got footage? <em style={{ color: "var(--accent)" }}>Hand it over.</em>
        </p>
        <div style={{
          width: 54, height: 54, borderRadius: "50%",
          background: "var(--accent)", display: "flex", alignItems: "center", justifyContent: "center",
          flexShrink: 0, position: "relative", zIndex: 1,
        }}>
          <svg width={22} height={22} viewBox="0 0 24 24" fill="none" stroke="#fff" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round">
            <path d="M5 12h14M13 6l6 6-6 6" />
          </svg>
        </div>
      </Link>

      {/* Edits library */}
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", marginBottom: 20, flexWrap: "wrap", gap: 12 }}>
        <h2 className="serif" style={{ fontSize: 22, color: "var(--ink)" }}>Your edits</h2>

        {/* Filter pills */}
        <div className="app-filter-pills" style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
          {FILTER_TABS.map((tab) => (
            <button
              key={tab}
              onClick={() => setFilter(tab)}
              style={{
                padding: "7px 15px", borderRadius: 999,
                border: "1px solid",
                borderColor: filter === tab ? "var(--ink)" : "var(--line-2)",
                background: filter === tab ? "var(--ink)" : "transparent",
                color: filter === tab ? "var(--paper)" : "var(--muted)",
                fontSize: 13, fontWeight: filter === tab ? 600 : 400,
                cursor: "pointer", transition: "all 0.15s",
              }}
            >
              {tab}
            </button>
          ))}
        </div>
      </div>

      {projects === null ? (
        /* Loading skeleton */
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill,minmax(240px,1fr))", gap: 20 }}>
          {[...Array(4)].map((_, i) => (
            <div key={i} style={{ borderRadius: 16, overflow: "hidden", border: "1px solid var(--line)" }}>
              <div className="skeleton" style={{ aspectRatio: "16/10" }} />
              <div style={{ padding: "14px 16px", display: "flex", flexDirection: "column", gap: 8 }}>
                <div className="skeleton" style={{ height: 16, width: "70%" }} />
                <div className="skeleton" style={{ height: 12, width: "45%" }} />
              </div>
            </div>
          ))}
        </div>
      ) : filtered.length === 0 ? (
        <div style={{
          textAlign: "center", padding: "64px 24px",
          border: "1px dashed var(--line-2)", borderRadius: 20,
        }}>
          <p style={{ fontSize: 16, color: "var(--muted)", marginBottom: 8 }}>
            {filter === "All" ? "No projects yet." : `No ${filter.toLowerCase()} projects.`}
          </p>
          {filter === "All" && (
            <Link href="/editor" className="btn btn-accent btn-sm" style={{ marginTop: 16, display: "inline-flex" }}>
              <Plus size={14} /> Create your first edit
            </Link>
          )}
        </div>
      ) : (
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill,minmax(240px,1fr))", gap: 20 }}>
          {filtered.map((project, i) => (
            <div key={project.id} className="rise" style={{ animationDelay: `${Math.min(i * 0.055, 0.33)}s` }}>
              <EditCard project={project} />
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
