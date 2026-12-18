# Flicko

AI video editor for short-form creators. A user uploads one or more clips, describes the content and the outcome they want, and picks a platform (TikTok, Reels, Shorts, LinkedIn, YouTube). Claude decides the edit (segments, order, speed, zoom, captions, music, hook text). A worker cuts, reframes and renders the video and stores the result in Supabase. Users can then refine the edit in plain English or adjust individual settings.

`frontend/CLAUDE.md` imports `frontend/AGENTS.md`: the frontend runs **Next.js 16**, which has breaking changes. Read `frontend/node_modules/next/dist/docs/` before writing Next.js code.

## Architecture: what is actually live

The repo holds **two backends**. Only one of them is used by the current app.

```
Browser ──► Next.js frontend (frontend/, Railway or Vercel)
              │  Supabase Auth, Postgres, Storage (videos / renders / voice-samples / music)
              │  API routes in app/api/*: auth, usage limits, billing, refinement via Claude
              ▼
            flicko_worker.py (backend/, Railway, Dockerfile.worker)
              FastAPI: /health (public), /internal/queue (signed); jobs come from public.jobs
              jobqueue.Runner claims a job → ingest (stored mezzanines) → faster-whisper → Claude → FFmpeg cuts + OpenCV face reframing
              → Remotion render (FFmpeg concat fallback) → music mix → watermark
              → upload to Supabase "renders" → finish_job RPC (project done, quota charged once)
```

**Request flow for a new edit**
1. `app/(authenticated)/editor/page.tsx` creates a `projects` row and uploads the clips straight to the Supabase `videos` bucket, with real upload progress.
2. `POST /api/projects/process` checks the rate limit (Upstash), loads creator patterns and calls the `enqueue_job` RPC (`lib/jobs.ts`). That one transaction checks the tier quota (completed + in-flight edits), the 3-active-jobs cap, inserts a `jobs` row and sets the project to `queued`.
3. A worker claims the job (`claim_job`, `FOR UPDATE SKIP LOCKED`), renews a 120 s lease every 30 s, and writes each status through the fenced `job_write` RPC: `queued → transcribing → analyzing → deciding → editing → rendering → done | failed`. Transient errors retry after 30 s and 2 min (3 attempts); a retry resumes after the last finished stage (`jobs.stage`). Clip problems fail at once.
4. The client polls `projects` (`app/(authenticated)/project/[id]/page.tsx`, `/api/projects/poll`) and plays the result from `renders`.

**After the first render**
- **Every edit is an immutable edit document** (`schema/edit-document.v1.json`, integer frames at 30 fps, clips reference `media_assets` ids) stored as a row of `edit_versions`; `projects.head_version_id` points at the current one. The process job saves version 1 (`create_version`). `edit_renders` records each render with what the worker resolved (music track, face positions), so a version always renders the same. Validators: `backend/editdoc.py` (Pydantic, `edit_document.py` is generated) and `frontend/lib/edit-document/` (hand-written schema checker), both run over `schema/fixtures/` in CI. `upgrade()` is keyed on `schema_version`. `backend/doc_compile.py` turns a document into cuts, captions and Remotion props.
- `POST /api/projects/refine` takes plain-English feedback. Claude runs **in the frontend** here (`lib/claude/editor.ts`, `makeEditDecision`; moves into the worker as a `plan` job in P0.6). Claude still answers in the old segment shape, so `toPlan` / `fromPlan` adapt in and out of the document (planner adapter, until P0.6). The route validates the new document and calls `enqueue_job` with `p_version`, which saves the version, moves the head and queues its render in one transaction; a stale base version is refused (409).
- `POST /api/projects/adjust` changes caption style or sound on the head document and saves a version the same way. `POST /api/projects/restore` moves the head back to any version (`restore_version`): its stored render plays at once, or a render is queued. `projects.edit_decisions` and `refinement_history` are no longer written (dropped in P0.8). A project has at most one running and one queued job: a new render request replaces the queued one while the running one finishes.
- `POST /api/projects/performance` records clip stats in `clip_performance`. `lib/claude/patterns.ts` (Haiku) distils them into `creator_patterns`, and those feed back into later edit prompts.

**Claude models in use:** `claude-opus-4-7` for edit decisions (`flicko_worker.py` and `lib/claude/editor.ts`) and `claude-haiku-4-5-20251001` for creator patterns. The editor system prompt is **duplicated** in `flicko_worker.py` (`_EDITOR_SYSTEM_PROMPT`, `_PRESET_PROMPTS`) and `frontend/lib/claude/editor.ts`. Change both together.

**Tiers** (`frontend/types/index.ts`, `TIER_LIMITS`): free gets 2 edits for life and a `flicko.app` watermark; starter gets 10 a month; pro gets 50 a month plus voice cloning. Payments go through Paystack (NGN) and Flutterwave. Their webhooks set `profiles.tier` and `subscriptions`.

## Folders

| Path | What it is |
|---|---|
| `frontend/` | Next.js 16 / React 19 / Tailwind 4 app. It holds the UI and every server-side API route. Its Dockerfile builds a standalone server, and `railway.toml` deploys it. |
| `frontend/app/(auth)/` | Supabase login and signup pages (current). |
| `frontend/app/auth/` | **Legacy** login and signup pages that call the old FastAPI backend through `lib/api.ts` (`NEXT_PUBLIC_API_URL`, JWT in localStorage). |
| `frontend/app/(authenticated)/` | Dashboard, editor (upload), `project/[id]` (status + result), pricing, settings, voice. |
| `frontend/app/api/` | Route handlers: `projects/{process,refine,adjust,poll,performance}`, `billing/{paystack,flutterwave}`, `webhooks/{paystack,flutterwave,voice}`, `voice/upload`, `music/search`, `auth/callback`. |
| `frontend/components/editor/` | Upload zone, processing status, editing view, `ResultView` (player, refine and adjust controls), `VPreview`. |
| `frontend/lib/` | Supabase clients (`supabase/`), Claude (`claude/editor.ts`, `claude/patterns.ts`), payments, Jamendo music, Upstash rate limit, `jobs.ts` (enqueue_job RPC). |
| `frontend/supabase/migrations/` + `frontend/lib/supabase/schema.sql` | Two copies of the same schema: `profiles`, `subscriptions`, `projects`, `voice_clones`, `usage_counters`, `clip_performance`, `creator_patterns`, plus RLS. Storage buckets are commented out and must be created by hand. The `music` bucket the worker reads isn't in either file. |
| `backend/flicko_worker.py` | **The live worker.** One self-contained FastAPI file. Deployed from `Dockerfile.worker` (Python 3.11, ffmpeg, Chromium, Node 20, Mesa/Vulkan for Remotion's `--gl=swangle`) through `backend/railway.toml`. Dependencies are in `requirements.worker.txt`. |
| `backend/ingest.py` | Upload normalisation, imported by the worker and copied into the worker image. Every clip becomes a "mezzanine" (H.264/AAC, constant 30 fps, rotation applied, long side ≤ 1920, HDR tone-mapped, silent audio added when missing) so clips can be stream-copied together and all timestamps share one timeline. Also makes the 16 kHz WAV (Whisper) and 540p (face detection) proxies. The worker stores each mezzanine + 540p proxy in the private `media` bucket (`media_assets` table) and reuses them on retries and re-renders. |
| `schema/` | Edit document JSON Schema (canonical; byte copy in `frontend/types/edit-document.schema.json`) and the shared valid / invalid / upgrade / planner fixtures. CI regenerates `backend/edit_document.py` (datamodel-codegen) and `frontend/types/edit-document.ts` (json2ts) and fails on drift. |
| `backend/jobqueue.py`, `backend/procs.py` | Job queue consumer (claim, heartbeat, fenced writes, finish, stage resume) and killable subprocesses: when a lease is lost every FFmpeg/Remotion child is killed and nothing more is written. Tests: `cd backend && python -m pytest tests -q` (FFmpeg tests skip without ffmpeg; SQL tests need `FLICKO_TEST_DATABASE_URL`). |
| `backend/renderer/` | Remotion project (`src/FlickoVideo.tsx`, `Root.tsx`). It handles clips, transitions, Ken Burns zoom, karaoke captions and the hook text overlay. The worker copies clips into `renderer/public/` and writes `props_<id>.json` for each render. The `public/*.mp4` and `props_*.json` files committed here are leftovers from local renders. |
| `backend/main.py`, `api/`, `models/`, `services/`, `workers/`, `config.py` | **Legacy backend**: FastAPI + SQLAlchemy/Postgres + Celery/Redis + Cloudflare R2. It used OpenAI Whisper, ElevenLabs and Pexels B-roll, with its own JWT auth and payments. Only `docker-compose.yml` and `app/auth/*` still use it. The live app goes around it. |
| `backend/Dockerfile` | Image for the legacy `main.py`, used by `docker-compose.yml`. |
| `nginx/nginx.conf` | Reverse proxy for the compose stack: `/api` goes to `backend:8000` and `/` to `frontend:3000`. |
| `.github/workflows/ci.yml` | Frontend `tsc --noEmit` + `npm run lint`. Backend: `py_compile`, imports the worker, then runs `backend/tests` with FFmpeg and a Postgres 15 service (the queue SQL tests apply every migration to it). |

## docker-compose files

- **`docker-compose.yml`**: runs the **legacy** stack locally (`backend` = `main.py`, a Celery `worker`, Postgres 15, Redis 7, nginx). It has **no `frontend` service**, so nginx's `frontend:3000` upstream won't resolve. It reads `.env` (see `.env.example`) and `DB_PASSWORD`.
- **`docker-compose.openshorts.yml`**: builds and runs **OpenShorts** (github.com/mutonby/openshorts), a third-party service for AI transcription and face-tracked 9:16 clip generation. It expects a clone in a sibling folder, `../OpenShorts`, and its comments name a different machine's paths (`C:\Users\HomePC\Documents\...`). It exposes port 8000, which clashes with `docker-compose.yml`. S3 settings are dummy values because Flicko stores everything in Supabase, and a Gemini key was meant to travel per request in an `X-Gemini-Key` header. **It's vestigial:** the worker now does transcription itself (faster-whisper) and face reframing itself (OpenCV). It never calls OpenShorts. The only trace left is the env var name `OPENSHORTS_API_KEY` (voice webhook).

## Environment variables

`.env.example` covers only the legacy backend. Nothing documents the frontend or worker variables except this list.

### Frontend (Next.js)
| Var | Used in | Notes |
|---|---|---|
| `NEXT_PUBLIC_SUPABASE_URL` | everywhere | required |
| `NEXT_PUBLIC_SUPABASE_ANON_KEY` | supabase clients, middleware, auth callback | required. Middleware skips auth if unset or a placeholder. |
| `SUPABASE_SERVICE_ROLE_KEY` | API routes, usage, patterns, webhooks, account delete | required. Never sent to the worker. |
| `ANTHROPIC_API_KEY` | `lib/claude/*` (refine) | required |
| `OPENSHORTS_API_KEY` | checked as `x-api-key` on `/api/webhooks/voice` | legacy name; voice cloning is disabled |
| `NEXT_PUBLIC_APP_URL` | signup redirect, billing callbacks | payment libs default to `https://flicko.co` |
| `JAMENDO_CLIENT_ID` | `lib/music/jamendo.ts`; also sent to the worker, which ignores the field | optional |
| `ELEVENLABS_API_KEY` | `api/voice/upload` (forwarded) | voice cloning |
| `PAYSTACK_SECRET_KEY`, `PAYSTACK_WEBHOOK_SECRET` | `lib/payments/paystack.ts` | the webhook check fails closed if unset |
| `FLUTTERWAVE_SECRET_KEY`, `FLUTTERWAVE_WEBHOOK_HASH` | `lib/payments/flutterwave.ts` | the legacy backend calls the second one `FLUTTERWAVE_WEBHOOK_SECRET` |
| `UPSTASH_REDIS_REST_URL`, `UPSTASH_REDIS_REST_TOKEN` | `lib/rate-limit.ts` | optional. Rate limiting fails open without them. |
| `NEXT_PUBLIC_API_URL` | `lib/api.ts` | legacy pages only |

`NEXT_PUBLIC_*` values are baked in at `next build`, so the Docker build needs them.

### Worker (`backend/flicko_worker.py`)
| Var | Default | Notes |
|---|---|---|
| `WORKER_SHARED_SECRET` | — | Signs requests to `/internal/queue` (queue depth, held jobs). Without it that route returns 503. Requests need `X-Flicko-Timestamp` + `X-Flicko-Signature` (HMAC-SHA256 of `"{ts}.{body}"`, ±300 s). |
| `WORKER_CONCURRENCY` | `1` | jobs one worker runs at once. Add Railway replicas for capacity. |
| `WORKER_ALLOW_UNSIGNED` | `false` | local dev only: skips signature checks |
| `ANTHROPIC_API_KEY` | — | required for `process` jobs (edit decision) |
| `SUPABASE_URL` (or `NEXT_PUBLIC_SUPABASE_URL`), `SUPABASE_SERVICE_ROLE_KEY` | — | required. All Supabase access, plus project-ownership checks and the user's tier (read from `profiles`). |
| `ALLOWED_ORIGIN` | unset | CORS is off unless set; the worker is called server-to-server |
| `WHISPER_MODEL` | `base` | faster-whisper model size, CPU int8 |
| `USE_REMOTION` | `false` (Dockerfile sets `true`) | off means FFmpeg concat only (no captions or transitions) |
| `JAMENDO_CLIENT_ID` | — | background music. Falls back to `.mp3` files in the Supabase `music` bucket. |
| `SENTRY_DSN`, `RAILWAY_ENVIRONMENT` | —, `production` | optional Sentry |
| `PUPPETEER_EXECUTABLE_PATH` | `/usr/bin/chromium` | set in Dockerfile.worker |
| `PORT` | `8001` | Railway injects it |

Dockerfile.worker also sets `PUPPETEER_SKIP_CHROMIUM_DOWNLOAD` and `CHROMIUM_FLAGS`. The Python code never reads them.

### Legacy backend (`backend/config.py`, pydantic-settings, reads `.env`)
Required: `DATABASE_URL`, `REDIS_URL`, `SECRET_KEY`, `ANTHROPIC_API_KEY`, `ELEVENLABS_API_KEY`, `R2_ENDPOINT_URL`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET_NAME`.
Optional: `ALGORITHM` (HS256), `ACCESS_TOKEN_EXPIRE_MINUTES` (10080), `OPENAI_API_KEY`, `PAYSTACK_SECRET_KEY`, `FLUTTERWAVE_SECRET_KEY`, `FLUTTERWAVE_WEBHOOK_SECRET`, `FRONTEND_URL` (`http://localhost:3000`), `PEXELS_API_KEY`.
`docker-compose.yml` adds `DB_PASSWORD`. `docker-compose.openshorts.yml` hard-codes `MAX_CONCURRENT_JOBS` and dummy `AWS_*` values.

## Current state and known gaps (as of commit c8f82d3, 29 Jun 2026)

Active work centres on the worker render pipeline: Remotion running in Docker, face-tracked reframing, karaoke captions, AI zoom, noise removal (`afftdn`), style presets, the refinement loop, upload progress and ResultView fixes.

- **Quota is charged on success.** `enqueue_job` checks used + in-flight edits; `finish_job` charges the edit (`record_completed_edit`) in the same transaction that marks a `process` job succeeded, only if `jobs.charged_at` was null (migration `20261218000000_p0_job_queue.sql`).
- **Voice cloning is disabled** (`/voice` page and `api/voice/upload` return "coming soon"). The worker has no clone endpoint and nothing produces a voiceover.
- `ResultView` only offers sound and caption changes, because those are the only settings the renderer applies. Pacing, colour grade and music mood are not executed yet.
- `RenderRequest` and `ProcessRequest` ignore `jamendo_client_id`, and `adjust` sends a `music_track_url` the worker never uses. The worker picks music itself.
- The legacy backend, `docker-compose.yml`, `nginx/`, `app/auth/*`, `lib/api.ts` and `.env.example` all describe the old architecture. Treat them as dead code unless you're reviving that stack.
- `backend/` holds three requirements files. `requirements.worker.txt` belongs to the live worker; `requirements.txt` belongs to legacy; `worker_requirements.txt` looks stale.
- The schema is duplicated (migration vs `lib/supabase/schema.sql`). Buckets aren't created by SQL.
- `.gitignore` lets the render leftovers in `backend/renderer/public/*.mp4` and `renderer/props_*.json` through.
- CI does no real tests and doesn't type-check the backend beyond syntax.

## Commands

```bash
# Frontend
cd frontend && npm install && npm run dev        # http://localhost:3000
npx tsc --noEmit && npm run lint                 # what CI runs

# Worker (local: FFmpeg only unless USE_REMOTION=true and renderer deps installed)
cd backend && pip install -r requirements.worker.txt
cd renderer && npm install && cd ..              # for Remotion
uvicorn flicko_worker:app --host 0.0.0.0 --port 8001 --reload
```

The worker needs `ffmpeg`/`ffprobe` on PATH. The worker and the frontend meet only in Supabase: point both at the same project, and the worker claims what the frontend enqueues.
