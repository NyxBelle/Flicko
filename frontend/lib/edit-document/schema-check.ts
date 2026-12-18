/**
 * Structural check against schema/edit-document.v1.json (copied to
 * types/edit-document.schema.json; CI fails if the copy differs).
 *
 * A small interpreter for exactly the JSON Schema keywords that schema uses, so
 * the frontend needs no new dependency. Any other keyword throws when the schema
 * is loaded: a keyword added to the schema can never be skipped silently. The
 * shared fixtures (schema/fixtures/edit-document.v1.json) run through this and
 * through the worker's Pydantic models in CI.
 */

type Json = null | boolean | number | string | Json[] | { [k: string]: Json };
type Schema = { [k: string]: Json };

export interface SchemaError {
  code: "schema";
  path: string;
  message: string;
}

const CHECKED = new Set([
  "$ref", "type", "const", "enum", "properties", "required", "additionalProperties",
  "items", "minItems", "minimum", "maximum", "minLength", "maxLength", "pattern", "oneOf",
]);
const IGNORED = new Set(["$schema", "$id", "$defs", "title", "description"]);

function assertKnownKeywords(node: Json, where: string): void {
  if (Array.isArray(node)) {
    node.forEach((n, i) => assertKnownKeywords(n, `${where}/${i}`));
    return;
  }
  if (node === null || typeof node !== "object") return;
  for (const [k, v] of Object.entries(node)) {
    if (!CHECKED.has(k) && !IGNORED.has(k)) throw new Error(`schema-check: unsupported keyword "${k}" at ${where}`);
    if (k === "properties" || k === "$defs") {
      for (const [name, sub] of Object.entries(v as Schema)) assertKnownKeywords(sub, `${where}/${k}/${name}`);
    } else if (k === "items" || k === "oneOf" || k === "additionalProperties") {
      assertKnownKeywords(v, `${where}/${k}`);
    }
  }
}

function typeOk(t: string, v: unknown): boolean {
  switch (t) {
    case "object": return v !== null && typeof v === "object" && !Array.isArray(v);
    case "array": return Array.isArray(v);
    case "string": return typeof v === "string";
    case "integer": return typeof v === "number" && Number.isInteger(v);
    case "number": return typeof v === "number" && Number.isFinite(v);
    case "boolean": return typeof v === "boolean";
    case "null": return v === null;
    default: throw new Error(`schema-check: unknown type ${t}`);
  }
}

function sameJson(a: unknown, b: unknown): boolean {
  return JSON.stringify(a) === JSON.stringify(b);
}

export function makeChecker(root: Schema) {
  assertKnownKeywords(root, "#");
  const patterns = new Map<string, RegExp>();
  // Unicode mode, as JSON Schema patterns are ECMA-262 regexes.
  const re = (p: string) => patterns.get(p) ?? patterns.set(p, new RegExp(p, "u")).get(p)!;

  function resolve(ref: string): Schema {
    const m = /^#\/\$defs\/([A-Za-z0-9_]+)$/.exec(ref);
    const defs = root.$defs as Record<string, Schema> | undefined;
    if (!m || !defs?.[m[1]]) throw new Error(`schema-check: cannot resolve ${ref}`);
    return defs[m[1]];
  }

  function check(s: Schema, v: unknown, path: string, out: SchemaError[]): void {
    const err = (message: string) => out.push({ code: "schema", path: path || "/", message });

    if (typeof s.$ref === "string") {
      check(resolve(s.$ref), v, path, out);
      // A $ref with sibling keywords (only description here) needs nothing more.
    }
    if ("const" in s && !sameJson(s.const, v)) err(`must be ${JSON.stringify(s.const)}`);
    if (Array.isArray(s.enum) && !s.enum.some((e) => sameJson(e, v))) err(`must be one of ${s.enum.join(", ")}`);
    if (s.type !== undefined) {
      const types = Array.isArray(s.type) ? (s.type as string[]) : [s.type as string];
      if (!types.some((t) => typeOk(t, v))) {
        err(`must be ${types.join(" or ")}`);
        return;
      }
    }
    if (Array.isArray(s.oneOf)) {
      const matches = (s.oneOf as Schema[]).filter((sub) => {
        const tmp: SchemaError[] = [];
        check(sub, v, path, tmp);
        return tmp.length === 0;
      }).length;
      if (matches !== 1) err(matches === 0 ? "matches none of the allowed shapes" : "matches more than one allowed shape");
    }
    if (typeof v === "number") {
      if (typeof s.minimum === "number" && v < s.minimum) err(`must be at least ${s.minimum}`);
      if (typeof s.maximum === "number" && v > s.maximum) err(`must be at most ${s.maximum}`);
    }
    if (typeof v === "string") {
      const len = [...v].length;
      if (typeof s.minLength === "number" && len < s.minLength) err(`must have at least ${s.minLength} characters`);
      if (typeof s.maxLength === "number" && len > s.maxLength) err(`must have at most ${s.maxLength} characters`);
      if (typeof s.pattern === "string" && !re(s.pattern).test(v)) err(`must match ${s.pattern}`);
    }
    if (Array.isArray(v)) {
      if (typeof s.minItems === "number" && v.length < s.minItems) err(`must have at least ${s.minItems} items`);
      if (s.items && typeof s.items === "object") {
        v.forEach((item, i) => check(s.items as Schema, item, `${path}/${i}`, out));
      }
    }
    if (v !== null && typeof v === "object" && !Array.isArray(v)) {
      const obj = v as Record<string, unknown>;
      const props = (s.properties ?? {}) as Record<string, Schema>;
      for (const r of (s.required ?? []) as string[]) {
        if (!(r in obj)) out.push({ code: "schema", path: `${path}/${r}`, message: "is required" });
      }
      for (const [k, val] of Object.entries(obj)) {
        if (props[k]) check(props[k], val, `${path}/${k}`, out);
        else if (s.additionalProperties === false) out.push({ code: "schema", path: `${path}/${k}`, message: "is not allowed" });
      }
    }
  }

  return (value: unknown): SchemaError[] => {
    const out: SchemaError[] = [];
    check(root, value, "", out);
    return out;
  };
}
