"""
Ingest normalisation for the Flicko worker (roadmap P0.3).

Every uploaded clip is converted to one "mezzanine" format before anything else
touches it:

  * video: H.264 High, yuv420p, constant 30 fps, square pixels, rotation applied,
    long side at most 1920 px, HDR (PQ / HLG) tone-mapped to SDR BT.709
  * audio: AAC 48 kHz stereo, always present (silence when the clip has none),
    padded or trimmed to the video's length

Because every mezzanine shares codec, resolution class, frame rate, time base and
stream layout, clips can be joined with a stream copy, and the timestamps
Whisper and Claude see match the timeline the renderer cuts from.

Analysis work runs on cheap proxies instead of the mezzanine:
  * audio proxy: 16 kHz mono WAV for Whisper
  * video proxy: 540 px tall, same 30 fps timeline, for face detection; stored
    with the mezzanine in Supabase Storage (see flicko_worker._ingest_sources)

The pure functions (parse_probe, target_size, build_normalise_cmd ...) have no
side effects and are unit-tested in backend/tests/test_ingest.py.
"""

from __future__ import annotations

import json
import os
import subprocess

import procs
from dataclasses import dataclass, replace
from typing import List, Optional, Sequence

TARGET_FPS = 30
MAX_LONG_SIDE = 1920
AUDIO_RATE = 48000
PROXY_HEIGHT = 540
WHISPER_RATE = 16000

# Generous ceilings so a corrupt file cannot hang a worker thread forever.
PROBE_TIMEOUT_S = 60
ENCODE_TIMEOUT_S = 45 * 60

HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}

# zscale (libzimg) chain: linearise, map BT.2020 primaries to BT.709, tone-map,
# then back to limited-range BT.709. Debian's ffmpeg is built with libzimg.
_HDR_TO_SDR = (
    "zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
    "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv"
)


class IngestError(Exception):
    """A clip cannot be used. The message is safe to show to the user."""


@dataclass(frozen=True)
class MediaInfo:
    duration: float
    has_video: bool
    has_audio: bool
    width: int = 0           # as displayed, after rotation
    height: int = 0          # as displayed, after rotation
    rotation: int = 0        # degrees, normalised to 0/90/180/270
    fps: float = 0.0         # average frame rate
    is_vfr: bool = False
    codec: str = ""
    pix_fmt: str = ""
    color_transfer: str = ""
    source_fps: float = 0.0  # frame rate of the upload; set on the mezzanine by normalise()

    @property
    def is_hdr(self) -> bool:
        return self.color_transfer in HDR_TRANSFERS


# ─── Pure helpers ─────────────────────────────────────────────────────────────

def _parse_rate(rate: Optional[str]) -> float:
    """'30000/1001' -> 29.97; '0/0', '', None -> 0.0"""
    if not rate:
        return 0.0
    try:
        if "/" in rate:
            num, den = rate.split("/", 1)
            den_f = float(den)
            return float(num) / den_f if den_f else 0.0
        return float(rate)
    except ValueError:
        return 0.0


def _rotation_of(stream: dict) -> int:
    """Rotation from the display matrix side data, or the legacy 'rotate' tag."""
    deg = 0.0
    for sd in stream.get("side_data_list") or []:
        if "rotation" in sd:
            try:
                deg = float(sd["rotation"])
            except (TypeError, ValueError):
                pass
            break
    else:
        tag = (stream.get("tags") or {}).get("rotate")
        if tag is not None:
            try:
                deg = float(tag)
            except ValueError:
                pass
    return int(round(deg)) % 360 // 90 * 90


def parse_probe(data: dict) -> MediaInfo:
    """Build MediaInfo from `ffprobe -show_format -show_streams -of json` output."""
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not (s.get("disposition") or {}).get("attached_pic")), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)

    duration = 0.0
    for candidate in ((data.get("format") or {}).get("duration"),
                      (video or {}).get("duration")):
        try:
            duration = float(candidate)
            if duration > 0:
                break
        except (TypeError, ValueError):
            continue

    if video is None:
        return MediaInfo(duration=duration, has_video=False, has_audio=audio is not None)

    rotation = _rotation_of(video)
    w, h = int(video.get("width") or 0), int(video.get("height") or 0)
    if rotation in (90, 270):
        w, h = h, w

    avg = _parse_rate(video.get("avg_frame_rate"))
    real = _parse_rate(video.get("r_frame_rate"))
    fps = avg or real
    # r_frame_rate is the lowest rate that represents all timestamps; when the
    # average differs noticeably the stream is variable frame rate (common on phones).
    is_vfr = bool(avg and real and abs(avg - real) / real > 0.01)

    return MediaInfo(
        duration=duration,
        has_video=True,
        has_audio=audio is not None,
        width=w,
        height=h,
        rotation=rotation,
        fps=fps,
        is_vfr=is_vfr,
        codec=video.get("codec_name") or "",
        pix_fmt=video.get("pix_fmt") or "",
        color_transfer=video.get("color_transfer") or "",
    )


def _even(n: float) -> int:
    return max(2, int(round(n / 2.0)) * 2)


def target_size(width: int, height: int, max_long: int = MAX_LONG_SIDE) -> tuple:
    """Fit (width, height) inside max_long on the long side, never upscaling; even numbers."""
    if width <= 0 or height <= 0:
        raise IngestError("This clip has no readable picture size.")
    scale = min(1.0, max_long / float(max(width, height)))
    return _even(width * scale), _even(height * scale)


def build_video_filter(info: MediaInfo, hdr: bool = True) -> str:
    w, h = target_size(info.width, info.height)
    parts = []
    if hdr and info.is_hdr:
        parts.append(_HDR_TO_SDR)
    parts += [
        f"scale={w}:{h}:flags=lanczos",
        "setsar=1",
        f"fps={TARGET_FPS}",
        "format=yuv420p",
    ]
    return ",".join(parts)


def build_normalise_cmd(src: str, dst: str, info: MediaInfo, hdr: bool = True) -> List[str]:
    """
    FFmpeg command that turns `src` into a mezzanine at `dst`.

    Rotation is applied by FFmpeg's default autorotate on decode, so the output
    carries no rotation metadata. Audio is resampled, then padded with silence
    and cut at the video's end (-shortest), so both streams have equal length.
    """
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", src]
    if not info.has_audio:
        cmd += ["-f", "lavfi", "-i", f"anullsrc=channel_layout=stereo:sample_rate={AUDIO_RATE}"]
    cmd += [
        "-map", "0:v:0",
        "-map", "0:a:0" if info.has_audio else "1:a:0",
        "-vf", build_video_filter(info, hdr=hdr),
        "-af", f"aresample={AUDIO_RATE}:async=1:first_pts=0,apad",
        "-shortest",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
        "-profile:v", "high", "-g", str(TARGET_FPS * 2),
        "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
        "-c:a", "aac", "-b:a", "192k", "-ar", str(AUDIO_RATE), "-ac", "2",
        "-video_track_timescale", "15360",
        "-map_metadata", "-1",
        "-movflags", "+faststart",
        dst,
    ]
    return cmd


def build_concat_list(paths: Sequence[str]) -> str:
    """Contents of an FFmpeg concat-demuxer list, with quotes in paths escaped."""
    lines = []
    for p in paths:
        safe = os.path.abspath(p).replace("\\", "/").replace("'", "'\\''")
        lines.append(f"file '{safe}'")
    return "\n".join(lines) + "\n"


# ─── FFmpeg runners ───────────────────────────────────────────────────────────

def _run(cmd: List[str], timeout: int = ENCODE_TIMEOUT_S) -> None:
    try:
        r = procs.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{cmd[0]} timed out after {timeout}s")
    if r.returncode != 0:
        raise RuntimeError(f"{cmd[0]} failed ({r.returncode}): {(r.stderr or '')[-600:]}")


def probe(path: str) -> MediaInfo:
    try:
        r = procs.run(
            ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", path],
            capture_output=True, text=True, timeout=PROBE_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        raise IngestError("This clip took too long to read. It may be damaged.")
    if r.returncode != 0:
        raise IngestError("This clip could not be read. It may be damaged or in an unsupported format.")
    try:
        return parse_probe(json.loads(r.stdout or "{}"))
    except json.JSONDecodeError:
        raise IngestError("This clip could not be read. It may be damaged or in an unsupported format.")


def normalise(src: str, dst: str, label: str = "This clip") -> MediaInfo:
    """Convert `src` to a mezzanine at `dst` and return the mezzanine's MediaInfo (source_fps = the upload's rate)."""
    info = probe(src)
    if not info.has_video:
        raise IngestError(f"{label} has no video track.")
    if info.duration <= 0.05:
        raise IngestError(f"{label} is empty or too short to edit.")

    try:
        _run(build_normalise_cmd(src, dst, info))
    except RuntimeError as e:
        if not info.is_hdr:
            raise
        # The tone-mapping filters need libzimg; fall back to a plain conversion.
        print(f"[ingest] HDR tone-map failed, converting without it: {e}")
        _run(build_normalise_cmd(src, dst, info, hdr=False))

    out = probe(dst)
    if not out.has_video or out.duration <= 0:
        raise IngestError(f"{label} could not be converted.")
    print(
        f"[ingest] {os.path.basename(src)}: {info.codec} {info.width}x{info.height}"
        f" rot={info.rotation} {info.fps:.2f}fps{' VFR' if info.is_vfr else ''}"
        f"{' HDR' if info.is_hdr else ''}{'' if info.has_audio else ' no-audio'}"
        f" -> {out.width}x{out.height} {out.duration:.2f}s"
    )
    out = replace(out, source_fps=info.fps)
    return out


def concat_copy(paths: Sequence[str], dst: str) -> None:
    """Join mezzanines without re-encoding. Only valid for files made by normalise()."""
    if len(paths) == 1:
        _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", paths[0], "-c", "copy", dst])
        return
    lst = dst + ".txt"
    with open(lst, "w", encoding="utf-8") as f:
        f.write(build_concat_list(paths))
    try:
        _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
              "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", dst])
    finally:
        try:
            os.remove(lst)
        except OSError:
            pass


def make_audio_proxy(src: str, dst: str) -> None:
    """16 kHz mono WAV for Whisper: smaller to decode, same timeline."""
    _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", src,
          "-vn", "-ac", "1", "-ar", str(WHISPER_RATE), "-c:a", "pcm_s16le", dst])


def make_video_proxy(src: str, dst: str, height: int = PROXY_HEIGHT) -> None:
    """Small, fast-to-seek copy for frame analysis. Same 30 fps timeline as the mezzanine."""
    _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", src,
          "-an", "-vf", f"scale=-2:{height}",
          "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
          "-g", str(TARGET_FPS), dst])
