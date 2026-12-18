"""
Flicko Video Processing Worker v3
─────────────────────────────────
Transcription:  faster-whisper (local, open source, no API key)
Rendering:      Remotion (React-based, open source, no per-render cost)
Fallback:       FFmpeg concat (if Remotion unavailable)
Jobs:           claimed from the Supabase public.jobs table (jobqueue.py, roadmap P0.4);
                Next.js enqueues them with the enqueue_job RPC. No job arrives over HTTP.

Run:
  pip install fastapi "uvicorn[standard]" requests pydantic faster-whisper
  uvicorn flicko_worker:app --host 0.0.0.0 --port 8001 --reload
"""

import os, uuid, json, tempfile, shutil, subprocess, threading, traceback, time, platform, hmac, hashlib, socket
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, Optional
from urllib.parse import quote
import requests
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
import doc_compile
import editdoc
import ingest
import jobqueue
import procs
from jobqueue import PermanentError

# Sentry — initialise only when DSN is provided.
# Add SENTRY_DSN to Railway worker env vars to activate.
# Get DSN from sentry.io → your project → Settings → Client Keys.
_SENTRY_DSN = os.getenv("SENTRY_DSN", "")
if _SENTRY_DSN:
    try:
        import sentry_sdk
        from sentry_sdk.integrations.fastapi import FastApiIntegration
        from sentry_sdk.integrations.starlette import StarletteIntegration
        sentry_sdk.init(
            dsn=_SENTRY_DSN,
            integrations=[StarletteIntegration(), FastApiIntegration()],
            traces_sample_rate=0.2,
            environment=os.getenv("RAILWAY_ENVIRONMENT", "production"),
        )
        print("[sentry] Initialized")
    except ImportError:
        print("[sentry] sentry-sdk not installed — add sentry-sdk[fastapi] to requirements.worker.txt")


_runner: Optional["jobqueue.Runner"] = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _runner
    # Housekeeping (orphaned projects, media retention) in a daemon thread.
    threading.Thread(target=_maintenance, daemon=True).start()
    _runner = _build_runner()
    if _runner is not None:
        _runner.start()
    yield
    if _runner is not None:
        # Stop claiming. A job still running is resumed by another worker once its lease expires.
        _runner.stop(timeout=5)


app = FastAPI(title="Flicko Worker", version="3.0.0", lifespan=lifespan)

# The worker is called server-to-server by the Next.js API routes only, so browsers
# never need CORS access. Set ALLOWED_ORIGIN only if a browser must reach /health.
_ALLOWED_ORIGIN = os.getenv("ALLOWED_ORIGIN", "")
if _ALLOWED_ORIGIN:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[_ALLOWED_ORIGIN],
        allow_methods=["GET"],
        allow_headers=["Content-Type"],
    )

# ─── Request signing ──────────────────────────────────────────────────────────
# Every job request from Next.js carries:
#   X-Flicko-Timestamp: unix seconds
#   X-Flicko-Signature: hex HMAC-SHA256(WORKER_SHARED_SECRET, f"{timestamp}.{raw body}")
# The worker rejects missing, stale (> 5 min) or wrong signatures.
# WORKER_ALLOW_UNSIGNED=true skips the check for local development only.

WORKER_SHARED_SECRET = os.getenv("WORKER_SHARED_SECRET", "")
WORKER_ALLOW_UNSIGNED = os.getenv("WORKER_ALLOW_UNSIGNED", "false").lower() == "true"
SIGNATURE_MAX_AGE_SECONDS = 300


def compute_signature(secret: str, timestamp: str, body: bytes) -> str:
    return hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


async def verify_signature(request: Request) -> None:
    if WORKER_ALLOW_UNSIGNED:
        return
    if not WORKER_SHARED_SECRET:
        raise HTTPException(503, "Worker is not configured: WORKER_SHARED_SECRET is unset")
    ts = request.headers.get("x-flicko-timestamp", "")
    sig = request.headers.get("x-flicko-signature", "")
    try:
        age = abs(time.time() - int(ts))
    except ValueError:
        raise HTTPException(401, "Missing or invalid signature")
    if age > SIGNATURE_MAX_AGE_SECONDS:
        raise HTTPException(401, "Signature expired")
    body = await request.body()
    expected = compute_signature(WORKER_SHARED_SECRET, ts, body)
    if not hmac.compare_digest(expected, sig):
        raise HTTPException(401, "Missing or invalid signature")


# ─── Supabase credentials (worker's own environment, never from requests) ─────

def _supabase_creds() -> tuple:
    url = os.getenv("SUPABASE_URL") or os.getenv("NEXT_PUBLIC_SUPABASE_URL", "")
    key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
    if not url or not key:
        raise RuntimeError("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be set on the worker")
    return url.rstrip("/"), key


def _sb_headers(key: str) -> dict:
    return {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}


_PROJECT_FIELDS = (
    "id,user_id,content_context,desired_outcome,target_platform,audio_preference,"
    "style_preset,video_urls,head_version_id"
)


def _load_project(project_id: str) -> dict:
    """The project row a job works on. A deleted project fails the job permanently."""
    sb_url, sb_key = _supabase_creds()
    r = requests.get(
        f"{sb_url}/rest/v1/projects",
        headers=_sb_headers(sb_key),
        params={"id": f"eq.{project_id}", "select": _PROJECT_FIELDS},
        timeout=15,
    )
    r.raise_for_status()
    rows = r.json()
    if not rows:
        raise PermanentError("This project no longer exists.")
    return rows[0]


def _fetch_tier(user_id: str) -> str:
    """Read the user's tier from profiles. Unknown or missing means 'free' (watermarked)."""
    sb_url, sb_key = _supabase_creds()
    try:
        r = requests.get(
            f"{sb_url}/rest/v1/profiles",
            headers=_sb_headers(sb_key),
            params={"id": f"eq.{user_id}", "select": "tier"},
            timeout=15,
        )
        r.raise_for_status()
        rows = r.json()
        tier = rows[0].get("tier") if rows else None
        return tier if tier in ("free", "starter", "pro") else "free"
    except Exception as e:
        print(f"[tier] lookup failed for {user_id}, defaulting to free: {e}")
        return "free"


_IS_WINDOWS = platform.system() == "Windows"
WHISPER_MODEL_SIZE = os.getenv("WHISPER_MODEL", "base")
RENDERER_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "renderer")
RENDERER_PUBLIC = os.path.join(RENDERER_DIR, "public")
# Set USE_REMOTION=true in production (Railway). Locally FFmpeg is used — Remotion needs more CPU.
USE_REMOTION = os.getenv("USE_REMOTION", "false").lower() == "true"

_whisper_model = None

# ─── Queue consumer and housekeeping ─────────────────────────────────────────

WORKER_CONCURRENCY = int(os.getenv("WORKER_CONCURRENCY", "1"))
MAINTENANCE_INTERVAL_S = 1800
ORPHAN_PROJECT_MINUTES = 60
MEDIA_BUCKET = "media"


def _worker_id() -> str:
    return f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"


def _build_runner() -> Optional["jobqueue.Runner"]:
    try:
        sb_url, sb_key = _supabase_creds()
    except RuntimeError as e:
        print(f"[queue] not started: {e}")
        return None
    return jobqueue.Runner(
        jobqueue.SupabaseRpc(sb_url, sb_key),
        {"process": _handle_process, "render": _handle_render},
        _worker_id(),
        concurrency=WORKER_CONCURRENCY,
        permanent=(PermanentError, ingest.IngestError),
        describe=_user_error_message,
    )


def _maintenance() -> None:
    """
    Every 30 minutes:
      * fail projects left mid-pipeline with no active job (rows from before the
        queue, or a refine request that died in Next.js)
      * delete stored mezzanines/proxies whose project was deleted (retention)
    Expired job leases are handled by claim_job itself.
    """
    try:
        sb_url, sb_key = _supabase_creds()
        rpc = jobqueue.SupabaseRpc(sb_url, sb_key)
        n = rpc.call("fail_orphaned_projects", {"p_minutes": ORPHAN_PROJECT_MINUTES})
        if n:
            print(f"[maintenance] marked {n} orphaned project(s) failed")
        _sweep_orphaned_media(sb_url, sb_key)
    except Exception as e:
        print(f"[maintenance] failed: {e}")

    t = threading.Timer(MAINTENANCE_INTERVAL_S, _maintenance)
    t.daemon = True
    t.start()


def _sweep_orphaned_media(sb_url: str, sb_key: str) -> None:
    r = requests.get(
        f"{sb_url}/rest/v1/media_assets",
        headers=_sb_headers(sb_key),
        params={"project_id": "is.null", "select": "id,mezzanine_path,proxy_path", "limit": "100"},
        timeout=15,
    )
    r.raise_for_status()
    rows = r.json()
    if not rows:
        return
    paths = [p for row in rows for p in (row["mezzanine_path"], row["proxy_path"])]
    _storage_remove(sb_url, sb_key, MEDIA_BUCKET, paths)
    ids = ",".join(row["id"] for row in rows)
    d = requests.delete(
        f"{sb_url}/rest/v1/media_assets",
        headers=_sb_headers(sb_key),
        params={"id": f"in.({ids})"},
        timeout=15,
    )
    d.raise_for_status()
    print(f"[maintenance] deleted {len(rows)} orphaned media asset(s)")



# ─── Supabase Storage ─────────────────────────────────────────────────────────

def _storage_url(sb_url: str, bucket: str, path: str) -> str:
    return f"{sb_url}/storage/v1/object/{bucket}/{quote(path)}"


def _storage_download(sb_url: str, sb_key: str, bucket: str, path: str, dest: str,
                      missing_message: Optional[str] = None) -> None:
    headers = {"apikey": sb_key, "Authorization": f"Bearer {sb_key}"}
    with requests.get(_storage_url(sb_url, bucket, path), headers=headers, stream=True, timeout=180) as r:
        if missing_message and r.status_code in (400, 404):
            raise PermanentError(missing_message)
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)


def _storage_upload(sb_url: str, sb_key: str, bucket: str, path: str, src: str,
                    content_type: str = "video/mp4") -> None:
    headers = {"apikey": sb_key, "Authorization": f"Bearer {sb_key}",
               "Content-Type": content_type, "x-upsert": "true"}
    for attempt in range(3):
        try:
            with open(src, "rb") as f:
                r = requests.post(_storage_url(sb_url, bucket, path), headers=headers, data=f, timeout=600)
            if not r.ok:
                raise RuntimeError(f"Upload to {bucket} failed ({r.status_code}): {r.text[:400]}")
            return
        except requests.exceptions.ConnectionError:
            if attempt == 2:
                raise
            print(f"[upload] connection error, retrying in 5s (attempt {attempt + 1}/3)...")
            time.sleep(5)


def _storage_remove(sb_url: str, sb_key: str, bucket: str, paths: list) -> None:
    r = requests.delete(
        f"{sb_url}/storage/v1/object/{bucket}",
        headers=_sb_headers(sb_key),
        json={"prefixes": paths},
        timeout=60,
    )
    r.raise_for_status()


def _download(url: str, dest: str) -> None:
    """Plain HTTP download (music tracks)."""
    r = requests.get(url, stream=True, timeout=180)
    r.raise_for_status()
    with open(dest, "wb") as f:
        for chunk in r.iter_content(65536):
            f.write(chunk)


# ─── Ingest with stored mezzanines ────────────────────────────────────────────

@dataclass
class Source:
    """One uploaded clip, ready to cut: mezzanine, its MediaInfo, the 540p proxy and its media_assets id."""
    path: str
    info: ingest.MediaInfo
    proxy: str
    asset_id: str = ""
    source_fps: float = 0.0

    def as_asset(self) -> dict:
        """The clip as an edit document asset."""
        return {
            "id": self.asset_id,
            "duration_frames": max(1, editdoc.frames(self.info.duration)),
            "source_fps": round(float(self.source_fps or 0), 3),
            "has_audio": bool(self.info.has_audio),
        }


def _asset_key(source_path: str) -> str:
    return hashlib.sha256(source_path.encode("utf-8")).hexdigest()[:16]


def _stored_assets(sb_url: str, sb_key: str, project_id: str) -> dict:
    r = requests.get(
        f"{sb_url}/rest/v1/media_assets",
        headers=_sb_headers(sb_key),
        params={"project_id": f"eq.{project_id}",
                "select": "id,source_path,mezzanine_path,proxy_path,info,source_fps"},
        timeout=15,
    )
    r.raise_for_status()
    return {row["source_path"]: row for row in r.json()}


def _save_asset(sb_url: str, sb_key: str, project: dict, source_path: str, src: Source) -> str:
    """
    Upload the mezzanine and proxy to the media bucket, record them in media_assets
    and return the row id. Edit documents reference clips by this id.
    """
    key = f"{project['user_id']}/{project['id']}/{_asset_key(source_path)}"
    mezz_path = f"{key}/mezzanine.mp4"
    proxy_path = f"{key}/proxy_{ingest.PROXY_HEIGHT}p.mp4"
    _storage_upload(sb_url, sb_key, MEDIA_BUCKET, mezz_path, src.path)
    _storage_upload(sb_url, sb_key, MEDIA_BUCKET, proxy_path, src.proxy)
    r = requests.post(
        f"{sb_url}/rest/v1/media_assets",
        headers={**_sb_headers(sb_key), "Prefer": "resolution=merge-duplicates,return=representation"},
        params={"on_conflict": "project_id,source_path", "select": "id"},
        json={
            "project_id": project["id"],
            "user_id": project["user_id"],
            "source_path": source_path,
            "mezzanine_path": mezz_path,
            "proxy_path": proxy_path,
            "info": asdict(src.info),
            "source_fps": src.source_fps,
        },
        timeout=15,
    )
    r.raise_for_status()
    rows = r.json()
    if not rows or not rows[0].get("id"):
        raise RuntimeError("media_assets insert returned no id")
    return rows[0]["id"]


def _save_asset_words(sb_url: str, sb_key: str, asset_id: str, words: list) -> None:
    """Per-clip transcript words ({text, frame, end_frame}), read by refine."""
    r = requests.patch(
        f"{sb_url}/rest/v1/media_assets",
        headers={**_sb_headers(sb_key), "Prefer": "return=minimal"},
        params={"id": f"eq.{asset_id}"},
        json={"words": words},
        timeout=15,
    )
    r.raise_for_status()


def _ingest_sources(project: dict, work: str) -> list:
    """
    Return [Source] for every clip in project.video_urls, in upload order.

    The first time, each clip is downloaded from the videos bucket, converted to a
    mezzanine (ingest.py) with a 540p proxy, and both are stored in the media
    bucket. Retries and re-renders download those instead of converting again.
    Storing is required: edit documents reference clips by their media_assets id,
    so a failed save fails this attempt (transient: the job retries).
    """
    sb_url, sb_key = _supabase_creds()
    paths = project.get("video_urls") or []
    if not paths:
        raise ingest.IngestError("No video files were provided.")
    stored = _stored_assets(sb_url, sb_key, project["id"])

    out = []
    for i, source_path in enumerate(paths):
        mezz = os.path.join(work, f"src_{i}.mp4")
        proxy = os.path.join(work, f"proxy_{i}.mp4")
        label = f"Clip {i + 1}" if len(paths) > 1 else "Your clip"

        row = stored.get(source_path)
        if row:
            try:
                _storage_download(sb_url, sb_key, MEDIA_BUCKET, row["mezzanine_path"], mezz)
                _storage_download(sb_url, sb_key, MEDIA_BUCKET, row["proxy_path"], proxy)
                info = ingest.MediaInfo(**row["info"])
                fps = row.get("source_fps") or info.source_fps or 0.0
                out.append(Source(mezz, info, proxy, asset_id=row["id"], source_fps=float(fps)))
                print(f"[ingest] {label}: reused stored mezzanine")
                continue
            except Exception as e:
                print(f"[ingest] {label}: stored mezzanine unusable ({e}); converting again")

        raw = os.path.join(work, f"raw_{i}")
        _storage_download(sb_url, sb_key, "videos", source_path, raw,
                          missing_message=f"{label} is missing from storage. Please upload it again.")
        info = ingest.normalise(raw, mezz, label=label)
        try:
            os.remove(raw)
        except OSError:
            pass
        ingest.make_video_proxy(mezz, proxy)
        src = Source(mezz, info, proxy, source_fps=info.source_fps)
        src.asset_id = _save_asset(sb_url, sb_key, project, source_path, src)
        out.append(src)
    return out


def _user_error_message(exc: BaseException, tb: str) -> str:
    """Plain message for clip and job problems; type + last frame for everything else."""
    if isinstance(exc, (ingest.IngestError, PermanentError)):
        return str(exc)
    last_loc = next(
        (ln.strip() for ln in reversed(tb.splitlines()) if ln.strip().startswith("File")),
        "",
    )
    return f"{type(exc).__name__}: {exc}" + (f"\n\n{last_loc}" if last_loc else "")


def _duration(path: str) -> float:
    r = procs.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", path],
        capture_output=True, text=True,
    )
    try:
        return float(r.stdout.strip())
    except (ValueError, TypeError):
        return 0.0


def _vf(platform: str) -> str:
    if platform in ("tiktok", "reels", "shorts"):
        return "scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2"
    return "scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2"


def _has_audio_stream(path: str) -> bool:
    """Return True if the file contains at least one audio stream."""
    r = procs.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=codec_type", "-of", "csv=p=0", path],
        capture_output=True, text=True,
    )
    return "audio" in r.stdout


def _atempo_chain(speed: float) -> list:
    """atempo takes 0.5..2 per filter: chain filters for 0.25..4 (0.25 = 0.5 x 0.5)."""
    out, rest = [], speed
    while rest < 0.5:
        out.append("atempo=0.5")
        rest /= 0.5
    while rest > 2.0:
        out.append("atempo=2.0")
        rest /= 2.0
    if abs(rest - 1.0) > 1e-6:
        out.append(f"atempo={rest:.4f}")
    return out


def _ffmpeg_cut(src: str, ls: float, le: float, vf_str: str, out: str, speed: float = 1.0,
                denoise: bool = True) -> None:
    speed = speed if speed and speed > 0 else 1.0
    video_filter = vf_str
    if abs(speed - 1.0) > 1e-6:
        video_filter = f"{vf_str},setpts={1.0 / speed:.6f}*PTS"

    cmd = [
        "ffmpeg", "-y",
        "-ss", f"{ls:.4f}", "-to", f"{le:.4f}", "-i", src,
        "-vf", video_filter,
        "-r", "30", "-c:v", "libx264", "-preset", "fast", "-crf", "22",
    ]

    if _has_audio_stream(src):
        # afftdn removes broadband noise (hiss, hum, wind, AC) without audible artifacts
        audio_filters = (["afftdn=nf=-25"] if denoise else []) + _atempo_chain(speed)
        if audio_filters:
            cmd += ["-af", ",".join(audio_filters)]
        cmd += ["-c:a", "aac", "-ar", "44100", "-ac", "2"]
    else:
        cmd += ["-an"]

    cmd.append(out)
    procs.run(cmd, check=True, capture_output=True)


# ─── Whisper transcription (local, open source) ───────────────────────────────

def _get_whisper():
    global _whisper_model
    if _whisper_model is None:
        try:
            from faster_whisper import WhisperModel
            print(f"[whisper] Loading '{WHISPER_MODEL_SIZE}' model (downloads on first run)...")
            _whisper_model = WhisperModel(WHISPER_MODEL_SIZE, device="cpu", compute_type="int8")
            print("[whisper] Model ready.")
        except ImportError:
            print("[whisper] faster-whisper not installed. Run: pip install faster-whisper")
    return _whisper_model


def _transcribe_sources(ingested: list, work: str) -> tuple:
    """
    Join the mezzanines (safe to stream-copy: they share one format), extract a
    16 kHz mono WAV proxy and transcribe that. Timestamps are on the same timeline
    the renderer cuts from.
    """
    combined = os.path.join(work, "combined.mp4")
    ingest.concat_copy([s.path for s in ingested], combined)
    audio_proxy = os.path.join(work, "audio_16k.wav")
    ingest.make_audio_proxy(combined, audio_proxy)
    try:
        return _transcribe_local(audio_proxy)
    finally:
        for p in (combined, audio_proxy):
            try:
                os.remove(p)
            except OSError:
                pass


def _transcribe_local(video_path: str) -> tuple:
    """Returns (transcript_text, transcript_words). Runs fully locally via faster-whisper."""
    # PyAV (faster-whisper's audio decoder) raises IndexError on video-only files
    if not _has_audio_stream(video_path):
        print(f"[transcribe] {video_path} has no audio stream — skipping transcription")
        return "", []

    model = _get_whisper()
    if model is None:
        return "", []

    segments, _ = model.transcribe(
        video_path,
        word_timestamps=True,
        language="en",
        vad_filter=True,
    )

    parts, words = [], []
    for seg in segments:
        parts.append(seg.text.strip())
        if seg.words:
            for w in seg.words:
                words.append({"word": w.word.strip(), "start": w.start, "end": w.end})

    return " ".join(parts), words


# ─── Remotion renderer (open source) ─────────────────────────────────────────

def _get_music_track_jamendo(client_id: str, energy_level: int, platform: str) -> Optional[tuple]:
    """
    Fetch a royalty-free track from Jamendo matched to energy level + platform.
    Register at devportal.jamendo.com → create an app → copy the client_id.
    Set JAMENDO_CLIENT_ID on Railway worker to activate.
    Note: commercial SaaS use requires a Jamendo licensing agreement.
    """
    import random

    # Map energy + platform → Jamendo tag query
    if platform in ("linkedin", "youtube"):
        tags = "corporate"
    elif energy_level >= 4:
        tags = "energetic electronic"
    elif energy_level == 3:
        tags = "upbeat pop"
    elif energy_level == 2:
        tags = "chill"
    else:
        tags = "ambient"

    def _fetch(extra_params: dict) -> list:
        base = {
            "client_id":    client_id,
            "format":       "json",
            "limit":        20,
            "audioformat":  "mp32",
            "audiodlformat": "mp32",
            "order":        "popularity_total",
        }
        base.update(extra_params)
        r = requests.get("https://api.jamendo.com/v3.0/tracks/", params=base, timeout=20)
        r.raise_for_status()
        data = r.json()
        if data.get("headers", {}).get("code") != 0:
            print(f"[music] Jamendo API error: {data.get('headers', {}).get('error_message')}")
            return []
        return [t for t in data.get("results", [])
                if t.get("audiodownload_allowed") and t.get("audiodownload")]

    try:
        results = _fetch({"tags": tags})
        if not results:
            # Retry without tag filter
            results = _fetch({})
        if not results:
            print("[music] Jamendo returned no downloadable tracks")
            return None

        chosen = random.choice(results[:10])
        audio_url = chosen["audiodownload"]

        tmp = tempfile.mktemp(suffix=".mp3")
        _download(audio_url, tmp)
        title = f"{chosen.get('name', '?')} by {chosen.get('artist_name', '?')}"
        print(f"[music] Jamendo: {title}")
        return tmp, {"source": "jamendo", "ref": audio_url, "title": title[:300]}

    except Exception as e:
        print(f"[music] Jamendo failed: {e}")
        return None


def _get_music_track_supabase(supabase_url: str, key: str, energy_level: int) -> Optional[tuple]:
    """Fallback: pick a track from the Supabase 'music' bucket."""
    try:
        import random
        r = requests.post(
            f"{supabase_url}/storage/v1/object/list/music",
            headers={"Authorization": f"Bearer {key}", "apikey": key, "Content-Type": "application/json"},
            json={"prefix": "", "limit": 100, "offset": 0},
            timeout=10,
        )
        if not r.ok:
            print(f"[music] Supabase music bucket unavailable ({r.status_code})")
            return None
        files = [f for f in r.json() if isinstance(f, dict) and f.get("name", "").lower().endswith(".mp3")]
        if not files:
            print("[music] No .mp3 files in Supabase 'music' bucket")
            return None

        tier = "high" if energy_level >= 4 else ("medium" if energy_level >= 2 else "low")
        matching = [f for f in files if tier in f["name"].lower()]
        chosen = random.choice(matching if matching else files)
        track_name = chosen["name"]
        tmp = _download_bucket_track(supabase_url, key, track_name)
        if not tmp:
            return None
        print(f"[music] Supabase track: {track_name}")
        return tmp, {"source": "bucket", "ref": track_name, "title": track_name[:300]}
    except Exception as e:
        print(f"[music] Supabase fallback failed: {e}")
        return None


def _download_bucket_track(supabase_url: str, key: str, track_name: str) -> Optional[str]:
    """Download a track from the music bucket to a temp file; None if it cannot be signed."""
    r2 = requests.post(
        f"{supabase_url}/storage/v1/object/sign/music/{quote(track_name)}",
        headers={"Authorization": f"Bearer {key}", "apikey": key, "Content-Type": "application/json"},
        json={"expiresIn": 3600},
        timeout=10,
    )
    if not r2.ok:
        return None
    data = r2.json()
    signed = data.get("signedURL") or data.get("signedUrl") or ""
    if not signed:
        return None
    full_url = f"{supabase_url}/storage/v1{signed}" if signed.startswith("/object/") else (
        f"{supabase_url}{signed}" if signed.startswith("/") else signed)
    tmp = tempfile.mktemp(suffix=".mp3")
    _download(full_url, tmp)
    return tmp


def _download_music(supabase_url: str, key: str, track: dict) -> str:
    """Download a track chosen earlier ({source, ref, title}). Raises if it is gone."""
    if track["source"] == "jamendo":
        tmp = tempfile.mktemp(suffix=".mp3")
        _download(track["ref"], tmp)
        return tmp
    tmp = _download_bucket_track(supabase_url, key, track["ref"])
    if not tmp:
        raise RuntimeError(f"music track {track['ref']} could not be downloaded")
    return tmp


def _get_music_track(supabase_url: str, key: str, energy_level: int, platform: str = "") -> Optional[tuple]:
    """
    Pick a background music track: (local path, {source, ref, title}) or None.
    Priority: Jamendo API (if JAMENDO_CLIENT_ID set) → Supabase 'music' bucket (self-hosted MP3s).
    """
    jamendo_id = os.getenv("JAMENDO_CLIENT_ID", "")
    if jamendo_id:
        track = _get_music_track_jamendo(jamendo_id, energy_level, platform)
        if track:
            return track
        print("[music] Jamendo failed, trying Supabase bucket fallback...")
    return _get_music_track_supabase(supabase_url, key, energy_level)


def _apply_watermark(video_path: str, out_path: str) -> bool:
    """Burn a subtle 'flicko.app' text watermark into the bottom-left corner for free-tier videos."""
    try:
        procs.run(
            [
                "ffmpeg", "-y", "-i", video_path,
                "-vf",
                (
                    "drawtext=text='flicko.app'"
                    ":fontsize=24"
                    ":fontcolor=white@0.80"
                    ":x=18"
                    ":y=h-th-18"
                    ":shadowx=1:shadowy=1:shadowcolor=black@0.55"
                ),
                "-c:v", "libx264", "-preset", "fast", "-crf", "22",
                "-c:a", "copy",
                out_path,
            ],
            check=True, capture_output=True,
        )
        return os.path.exists(out_path)
    except Exception as e:
        print(f"[watermark] Failed (skipping): {e}")
        return False


def _mix_music(video_path: str, music_path: str, out_path: str, voice_vol: float = 0.55, music_vol: float = 0.22) -> bool:
    """Mix background music into video. Lowers original audio and layers music at lower volume."""
    try:
        procs.run(
            [
                "ffmpeg", "-y",
                "-i", video_path,
                "-stream_loop", "-1", "-i", music_path,
                "-filter_complex",
                f"[0:a]volume={voice_vol}[v];[1:a]volume={music_vol}[m];[v][m]amix=inputs=2:duration=first:dropout_transition=2[out]",
                "-map", "0:v",
                "-map", "[out]",
                "-c:v", "copy",
                "-c:a", "aac",
                "-ar", "44100",
                "-shortest",
                out_path,
            ],
            check=True, capture_output=True,
        )
        return os.path.exists(out_path)
    except Exception as e:
        print(f"[music] Mix failed: {e}")
        return False


def _silence_audio(video_path: str, out_path: str) -> bool:
    """Mute the original sound (audio.original.mute with no music)."""
    try:
        procs.run(["ffmpeg", "-y", "-i", video_path, "-af", "volume=0", "-c:v", "copy",
                   "-c:a", "aac", "-ar", "44100", out_path], check=True, capture_output=True)
        return os.path.exists(out_path)
    except Exception as e:
        print(f"[audio] Mute failed: {e}")
        return False


def _run_remotion(job_id: str, clip_paths: list, compiled: dict, out_path: str) -> bool:
    """Render the cut files `clip_paths` (one per compiled cut) with FlickoVideo."""
    if not USE_REMOTION:
        return False
    if not os.path.isdir(os.path.join(RENDERER_DIR, "node_modules")):
        print(f"[remotion] node_modules not found. Run: cd backend/renderer && npm install")
        return False

    os.makedirs(RENDERER_PUBLIC, exist_ok=True)
    prefix = job_id[:8]

    # Copy extracted clips into renderer/public/ so Remotion's static file server can serve them
    clip_names = []
    for i, path in enumerate(clip_paths):
        name = f"{prefix}_{i:04d}.mp4"
        shutil.copy2(path, os.path.join(RENDERER_PUBLIC, name))
        clip_names.append(name)

    props = doc_compile.remotion_props(compiled, clip_names)

    # Write props to a temp file to avoid shell-escaping issues on Windows
    props_file = os.path.join(RENDERER_DIR, f"props_{prefix}.json")
    with open(props_file, "w") as f:
        json.dump(props, f)

    # Prefer the local binary (avoids npx overhead and version drift on Railway)
    remotion_bin = os.path.join(RENDERER_DIR, "node_modules", ".bin", "remotion")
    if os.path.exists(remotion_bin) and not _IS_WINDOWS:
        cmd_prefix = [remotion_bin]
    else:
        cmd_prefix = ["npx", "--yes", "remotion"]

    render_cmd = cmd_prefix + [
        "render",
        "src/index.ts", "FlickoVideo",
        out_path,
        f"--props={props_file}",
        "--concurrency=2",
    ]

    # On Linux (Docker / Railway) add headless Chromium flags
    if not _IS_WINDOWS:
        chromium_path = os.getenv("PUPPETEER_EXECUTABLE_PATH", "/usr/bin/chromium")
        if os.path.exists(chromium_path):
            render_cmd.append(f"--browser-executable-path={chromium_path}")
        # swangle = Vulkan-backed software WebGL — works in any headless Docker container
        # without hardware GPU. Safer than angle (requires EGL) or swiftshader (too slow).
        render_cmd.append("--gl=swangle")
        # Pass each Chromium flag separately so the CLI parser sees them individually.
        # --disable-dev-shm-usage is critical: Docker /dev/shm is only 64 MB by default,
        # which causes headless Chrome to crash mid-render without this flag.
        render_cmd += [
            "--chromium-flags=--no-sandbox",
            "--chromium-flags=--disable-setuid-sandbox",
            "--chromium-flags=--disable-dev-shm-usage",
        ]

    try:
        result = procs.run(
            render_cmd,
            cwd=RENDERER_DIR,
            capture_output=True,
            text=True,
            timeout=600,
            shell=_IS_WINDOWS,
        )
        if result.returncode != 0:
            print(f"[remotion] render failed (exit {result.returncode}):\nSTDOUT:\n{result.stdout[-800:]}\nSTDERR:\n{result.stderr[-1500:]}")
            return False
        if not os.path.exists(out_path):
            print(f"[remotion] render returned 0 but output file missing at {out_path}")
            return False
        print(f"[remotion] render OK → {out_path}")
        return True
    except subprocess.TimeoutExpired:
        print("[remotion] render timed out after 600s — falling back to FFmpeg")
        return False
    except FileNotFoundError as e:
        print(f"[remotion] binary not found ({e}) — falling back to FFmpeg")
        return False
    finally:
        # Clean up public clips and props file
        for name in clip_names:
            try:
                os.remove(os.path.join(RENDERER_PUBLIC, name))
            except Exception:
                pass
        try:
            os.remove(props_file)
        except Exception:
            pass


# ─── Face-tracked reframing ───────────────────────────────────────────────────

def _detect_subject_x_window(video_path: str, start_sec: float, end_sec: float) -> Optional[tuple]:
    """
    Sample frames in [start_sec, end_sec] of a source video and return the
    median detected face x-centre as a fraction of frame width.

    Returns (face_x_fraction, src_width, src_height) where face_x_fraction
    may be None if no face was found (caller should fall back to center crop).
    Returns None entirely if OpenCV is not installed.
    """
    try:
        import cv2
    except ImportError:
        return None

    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return None

    W = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    H = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    if W == 0 or H == 0:
        cap.release()
        return None

    face_cascade = cv2.CascadeClassifier(
        cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
    )

    duration = max(0.1, end_sec - start_sec)
    n_samples = max(4, min(10, int(duration * 2)))  # ~2 fps, cap at 10
    x_centers = []

    for i in range(n_samples):
        t = start_sec + (i / (n_samples - 1)) * duration
        cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
        ret, frame = cap.read()
        if not ret:
            continue

        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        faces = face_cascade.detectMultiScale(
            gray, scaleFactor=1.1, minNeighbors=4, minSize=(40, 40)
        )
        if len(faces) > 0:
            fx, fy, fw, fh = max(faces, key=lambda f: f[2] * f[3])
            x_centers.append((fx + fw / 2.0) / W)

    cap.release()

    if not x_centers:
        return (None, W, H)

    x_centers.sort()
    median_x = x_centers[len(x_centers) // 2]
    return (median_x, W, H)


def _vf_portrait_with_face(src_w: int, src_h: int, face_x: Optional[float]) -> str:
    """
    Build an FFmpeg vf string targeting 1080×1920 (9:16) portrait output.

    For already-portrait sources: scale/pad without cropping.
    For landscape sources: crop a 9:16 slice centred on the detected face,
    then scale/pad to 1080×1920.  Falls back to a center crop when face_x
    is None (no face detected).
    """
    if src_h >= src_w:
        # Already portrait — no crop needed
        return (
            "scale=1080:1920:force_original_aspect_ratio=decrease,"
            "pad=1080:1920:(ow-iw)/2:(oh-ih)/2"
        )

    # Landscape → portrait: extract a 9:16 vertical slice
    crop_w = min(src_w, int(src_h * 9 / 16))

    if face_x is not None:
        ideal_left = int(face_x * src_w - crop_w / 2)
        x_offset = max(0, min(ideal_left, src_w - crop_w))
    else:
        x_offset = (src_w - crop_w) // 2

    return (
        f"crop={crop_w}:{src_h}:{x_offset}:0,"
        "scale=1080:1920:force_original_aspect_ratio=decrease,"
        "pad=1080:1920:(ow-iw)/2:(oh-ih)/2"
    )


# ─── Render pipeline ──────────────────────────────────────────────────────────
# The edit document (editdoc.py) is compiled to cuts and captions in output
# frames (doc_compile.py); this section turns that into a video.

# Staging only, removed before P0.5 merges: also render each first edit with the
# pre-P0.5 code path (legacy_worker.py) and log both cut lists side by side.
COMPARE_LEGACY = os.getenv("FLICKO_COMPARE_LEGACY", "false").lower() == "true"


def _load_prior_render(sb_url: str, sb_key: str, version_id: str) -> dict:
    """`resolved` of the latest render of this version ({} if none)."""
    r = requests.get(
        f"{sb_url}/rest/v1/edit_renders",
        headers=_sb_headers(sb_key),
        params={"version_id": f"eq.{version_id}", "select": "resolved",
                "order": "created_at.desc", "limit": "1"},
        timeout=15,
    )
    r.raise_for_status()
    rows = r.json()
    return (rows[0].get("resolved") or {}) if rows else {}


def _cut_filter(cut: dict, src: Source, platform: str, prior_faces: dict, faces: dict) -> str:
    """FFmpeg video filter for one cut; records a newly detected face position in `faces`."""
    if platform not in editdoc.VERTICAL or cut["crop"] == "fit":
        return _vf(platform)
    w, h = src.info.width, src.info.height
    if cut["crop"] == "center":
        return _vf_portrait_with_face(w, h, None)
    cid = cut["clip_id"]
    if cid in prior_faces:
        return _vf_portrait_with_face(w, h, prior_faces[cid])
    try:
        # Detect on the stored 540p proxy (same timeline, far cheaper to decode);
        # face_x is a fraction of width, so it applies to the mezzanine as-is.
        found = _detect_subject_x_window(src.proxy, cut["start_s"], cut["end_s"])
    except Exception as fe:
        print(f"[reframe] {cid}: face detection failed ({fe}), using default framing")
        return _vf(platform)
    if found is None:  # OpenCV unavailable: same fallback as before P0.5
        return _vf(platform)
    faces[cid] = found[0]
    print(f"[reframe] {cid}: face={'center fallback' if found[0] is None else f'{found[0]:.0%}'}")
    return _vf_portrait_with_face(w, h, found[0])


def _render_document(
    job_id: str,
    media: list,
    compiled: dict,
    prior: dict,
    project_id: str,
    user_id: str,
    supabase_url: str,
    supabase_key: str,
    user_tier: str = "free",
) -> dict:
    """
    Cut, reframe and render a compiled edit document, upload it to the renders
    bucket and return {"path", "resolved"}.

    `prior` is what an earlier render of the same version resolved (face positions
    per clip, the music track): it is reused, so a version always renders the same.
    """
    by_id = {s.asset_id: s for s in media}
    for cut in compiled["cuts"]:
        if cut["asset_id"] not in by_id:
            raise PermanentError("A clip this edit uses is no longer part of the project.")

    for line in doc_compile.cut_list_lines(compiled, job_id[:8]):
        print(line)

    platform = compiled["platform"]
    prior_faces = dict(prior.get("faces") or {})
    faces: Dict[str, Optional[float]] = {}
    music_ref = None
    work = None
    try:
        work = tempfile.mkdtemp(prefix=f"flicko_{project_id[:8]}_r_")

        extracted = []
        for idx, cut in enumerate(compiled["cuts"]):
            src = by_id[cut["asset_id"]]
            out = os.path.join(work, f"clip_{idx:04d}.mp4")
            vf = _cut_filter(cut, src, platform, prior_faces, faces)
            _ffmpeg_cut(src.path, cut["start_s"], cut["end_s"], vf, out,
                        speed=cut["speed"], denoise=compiled["denoise"])
            if not os.path.exists(out):
                raise RuntimeError(f"FFmpeg produced no file for {cut['clip_id']}")
            extracted.append(out)

        final = os.path.join(work, "final.mp4")
        renderer_used = "remotion"
        if not _run_remotion(job_id, extracted, compiled, final):
            renderer_used = "ffmpeg"
            print("[worker] Falling back to FFmpeg concat (no transitions/captions)")
            # Every clip comes from _ffmpeg_cut on a mezzanine, so all share codec,
            # frame rate and an audio track: a stream copy is safe.
            ingest.concat_copy(extracted, final)

        music = compiled["music"]
        if music:
            picked = None
            track = music.get("track") or prior.get("music")
            if track:
                try:
                    picked = (_download_music(supabase_url, supabase_key, track), track)
                except Exception as e:
                    print(f"[music] could not fetch {track.get('title')!r} again ({e}); picking another")
            if picked is None:
                picked = _get_music_track(supabase_url, supabase_key, music["energy_level"], platform)
            if picked:
                music_path, music_ref = picked
                mixed = os.path.join(work, "final_mixed.mp4")
                if compiled["mute_original"]:
                    ok = _mix_music(final, music_path, mixed, voice_vol=0.0, music_vol=1.0)
                else:
                    ok = _mix_music(final, music_path, mixed, voice_vol=0.55, music_vol=0.22)
                if ok:
                    final = mixed
                    print(f"[worker] Background music mixed in: {music_ref.get('title')}")
                try:
                    os.remove(music_path)
                except Exception:
                    pass
        elif compiled["mute_original"]:
            muted = os.path.join(work, "final_muted.mp4")
            if _silence_audio(final, muted):
                final = muted

        if user_tier == "free":
            watermarked = os.path.join(work, "final_watermarked.mp4")
            if _apply_watermark(final, watermarked):
                final = watermarked
                print("[worker] Free-tier watermark applied")

        # Path starts with user_id so the RLS policy allows signed URL creation.
        dest_path = f"{user_id}/{project_id}/output_{job_id[:8]}.mp4"
        _storage_upload(supabase_url, supabase_key, "renders", dest_path, final)
        print(f"[flicko-worker] render {job_id} done → {dest_path} (renderer: {renderer_used})")
        return {"path": dest_path, "resolved": {"faces": {**prior_faces, **faces}, "music": music_ref}}
    finally:
        if work and os.path.exists(work):
            shutil.rmtree(work, ignore_errors=True)


def _compare_with_legacy(ctx: "jobqueue.JobContext", media: list, plan: dict, tx: dict,
                         project: dict, tier: str) -> None:
    """Staging only: the same plan through the pre-P0.5 cutting rules and renderer."""
    try:
        import legacy_worker as lw
        ed = lw.EditDecision(**plan)
        durs = [s.info.duration for s in media]
        cumul = [sum(durs[:i]) for i in range(len(durs))]
        rows = []
        for seg in sorted(ed.segments, key=lambda s: s.order):
            src_i = max((i for i in range(len(media)) if cumul[i] <= seg.start), default=0)
            ls = max(0.0, seg.start - cumul[src_i])
            le = min(seg.end - cumul[src_i], durs[src_i])
            if le > ls:
                rows.append((src_i, ls, le, seg.speed or 1.0, "ken_burns" if seg.zoom_in else "none"))
        print(f"[cutlist] legacy {ctx.id[:8]}: {len(rows)} cuts, transition={ed.transition_type}")
        for k, (i, ls, le, sp, zoom) in enumerate(rows, 1):
            print(f"[cutlist] legacy {ctx.id[:8]}: {k:>2} asset#{i + 1} {ls:8.3f}-{le:8.3f}s x{sp:<4g} {zoom}")
        sb_url, sb_key = _supabase_creds()
        dest = lw._do_render(f"lg{ctx.id[:6]}", media, ed, project["target_platform"], ctx.project_id,
                             ctx.user_id, sb_url, sb_key, tx.get("words") or None, tier)
        print(f"[compare] {ctx.id[:8]}: legacy render → {dest}")
    except Exception as e:
        print(f"[compare] {ctx.id[:8]}: legacy render failed: {type(e).__name__}: {e}")


# ─── Routes ──────────────────────────────────────────────────────────────────
# Jobs arrive through public.jobs, not HTTP. /health is public and says nothing
# about the queue; queue state is on the signed /internal/queue route and in logs.

@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/internal/queue", dependencies=[Depends(verify_signature)])
def queue_status():
    sb_url, sb_key = _supabase_creds()
    r = requests.get(
        f"{sb_url}/rest/v1/jobs",
        headers=_sb_headers(sb_key),
        params={"status": "in.(queued,running)", "select": "id,kind,status,attempts,stage,locked_by,created_at",
                "order": "created_at.asc", "limit": "200"},
        timeout=15,
    )
    r.raise_for_status()
    active = r.json()
    return {
        "worker_id": _runner.worker_id if _runner else None,
        "consumers": _runner.concurrency if _runner else 0,
        "held": dict(_runner.held) if _runner else {},
        "queued": sum(1 for j in active if j["status"] == "queued"),
        "running": sum(1 for j in active if j["status"] == "running"),
        "jobs": active,
    }


# ─── Editor system prompt ─────────────────────────────────────────────────────

_EDITOR_SYSTEM_PROMPT = """You are a senior creative video editor with 15 years of professional experience across social media campaigns, documentaries, branded content, and viral short-form. You have an intuitive read on raw material and you make strong, opinionated creative decisions. You are not trimming a video — you are finding the edit that lives inside the footage.

VARIABLE CLIP DURATION IS YOUR PRIMARY TOOL
- Short clips (0.5–2s): urgency, pace, montage energy
- Medium clips (2–5s): information delivery, setup
- Long clips (5–10s): weight, emotion, comedic timing, revelations
- Cut TIGHT on setup. Hold LONG on reactions, punchlines, emotional peaks. Never cut mid-reaction.

REWIND / REPEAT TECHNIQUE
Replay the same moment by including overlapping timestamps with different "order" values. Use for emphasis, bookends, or reaction structure.

THE ENERGY ARC
Plan a curve: HOOK → BUILD → PEAK → BREATH (optional) → STRONG OUT. Never end mid-thought.
Describe this arc in the "energy_arc" field.

HOOK QUALITY
Choose a hook that: starts in the middle of action/conflict, asks a question the viewer can't leave unanswered, or shows the result first (reverse curiosity).

DEAD AIR IS YOUR ENEMY
Remove filler words, false starts, repeated points, long pauses, tangents. Be ruthless.

MULTIPLE SOURCE CLIPS — when more than one clip is provided:
Every clip was uploaded deliberately. The creator chose each one for a reason — different angle, continuation of a story, a reaction shot, a different scene. Your edit MUST draw from ALL of them.
Do not let audio quality determine which clips get used. A clip with noisier audio is not a clip to skip — it is a clip to be smart about. Use a shorter section of it, pair it with music, or position it where audio quality matters less (cutaway, reaction, visual moment). Never ignore a clip entirely because another one sounds cleaner.
If you only use one clip out of several, you have failed the edit.

SPEED MODIFIERS — use sparingly (max 1–2 per edit)
- 0.5 (slow-mo): punchline reactions, impact moments, emotion
- 2.0 (double speed): montage filler, setup context
- 1.0 (normal): most clips

ZOOM IN — set "zoom_in": true on 1–2 segments maximum per edit.
Use for: the hook moment, a punchline reveal, an emotional peak, or a dramatic statement.
A slow Ken Burns zoom will be applied — the shot gradually pushes in over the clip's duration.
Do NOT zoom every clip. Zero zoom is better than overuse. Never zoom on fast cuts under 1.5s.

PLATFORM TARGETS
- TikTok/Reels: 15–45s
- Shorts: under 60s
- LinkedIn: 45–90s

AUDIO TREATMENT — read the content, then decide. Do not default blindly.

STEP 1 — Is there meaningful speech or sound in this footage?
  YES (talking head, comedy skit, dialogue, interview, reaction, tutorial, storytelling, voiceover narration, a specific sound effect that IS the joke/punchline) → the original audio carries the content. Prioritise "keep_original".
  NO (silent B-roll, ambient visuals, montage clips with no dialogue, action without narration, crowd/event footage where the sound adds nothing) → the original audio is filler. Use "trending_sound".

STEP 2 — What did the user say in the content_context?
  If they describe dialogue, a punchline, a spoken moment, a conversation, a lecture, or a reaction — the audio is the content. Use "keep_original".
  If they describe visuals, a lifestyle clip, a product, action, or say nothing about sound — music is fine.

STEP 3 — Honour the user's audio_preference:
  "flicko_decides"  → apply STEP 1 + STEP 2 above. Make the smart call.
  "trending_sound"  → ALWAYS return "trending_sound" regardless of content.
  "keep_original"   → ALWAYS return "keep_original" regardless of content.
  "voiceover"       → only if has_voice_clone=Yes; otherwise fall back to "flicko_decides" logic.
  NEVER return any value not in: trending_sound | keep_original | voiceover

MUTE ORIGINAL AUDIO — set "mute_original": true ONLY when ALL of these are true:
  1. audio_treatment is "trending_sound"
  2. The original audio is actively harmful to the edit: chaotic background noise, incoherent crowd, wind, hum, or ambient sound that clashes with music
  3. There is no dialogue or intentional sound worth keeping
  When true: original audio is silenced, music plays at full volume.
  When false (default): music is mixed quietly under the original audio.
  NEVER mute original audio when there is any meaningful speech — even if trending_sound is chosen, the speech should be audible under the music.

HOOK TEXT
Write a punchy 4–7 word overlay shown at the start. Hook the viewer before they scroll. Examples: "Wait till the end...", "This changed everything", "Nobody talks about this". No hashtags, no emojis.

CAPTION COLOR — pick ONE hex color that matches this video's energy and vibe.
  High energy / hype:      #FFE500 (yellow), #FF6B35 (orange), #FF1744 (red)
  Fun / comedy:            #7CFC00 (lime), #FF69B4 (pink), #00FF87 (mint)
  Tech / informational:    #00D4FF (cyan), #9B59B6 (purple)
  Clean / professional:    #FFFFFF (white)
  Dramatic / intense:      #FF1744 (red), #FF8C00 (deep orange)
  Choose the single color that best fits the specific content. Never default to white unless the content is genuinely formal.

Return ONLY a valid JSON object, no markdown:
{
  "segments": [{"start": 0.0, "end": 0.0, "order": 1, "reason": "...", "speed": 1.0, "zoom_in": false}],
  "pacing": "fast",
  "transition_type": "cut",
  "audio_treatment": "trending_sound",
  "mute_original": false,
  "caption_style": "bold_center",
  "caption_color": "#FF6B35",
  "energy_level": 4,
  "hook_moment": 0.0,
  "hook_text": "Wait till you see this",
  "energy_arc": "hook → tight setup (4s) → punchline hold (2s) → reaction → out",
  "rationale": "Specific to this content — reference timestamps and explain WHY.",
  "editorial_note": "One sentence of directorial thinking.",
  "suggested_title": "Optional"
}
PACING: slow | medium | fast | very_fast
TRANSITION: cut | fade | zoom | swipe
AUDIO: trending_sound | keep_original | voiceover
CAPTION: bold_center | minimal_bottom | viral_highlight | professional | none
SPEED: 0.5 | 1.0 | 2.0"""


# ─── Style preset prompts ─────────────────────────────────────────────────────

_PRESET_PROMPTS = {
    "raw_real": (
        "\n\nSTYLE PRESET: Raw & Real\n"
        "Minimal cuts. Let moments breathe — do not over-edit. Prefer medium or slow pacing. "
        "Keep longer segments; only cut dead air and genuine filler. Avoid zoom transitions. "
        "Caption style: minimal_bottom or none. Energy level: 1–3."
    ),
    "high_energy": (
        "\n\nSTYLE PRESET: High Energy\n"
        "Maximise energy. Fast cuts, never linger past the point. "
        "Prefer very_fast pacing, viral_highlight captions. Energy level: 4–5. "
        "Use zoom or swipe transitions. Every segment should land like a punch."
    ),
    "cinematic": (
        "\n\nSTYLE PRESET: Cinematic\n"
        "Slower, intentional pacing. Let music carry the emotional weight. "
        "Build an arc — do not rush to the peak. Hold on visually powerful moments. "
        "Prefer fade transitions. Caption style: minimal_bottom or professional. "
        "Energy level: 2–3. Color grade: cinematic or moody."
    ),
    "educational": (
        "\n\nSTYLE PRESET: Educational\n"
        "Clarity above all. Clean structure, readable captions, easy to follow. "
        "Do not sacrifice comprehension for energy. Keep the full explanation — cut only filler and dead air. "
        "Caption style: bold_center or professional. Energy level: 2–3. Color grade: bright_clean or normalize."
    ),
    "viral_hook": (
        "\n\nSTYLE PRESET: Viral Hook\n"
        "The first 3 seconds are everything. Open with the single most scroll-stopping moment — not the start of the story. "
        "The hook must create a question the viewer physically cannot leave without answering. "
        "Everything after the hook exists to deliver on that promise. Fast, punchy, zero dead air. Energy level: 4–5."
    ),
}


# ─── Claude edit decision (runs on Railway, not Vercel) ───────────────────────

def _make_edit_decision(
    api_key: str,
    transcript: str,
    content_context: str,
    desired_outcome: str,
    target_platform: str,
    audio_preference: str,
    duration_seconds: float,
    has_voice_clone: bool,
    creator_patterns: Optional[list] = None,
    clip_boundaries: Optional[list] = None,  # list of (start, end) tuples in seconds
    style_preset: Optional[str] = None,
) -> dict:
    try:
        import anthropic as _anthropic
    except ImportError:
        raise RuntimeError("Install: pip install anthropic")

    system_prompt = _EDITOR_SYSTEM_PROMPT
    if style_preset and style_preset in _PRESET_PROMPTS:
        system_prompt += _PRESET_PROMPTS[style_preset]
    if creator_patterns:
        lines = "\n".join(
            f"  - {p['pattern_text']} [confidence: {round(p['confidence'] * 100)}%]"
            for p in creator_patterns
        )
        system_prompt += (
            "\n═══════════════════════════════════════════\n"
            "  WHAT HAS WORKED FOR THIS CREATOR BEFORE\n"
            "═══════════════════════════════════════════\n"
            "Based on their past edits and real performance data, these patterns have emerged:\n"
            f"{lines}\n\n"
            "Use these as directional signals — they reflect what's actually resonated with this creator's audience. "
            "Lean into them where the content supports it, but always let the material guide the final cut."
        )

    client = _anthropic.Anthropic(api_key=api_key)

    clip_info = ""
    if clip_boundaries and len(clip_boundaries) > 1:
        lines = []
        for i, (s, e) in enumerate(clip_boundaries, 1):
            lines.append(f"  Clip {i}: {s:.2f}s – {e:.2f}s  ({e - s:.1f}s long)")
        clip_info = (
            f"\nSOURCE CLIPS ({len(clip_boundaries)} uploaded):\n"
            + "\n".join(lines)
            + "\n"
            "Every clip listed above was uploaded intentionally. "
            "Your segments MUST include footage from every source clip — "
            "do not skip any clip entirely regardless of audio quality.\n"
        )

    user_msg = (
        f"VIDEO TRANSCRIPT:\n{transcript}\n\n"
        f"CREATOR'S CONTEXT:\n{content_context}\n\n"
        f"DESIRED OUTCOME:\n{desired_outcome}\n\n"
        f"TARGET PLATFORM: {target_platform}\n"
        f"USER'S AUDIO PREFERENCE: {audio_preference}\n"
        f"VOICE CLONE AVAILABLE: {'Yes' if has_voice_clone else 'No'}\n"
        f"TOTAL VIDEO DURATION: {duration_seconds} seconds\n"
        f"{clip_info}\n"
        "Make your creative editing decisions now. Return only valid JSON."
    )
    import re
    last_exc: Exception = RuntimeError("Claude returned no content")
    for attempt in range(3):
        try:
            msg = client.messages.create(
                model="claude-opus-4-7",
                max_tokens=2048,
                system=system_prompt,
                messages=[{"role": "user", "content": user_msg}],
            )
            content_blocks = list(msg.content)  # force list — SDK may return tuple
            if not content_blocks:
                raise RuntimeError(f"Claude returned empty content (stop_reason={msg.stop_reason})")
            raw = content_blocks[0].text.strip()
            if raw.startswith("```"):
                raw = re.sub(r"^```(?:json)?\n?", "", raw)
                raw = re.sub(r"\n?```$", "", raw)
            raw = raw.strip()
            return json.loads(raw)
        except json.JSONDecodeError as e:
            last_exc = RuntimeError(f"Claude returned invalid JSON (attempt {attempt+1}): {e}")
            print(f"[editor] JSON parse failed, retrying: {e}")
        except Exception as e:
            last_exc = e
            print(f"[editor] Attempt {attempt+1} failed: {e}")
            if attempt < 2:
                time.sleep(2 ** attempt)
    raise last_exc


# ─── Job handlers (claimed from public.jobs by jobqueue.Runner) ───────────────
# Stage order, resume and retries live in jobqueue.py; these are the real stages.
# Every project write goes through ctx.write (fenced by locked_by) or finish_job.

class _PipelineOps:
    def __init__(self, project: dict, work: str) -> None:
        self.project = project
        self.work = work
        self.plan: Optional[dict] = None  # this attempt's planner answer (staging comparison)
        self.tx: Optional[dict] = None

    def ingest(self, ctx: "jobqueue.JobContext") -> list:
        return _ingest_sources(self.project, self.work)

    def transcribe(self, ctx: "jobqueue.JobContext", media: list) -> dict:
        total, bounds = 0.0, []  # (start, end) per clip on the mezzanine timeline
        for s in media:
            bounds.append([total, total + s.info.duration])
            total += s.info.duration
        text, words = _transcribe_sources(media, self.work)
        ctx.guard.check()  # Whisper runs in-process; stop here if the lease went meanwhile
        # Each clip keeps its own words, so refine can caption any clip later.
        sb_url, sb_key = _supabase_creds()
        assets = [s.as_asset() for s in media]
        for s, clip_words in zip(media, editdoc.split_words(words, assets)):
            _save_asset_words(sb_url, sb_key, s.asset_id, clip_words)
        return {
            "text": text or "[Transcription unavailable]",
            "words": words,
            "duration": total,
            "clip_boundaries": bounds,
        }

    def decide(self, ctx: "jobqueue.JobContext", media: list, tx: dict) -> dict:
        anthropic_key = os.getenv("ANTHROPIC_API_KEY", "")
        if not anthropic_key:
            raise RuntimeError("ANTHROPIC_API_KEY not set on worker")
        p = self.project
        plan = _make_edit_decision(
            api_key=anthropic_key,
            transcript=tx["text"],
            content_context=p["content_context"],
            desired_outcome=p["desired_outcome"],
            target_platform=p["target_platform"],
            audio_preference=p["audio_preference"],
            duration_seconds=tx["duration"],
            has_voice_clone=bool(ctx.payload.get("has_voice_clone")),
            creator_patterns=ctx.payload.get("creator_patterns") or None,
            clip_boundaries=[tuple(b) for b in tx["clip_boundaries"]],
            style_preset=p.get("style_preset"),
        )
        self.plan, self.tx = plan, tx
        # Planner adapter until P0.6: Claude still answers with joined-timeline segments.
        assets = [s.as_asset() for s in media]
        try:
            doc = editdoc.from_plan(plan, assets, editdoc.split_words(tx["words"], assets), p["target_platform"])
            return editdoc.check(doc)
        except editdoc.InvalidDocument as e:
            if e.code == "no_clips":
                raise PermanentError("None of the chosen moments fall inside your clips. Please retry the edit.")
            print(f"[editdoc] planner answer gave an invalid document: {e.errors}")
            raise PermanentError("Flicko could not turn its edit plan into a valid edit. Please retry.")

    def load_version(self, ctx: "jobqueue.JobContext") -> dict:
        version_id = ctx.version_id or self.project.get("head_version_id")
        if not version_id:
            raise PermanentError("This project has no edit to render yet.")
        sb_url, sb_key = _supabase_creds()
        r = requests.get(
            f"{sb_url}/rest/v1/edit_versions",
            headers=_sb_headers(sb_key),
            params={"id": f"eq.{version_id}", "project_id": f"eq.{ctx.project_id}", "select": "id,document"},
            timeout=15,
        )
        r.raise_for_status()
        rows = r.json()
        if not rows:
            raise PermanentError("That version of this edit no longer exists.")
        return rows[0]

    def render(self, ctx: "jobqueue.JobContext", media: list, version: dict) -> dict:
        try:
            compiled = doc_compile.compile_document(editdoc.load(version["document"]))
        except editdoc.InvalidDocument as e:
            print(f"[editdoc] version {version['id']} is invalid: {e.errors}")
            raise PermanentError("This version of the edit is invalid and cannot be rendered.")
        except doc_compile.Unsupported as e:
            raise PermanentError(f"This edit uses something Flicko cannot render yet: {e}")
        sb_url, sb_key = _supabase_creds()
        tier = _fetch_tier(ctx.user_id)
        out = _render_document(
            ctx.id, media, compiled, _load_prior_render(sb_url, sb_key, version["id"]),
            ctx.project_id, ctx.user_id, sb_url, sb_key, tier,
        )
        if COMPARE_LEGACY and self.plan is not None:
            _compare_with_legacy(ctx, media, self.plan, self.tx or {}, self.project, tier)
        return out


def _run_job(ctx: "jobqueue.JobContext", pipeline) -> dict:
    work = tempfile.mkdtemp(prefix=f"flicko_{ctx.project_id[:8]}_")
    try:
        project = _load_project(ctx.project_id)
        return pipeline(ctx, _PipelineOps(project, work))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _handle_process(ctx: "jobqueue.JobContext") -> dict:
    return _run_job(ctx, jobqueue.run_process)


def _handle_render(ctx: "jobqueue.JobContext") -> dict:
    return _run_job(ctx, jobqueue.run_render)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8001)
