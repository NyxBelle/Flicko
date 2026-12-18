/**
 * Bring a stored edit document to the current schema_version (roadmap P0.5).
 * Mirrors upgrade() in backend/editdoc.py; the "upgrade" cases in
 * schema/fixtures/edit-document.v1.json run through both in CI.
 *
 * UPGRADES[n] turns a version-n document into version n + 1. It is empty while
 * v1 is the only version; a v2 schema adds UPGRADES[1] and bumps CURRENT_VERSION.
 */

import { InvalidDocument } from "./validate";

export const CURRENT_VERSION = 1;

type Doc = Record<string, unknown> & { schema_version: number };

export const UPGRADES: Record<number, (doc: Doc) => Doc> = {};

export function upgrade(doc: unknown): Doc {
  const v = doc !== null && typeof doc === "object" ? (doc as Record<string, unknown>).schema_version : undefined;
  if (typeof v !== "number" || !Number.isInteger(v) || v < 1 || v > CURRENT_VERSION) {
    throw new InvalidDocument([
      { code: "version", path: "/schema_version", message: `unsupported schema_version ${JSON.stringify(v)}` },
    ]);
  }
  let out = structuredClone(doc) as Doc;
  while (out.schema_version < CURRENT_VERSION) {
    const step = UPGRADES[out.schema_version];
    if (!step) throw new Error(`no upgrade from schema_version ${out.schema_version}`);
    out = step(out);
  }
  return out;
}
