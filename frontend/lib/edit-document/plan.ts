/**
 * Planner adapter (temporary: P0.6 makes the planner write documents directly).
 *
 * Until P0.6 the refine planner (lib/claude/editor.ts) still reads and answers
 * with the old segment list, whose times are seconds on the joined timeline of
 * all clips. toPlan() shows it the current version in that shape; fromPlan()
 * turns its answer back into a document. backend/editdoc.py from_plan does the
 * same for the first edit; schema/fixtures/plan.v1.json keeps the two equal.
 */

import type { EditDocument } from "../../types/edit-document";

export const FPS = 30;
const HOOK_FRAMES = 75;
const TRANSITION_FRAMES = 9;
const VERTICAL = ["tiktok", "reels", "shorts"];
const CAPTION_STYLES = ["bold_center", "minimal_bottom", "viral_highlight", "professional", "none"];
const TRANSITIONS = ["cut", "fade", "zoom", "swipe"];
const PACING = ["slow", "medium", "fast", "very_fast"];

export interface PlanSegment {
  start: number;
  end: number;
  order: number;
  reason?: string;
  speed?: number | null;
  zoom_in?: boolean;
}

/** The planner's answer (the pre-P0.5 decision shape). */
export interface Plan {
  segments: PlanSegment[];
  pacing?: string;
  transition_type?: string;
  audio_treatment?: string;
  mute_original?: boolean;
  caption_style?: string;
  caption_color?: string;
  energy_level?: number;
  hook_moment?: number;
  hook_text?: string;
  suggested_title?: string;
  rationale?: string;
  editorial_note?: string;
  energy_arc?: string;
  content_type?: string;
}

export interface PlanAsset {
  id: string;
  duration_frames: number;
  source_fps: number;
  has_audio: boolean;
}

export interface AssetWord {
  text: string;
  frame: number;
  end_frame: number;
}

/** Seconds -> nearest frame, halves up (same as editdoc.frames in the worker). */
export const frames = (seconds: number) => Math.floor(seconds * FPS + 0.5);

/** First n code points (Python slicing, and what maxLength counts). */
const cut = (s: string, n: number) => Array.from(s).slice(0, n).join("");

function clampInt(v: unknown, lo: number, hi: number, fallback: number): number {
  if (typeof v !== "number" || !Number.isFinite(v)) return fallback;
  return Math.max(lo, Math.min(hi, Math.trunc(v)));
}

function color(v: unknown): string {
  const s = String(v ?? "");
  return /^#[0-9A-Fa-f]{6}$/.test(s) ? s.toUpperCase() : "#FFFFFF";
}

function startsOf(assets: PlanAsset[]): number[] {
  const starts: number[] = [];
  let acc = 0;
  for (const a of assets) {
    starts.push(acc);
    acc += a.duration_frames;
  }
  return starts;
}

/** Index of the clip whose joined-timeline span starts at or before `frame`. */
function assetAt(starts: number[], frame: number): number {
  let i = 0;
  starts.forEach((s, k) => {
    if (s <= frame) i = k;
  });
  return i;
}

export function fromPlan(plan: Plan, assets: PlanAsset[], assetWords: AssetWord[][], platform: string): EditDocument {
  const starts = startsOf(assets);
  const transition = TRANSITIONS.includes(plan.transition_type ?? "") ? plan.transition_type! : "cut";
  const vertical = VERTICAL.includes(platform);

  const clips: Record<string, unknown>[] = [];
  const segments = [...(plan.segments ?? [])].sort((a, b) => (a.order ?? 0) - (b.order ?? 0));
  for (const seg of segments) {
    const gs = frames(Number(seg.start));
    const ge = frames(Number(seg.end));
    const i = assetAt(starts, gs);
    const a = assets[i];
    const inF = Math.max(0, gs - starts[i]);
    const outF = Math.min(ge - starts[i], a.duration_frames);
    if (outF <= inF) continue;
    const clip: Record<string, unknown> = {
      id: `c${clips.length + 1}`,
      asset_id: a.id,
      in: inF,
      out: outF,
      speed: Math.max(0.25, Math.min(4, Number(seg.speed || 1))),
      zoom: seg.zoom_in ? "ken_burns" : "none",
      crop: { mode: vertical ? "face" : "fit" },
    };
    if (clips.length) clip.transition_in = { type: transition, frames: transition === "cut" ? 0 : TRANSITION_FRAMES };
    const reason = String(seg.reason ?? "").trim();
    if (reason) clip.meta = { reason: cut(reason, 2000) };
    clips.push(clip);
  }
  if (!clips.length) {
    throw new Error("None of the chosen moments fall inside your clips.");
  }

  const used = new Set(clips.map((c) => c.asset_id));
  const words: Record<string, unknown>[] = [];
  assets.forEach((a, i) => {
    if (!used.has(a.id)) return;
    (assetWords[i] ?? []).forEach((w, n) => {
      words.push({ id: `a${i}w${n}`, text: cut(w.text, 200), asset_id: a.id, frame: w.frame, end_frame: w.end_frame });
    });
  });

  const energy = clampInt(plan.energy_level, 1, 5, 3);
  const tracks: Record<string, unknown>[] = [{ id: "main", type: "video", layout: "sequence", clips }];
  const hook = String(plan.hook_text || plan.suggested_title || "").trim();
  if (hook) {
    tracks.push({
      id: "text", type: "text", layout: "free",
      items: [{ id: "hook", kind: "hook", text: cut(hook, 200), duration: HOOK_FRAMES, start: 0 }],
    });
  }

  const notes: Record<string, unknown> = {
    pacing: PACING.includes(plan.pacing ?? "") ? plan.pacing : "medium",
    energy_level: energy,
    rationale: cut(String(plan.rationale ?? ""), 5000),
  };
  const optText = (key: string, v: unknown, limit: number) => {
    if (typeof v === "string" && v.trim()) notes[key] = cut(v.trim(), limit);
  };
  optText("editorial_note", plan.editorial_note, 2000);
  optText("energy_arc", plan.energy_arc, 2000);
  optText("suggested_title", plan.suggested_title, 300);
  optText("content_type", plan.content_type, 64);

  const music = plan.audio_treatment === "trending_sound" || plan.audio_treatment === "flicko_decides";
  return {
    schema_version: 1,
    fps: FPS,
    canvas: { width: vertical ? 1080 : 1920, height: vertical ? 1920 : 1080, platform },
    assets: assets.map((a) => ({ id: a.id, duration_frames: a.duration_frames, source_fps: a.source_fps, has_audio: a.has_audio })),
    tracks,
    captions: {
      style: CAPTION_STYLES.includes(plan.caption_style ?? "") ? plan.caption_style : "bold_center",
      color: color(plan.caption_color),
      words,
      hidden: [],
    },
    audio: {
      original: { mute: Boolean(plan.mute_original) && music, denoise: true },
      music: music ? { energy_level: energy, track: null } : null,
    },
    notes,
  } as unknown as EditDocument;
}

/* eslint-disable @typescript-eslint/no-explicit-any -- reads a validated document */
/** The current version in the planner's shape, for the refine prompt. */
export function toPlan(doc: EditDocument): Plan {
  const d = doc as any;
  const starts = startsOf(d.assets);
  const index = new Map<string, number>(d.assets.map((a: PlanAsset, i: number) => [a.id, i]));
  const clips: any[] = d.tracks[0].clips;
  const hook = d.tracks.slice(1).flatMap((t: any) => (t.type === "text" ? t.items : []))[0];
  const plan: Plan = {
    segments: clips.map((c, k) => {
      const base = starts[index.get(c.asset_id) ?? 0];
      return {
        start: (base + c.in) / FPS,
        end: (base + c.out) / FPS,
        order: k + 1,
        reason: c.meta?.reason ?? "",
        speed: c.speed,
        zoom_in: c.zoom === "ken_burns",
      };
    }),
    pacing: d.notes.pacing,
    transition_type: clips[1]?.transition_in?.type ?? "cut",
    audio_treatment: d.audio.music ? "trending_sound" : "keep_original",
    mute_original: d.audio.original.mute,
    caption_style: d.captions.style,
    caption_color: d.captions.color,
    energy_level: d.notes.energy_level,
    hook_text: hook?.text ?? "",
    rationale: d.notes.rationale,
  };
  for (const k of ["editorial_note", "energy_arc", "suggested_title", "content_type"] as const) {
    if (d.notes[k]) plan[k] = d.notes[k];
  }
  return plan;
}
/* eslint-enable @typescript-eslint/no-explicit-any */

/** On-screen length in seconds (each clip's source length / speed). */
export function outputSeconds(doc: EditDocument): number {
  const clips = (doc as unknown as { tracks: [{ clips: { in: number; out: number; speed: number }[] }] }).tracks[0].clips;
  return clips.reduce((sum, c) => sum + Math.max(1, Math.floor((c.out - c.in) / c.speed + 0.5)), 0) / FPS;
}
