import { createHmac } from "crypto";

/**
 * Server-only client for the Flicko render worker (backend/flicko_worker.py).
 *
 * Every request is signed with HMAC-SHA256 over `${timestamp}.${body}` using
 * WORKER_SHARED_SECRET, which must match the worker's own env var. No secrets
 * travel in request bodies: the worker holds its own Supabase and Anthropic keys.
 *
 * Env:
 *   WORKER_URL            worker base URL (falls back to the legacy OPENSHORTS_SERVICE_URL)
 *   WORKER_SHARED_SECRET  shared signing secret
 */

export function workerUrl(): string {
  const url = process.env.WORKER_URL ?? process.env.OPENSHORTS_SERVICE_URL;
  if (!url) throw new Error("WORKER_URL is not set");
  return url.replace(/\/+$/, "");
}

export function signWorkerRequest(secret: string, timestamp: string, body: string): string {
  return createHmac("sha256", secret).update(`${timestamp}.${body}`).digest("hex");
}

export async function callWorker(path: "/process" | "/render", payload: unknown): Promise<Response> {
  const secret = process.env.WORKER_SHARED_SECRET;
  if (!secret) throw new Error("WORKER_SHARED_SECRET is not set");

  const body = JSON.stringify(payload);
  const timestamp = Math.floor(Date.now() / 1000).toString();

  return fetch(`${workerUrl()}${path}`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Flicko-Timestamp": timestamp,
      "X-Flicko-Signature": signWorkerRequest(secret, timestamp, body),
    },
    body,
    signal: AbortSignal.timeout(15_000),
  });
}
