/**
 * Runs the shared edit document fixtures through the frontend validator and
 * planner adapter. CI: `npx --yes tsx@4 scripts/test-edit-document.ts` from frontend/.
 * The worker runs the same files in backend/tests/test_editdoc.py.
 */

import { readFileSync } from "node:fs";
import { join } from "node:path";
import { validate } from "../lib/edit-document/validate";
import { upgrade } from "../lib/edit-document/upgrade";
import { fromPlan, toPlan, type Plan } from "../lib/edit-document/plan";
import type { EditDocument } from "../types/edit-document";

// eslint-disable-next-line @typescript-eslint/no-explicit-any
type Any = any;

const root = join(__dirname, "..", "..", "schema");
const read = (p: string) => JSON.parse(readFileSync(join(root, p), "utf8"));

function canon(v: unknown): string {
  if (Array.isArray(v)) return `[${v.map(canon).join(",")}]`;
  if (v && typeof v === "object") {
    return `{${Object.keys(v as object).sort().map((k) => `${JSON.stringify(k)}:${canon((v as Any)[k])}`).join(",")}}`;
  }
  return JSON.stringify(v);
}

function applyPatch(base: unknown, patch: Any[]): Any {
  const doc = structuredClone(base) as Any;
  for (const op of patch) {
    const parts = op.path.split("/").slice(1).map((p: string) => p.replace(/~1/g, "/").replace(/~0/g, "~"));
    const last = parts.pop();
    let parent = doc;
    for (const p of parts) parent = parent[p];
    if (op.op === "move_first_to_end") {
      const arr = parent[last];
      arr.push(arr.shift());
    } else if (op.op === "remove") {
      if (Array.isArray(parent)) parent.splice(Number(last), 1);
      else delete parent[last];
    } else if (op.op === "add" && Array.isArray(parent)) {
      if (last === "-") parent.push(op.value);
      else parent.splice(Number(last), 0, op.value);
    } else if (op.op === "add" || op.op === "replace") {
      parent[last] = op.value;
    } else {
      throw new Error(`unknown patch op ${op.op}`);
    }
  }
  return doc;
}

let failures = 0;
let passed = 0;
function test(name: string, fn: () => void) {
  try {
    fn();
    passed++;
  } catch (e) {
    failures++;
    console.error(`FAIL ${name}\n  ${(e as Error).message}`);
  }
}
function assert(cond: unknown, msg: string) {
  if (!cond) throw new Error(msg);
}

const fx = read("fixtures/edit-document.v1.json");

for (const c of fx.valid) {
  test(`valid: ${c.name}`, () => {
    const errors = validate(applyPatch(fx.base, c.patch));
    assert(errors.length === 0, JSON.stringify(errors));
  });
}
for (const c of fx.invalid) {
  test(`invalid: ${c.name}`, () => {
    const codes = validate(applyPatch(fx.base, c.patch)).map((e) => e.code);
    assert(codes.includes(c.code), `expected ${c.code}, got ${JSON.stringify(codes)}`);
  });
}
for (const c of fx.upgrade) {
  test(`upgrade: ${c.name}`, () => {
    const doc = applyPatch(fx.base, c.patch);
    if (c.code) {
      let code: string | undefined;
      try {
        upgrade(doc);
      } catch (e) {
        code = (e as Any).code;
      }
      assert(code === c.code, `expected ${c.code}, got ${code}`);
    } else {
      const out = upgrade(doc);
      assert(canon(out) === canon(doc), "changed a current document");
      assert(out !== doc, "returned the input object");
    }
  });
}

const plans = read("fixtures/plan.v1.json");
for (const c of plans.cases) {
  test(`fromPlan: ${c.name}`, () => {
    const doc = fromPlan(c.plan as Plan, c.assets, c.asset_words, c.platform);
    assert(canon(doc) === canon(c.expected), `got ${canon(doc)}`);
    const errors = validate(doc);
    assert(errors.length === 0, JSON.stringify(errors));
  });
  test(`toPlan round trip: ${c.name}`, () => {
    const back = fromPlan(toPlan(c.expected as EditDocument), c.assets, c.asset_words, c.platform);
    assert(canon(back) === canon(c.expected), `got ${canon(back)}`);
  });
}

console.log(`${passed} passed, ${failures} failed`);
if (failures) process.exit(1);
