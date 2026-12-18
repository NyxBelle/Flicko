/**
 * Edit document validation for the frontend (roadmap P0.5).
 *
 * validate(doc) = structural check against the shared JSON Schema, then the
 * semantic rules JSON Schema cannot express. The rules mirror backend/editdoc.py;
 * both run the shared cases in schema/fixtures/edit-document.v1.json in CI.
 * Refine and adjust run this before enqueue_job, so an invalid document never
 * becomes a version.
 */

import schemaJson from "../../types/edit-document.schema.json";
import type { EditDocument } from "../../types/edit-document";
import { makeChecker } from "./schema-check";

export type ErrorCode =
  | "schema"
  | "version"
  | "in_not_before_out"
  | "out_of_range"
  | "duplicate_id"
  | "unknown_asset"
  | "unknown_id"
  | "caption_asset_unused"
  | "word_frames"
  | "main_track"
  | "text_position"
  | "transition_first"
  | "track_item_type"
  | "no_clips";

export interface DocError {
  code: ErrorCode;
  path: string;
  message: string;
}

export class InvalidDocument extends Error {
  constructor(public errors: DocError[]) {
    const first = errors[0];
    super(first ? `${first.code} at ${first.path || "/"}: ${first.message}` : "invalid document");
    this.name = "InvalidDocument";
  }
  get code(): ErrorCode {
    return this.errors[0]?.code ?? "schema";
  }
}

const structural = makeChecker(schemaJson as unknown as Record<string, never>);

/* eslint-disable @typescript-eslint/no-explicit-any -- rules run on a structurally valid document */
export function semanticErrors(doc: any): DocError[] {
  const errors: DocError[] = [];
  const err = (code: ErrorCode, path: string, message: string) => errors.push({ code, path, message });

  const assets = new Map<string, any>();
  doc.assets.forEach((a: any, i: number) => {
    if (assets.has(a.id)) err("duplicate_id", `/assets/${i}/id`, `asset ${a.id} listed twice`);
    assets.set(a.id, a);
  });

  const seen = new Map<string, string>();
  const claim = (id: string, path: string) => {
    if (seen.has(id)) err("duplicate_id", path, `id "${id}" also used at ${seen.get(id)}`);
    else seen.set(id, path);
  };

  const tracks: any[] = doc.tracks;
  const sequences = tracks.flatMap((t, i) => (t.layout === "sequence" ? [i] : []));
  if (sequences.length !== 1 || sequences[0] !== 0) {
    err("main_track", "/tracks", "tracks[0] must be the only {type: video, layout: sequence} track");
  }

  const clipIds = new Set<string>();
  const usedAssets = new Set<string>();
  tracks.forEach((t, ti) => {
    claim(t.id, `/tracks/${ti}/id`);
    if (t.layout === "sequence") {
      t.clips.forEach((c: any, ci: number) => {
        const p = `/tracks/${ti}/clips/${ci}`;
        claim(c.id, `${p}/id`);
        clipIds.add(c.id);
        const a = assets.get(c.asset_id);
        if (!a) err("unknown_asset", `${p}/asset_id`, `asset ${c.asset_id} is not in assets`);
        else usedAssets.add(c.asset_id);
        if (c.in >= c.out) err("in_not_before_out", p, `in ${c.in} must be before out ${c.out}`);
        else if (a && c.out > a.duration_frames) {
          err("out_of_range", `${p}/out`, `out ${c.out} is past the asset's ${a.duration_frames} frames`);
        }
        if (ti === 0 && ci === 0 && "transition_in" in c) {
          err("transition_first", `${p}/transition_in`, "the first clip has no transition in");
        }
      });
    } else {
      t.items.forEach((item: any, ii: number) => {
        const p = `/tracks/${ti}/items/${ii}`;
        claim(item.id, `${p}/id`);
        const isText = "kind" in item;
        if ((t.type === "text" && !isText) || ((t.type === "music" || t.type === "sfx") && isText) || t.type === "video") {
          err("track_item_type", p, `a ${t.type} track cannot hold this item`);
        }
        if (!isText && item.in >= item.out) err("in_not_before_out", p, `in ${item.in} must be before out ${item.out}`);
      });
    }
  });

  tracks.forEach((t, ti) => {
    if (t.layout !== "free") return;
    t.items.forEach((item: any, ii: number) => {
      if (!("kind" in item)) return;
      const p = `/tracks/${ti}/items/${ii}`;
      if (("start" in item) === ("anchor" in item)) err("text_position", p, "give exactly one of start or anchor");
      if ("anchor" in item && !clipIds.has(item.anchor.clip_id)) {
        err("unknown_id", `${p}/anchor/clip_id`, `no clip "${item.anchor.clip_id}"`);
      }
    });
  });

  const wordIds = new Set<string>();
  doc.captions.words.forEach((w: any, wi: number) => {
    const p = `/captions/words/${wi}`;
    claim(w.id, `${p}/id`);
    wordIds.add(w.id);
    const a = assets.get(w.asset_id);
    if (!a) err("unknown_asset", `${p}/asset_id`, `asset ${w.asset_id} is not in assets`);
    else if (!usedAssets.has(w.asset_id)) err("caption_asset_unused", `${p}/asset_id`, "no clip uses this word's asset");
    if (w.end_frame < w.frame) err("word_frames", p, "end_frame is before frame");
    else if (a && w.end_frame > a.duration_frames) {
      err("out_of_range", p, `word runs past the asset's ${a.duration_frames} frames`);
    }
  });
  (doc.captions.hidden ?? []).forEach((h: string, hi: number) => {
    if (!wordIds.has(h)) err("unknown_id", `/captions/hidden/${hi}`, `no caption word "${h}"`);
  });
  return errors;
}
/* eslint-enable @typescript-eslint/no-explicit-any */

/** Structural errors first; semantic rules run only on a structurally valid document. */
export function validate(doc: unknown): DocError[] {
  const s = structural(doc);
  return s.length ? s : semanticErrors(doc);
}

export function check(doc: unknown): EditDocument {
  const errors = validate(doc);
  if (errors.length) throw new InvalidDocument(errors);
  return doc as EditDocument;
}
