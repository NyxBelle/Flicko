export { validate, check, semanticErrors, InvalidDocument } from "./validate";
export type { DocError, ErrorCode } from "./validate";
export { upgrade, CURRENT_VERSION } from "./upgrade";
export { fromPlan, toPlan, outputSeconds, frames, FPS } from "./plan";
export type { Plan, PlanSegment, PlanAsset, AssetWord } from "./plan";

import { check } from "./validate";
import { upgrade } from "./upgrade";
import type { EditDocument } from "../../types/edit-document";

/** Upgrade then validate a stored document. */
export function load(doc: unknown): EditDocument {
  return check(upgrade(doc));
}
