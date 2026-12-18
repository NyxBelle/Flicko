"""
Tests for backend/ingest.py.

Pure-function tests always run. The FFmpeg tests generate small synthetic clips
(mixed sizes, frame rates, rotation, missing audio) and skip when ffmpeg is not
installed; CI installs it.

Run: cd backend && python -m pytest tests -q
"""

import os
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ingest  # noqa: E402
from ingest import IngestError, MediaInfo  # noqa: E402

HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
needs_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")


# ─── parse_probe ──────────────────────────────────────────────────────────────

def _probe(video=None, audio=True, duration="10.0"):
    streams = []
    if video is not None:
        streams.append({"codec_type": "video", **video})
    if audio:
        streams.append({"codec_type": "audio", "codec_name": "aac"})
    return {"format": {"duration": duration}, "streams": streams}


def test_parse_basic_landscape():
    info = ingest.parse_probe(_probe({
        "codec_name": "h264", "width": 1920, "height": 1080,
        "avg_frame_rate": "30/1", "r_frame_rate": "30/1", "pix_fmt": "yuv420p",
    }))
    assert info.has_video and info.has_audio
    assert (info.width, info.height, info.rotation) == (1920, 1080, 0)
    assert info.fps == 30 and not info.is_vfr and not info.is_hdr
    assert info.duration == 10.0


def test_parse_rotation_from_side_data_swaps_dimensions():
    info = ingest.parse_probe(_probe({
        "width": 1920, "height": 1080, "avg_frame_rate": "30/1", "r_frame_rate": "30/1",
        "side_data_list": [{"side_data_type": "Display Matrix", "rotation": -90}],
    }))
    assert info.rotation == 270
    assert (info.width, info.height) == (1080, 1920)


def test_parse_rotation_from_legacy_tag():
    info = ingest.parse_probe(_probe({
        "width": 1280, "height": 720, "tags": {"rotate": "90"},
        "avg_frame_rate": "30/1", "r_frame_rate": "30/1",
    }))
    assert info.rotation == 90 and (info.width, info.height) == (720, 1280)


def test_parse_detects_vfr():
    info = ingest.parse_probe(_probe({
        "width": 1080, "height": 1920,
        "avg_frame_rate": "1772/61", "r_frame_rate": "30/1",  # ~29.05 avg: phone VFR
    }))
    assert info.is_vfr


def test_parse_ntsc_rate_is_not_vfr():
    info = ingest.parse_probe(_probe({
        "width": 1920, "height": 1080,
        "avg_frame_rate": "30000/1001", "r_frame_rate": "30000/1001",
    }))
    assert abs(info.fps - 29.97) < 0.01 and not info.is_vfr


def test_parse_hdr():
    info = ingest.parse_probe(_probe({
        "width": 3840, "height": 2160, "color_transfer": "arib-std-b67",
        "avg_frame_rate": "60/1", "r_frame_rate": "60/1",
    }))
    assert info.is_hdr


def test_parse_audio_only_and_cover_art():
    assert not ingest.parse_probe(_probe(None)).has_video
    cover = ingest.parse_probe(_probe({"width": 600, "height": 600, "disposition": {"attached_pic": 1}}))
    assert not cover.has_video


def test_parse_duration_falls_back_to_stream():
    data = _probe({"width": 640, "height": 360, "duration": "4.5"}, duration="N/A")
    assert ingest.parse_probe(data).duration == 4.5


def test_parse_rate_edge_cases():
    assert ingest._parse_rate("0/0") == 0.0
    assert ingest._parse_rate("") == 0.0
    assert ingest._parse_rate("25") == 25.0


# ─── target_size / filters / commands ─────────────────────────────────────────

@pytest.mark.parametrize("w,h,expected", [
    (3840, 2160, (1920, 1080)),
    (2160, 3840, (1080, 1920)),
    (1280, 720, (1280, 720)),      # never upscale
    (1081, 1921, (1080, 1920)),    # even dimensions
    (4000, 4000, (1920, 1920)),
])
def test_target_size(w, h, expected):
    assert ingest.target_size(w, h) == expected


def test_target_size_rejects_zero():
    with pytest.raises(IngestError):
        ingest.target_size(0, 1080)


def _info(**kw):
    base = dict(duration=5.0, has_video=True, has_audio=True, width=1920, height=1080, fps=30.0)
    base.update(kw)
    return MediaInfo(**base)


def test_video_filter_sdr():
    vf = ingest.build_video_filter(_info())
    assert vf == "scale=1920:1080:flags=lanczos,setsar=1,fps=30,format=yuv420p"


def test_video_filter_hdr_and_fallback():
    info = _info(color_transfer="smpte2084", width=3840, height=2160)
    assert ingest.build_video_filter(info).startswith("zscale=")
    assert "zscale" not in ingest.build_video_filter(info, hdr=False)


def test_normalise_cmd_adds_silence_when_no_audio():
    cmd = ingest.build_normalise_cmd("in.mov", "out.mp4", _info(has_audio=False))
    assert "anullsrc=channel_layout=stereo:sample_rate=48000" in " ".join(cmd)
    assert cmd[cmd.index("-map", cmd.index("-map") + 1) + 1] == "1:a:0"
    assert "-shortest" in cmd


def test_normalise_cmd_with_audio_uses_source_track():
    cmd = ingest.build_normalise_cmd("in.mov", "out.mp4", _info())
    assert "anullsrc" not in " ".join(cmd)
    assert "0:a:0" in cmd
    assert cmd[-1] == "out.mp4"


def test_concat_list_escapes_quotes():
    text = ingest.build_concat_list(["/tmp/it's.mp4"])
    assert text == "file '/tmp/it'\\''s.mp4'\n"


# ─── FFmpeg integration ───────────────────────────────────────────────────────

def _make_clip(path, size, rate, seconds, audio=True, rotate=None):
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
           "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={rate}:duration={seconds}"]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=44100:duration={seconds}"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast"]
    if audio:
        cmd += ["-c:a", "aac"]
    if rotate is None:
        cmd.append(path)
        subprocess.run(cmd, check=True)
        return
    # Like a phone recording: stored landscape, with a display matrix saying "rotate".
    # FFmpeg 6+ sets the matrix with -display_rotation on an input during a stream copy;
    # older builds use the legacy rotate tag.
    plain = path + ".plain.mp4"
    cmd.append(plain)
    subprocess.run(cmd, check=True)
    r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-display_rotation", str(rotate),
                        "-i", plain, "-c", "copy", path])
    if r.returncode != 0:
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", plain, "-c", "copy",
                        "-metadata:s:v:0", f"rotate={rotate}", path], check=True)


@needs_ffmpeg
def test_normalise_mixed_clips_then_concat_copy(tmp_path):
    specs = [
        ("a.mp4", "1280x720", 25, 2.0, True),
        ("b.mp4", "720x1280", 60, 1.5, False),   # portrait, high fps, no audio
        ("c.mp4", "640x480", 24, 1.0, True),
    ]
    mezz, total = [], 0.0
    for name, size, rate, secs, audio in specs:
        src = str(tmp_path / name)
        _make_clip(src, size, rate, secs, audio=audio)
        dst = str(tmp_path / f"n_{name}")
        info = ingest.normalise(src, dst)
        assert info.has_audio, "mezzanine must always carry audio"
        assert abs(info.fps - 30) < 0.01
        assert abs(info.duration - secs) < 0.1
        mezz.append(dst)
        total += info.duration

    joined = str(tmp_path / "joined.mp4")
    ingest.concat_copy(mezz, joined)
    out = ingest.probe(joined)
    assert out.has_video and out.has_audio
    assert abs(out.duration - total) < 0.15

    wav = str(tmp_path / "a.wav")
    ingest.make_audio_proxy(joined, wav)
    assert ingest.probe(wav).has_audio

    proxy = str(tmp_path / "proxy.mp4")
    ingest.make_video_proxy(mezz[0], proxy)
    p = ingest.probe(proxy)
    assert p.height == ingest.PROXY_HEIGHT and not p.has_audio
    assert abs(p.duration - specs[0][3]) < 0.1


@needs_ffmpeg
def test_normalise_applies_rotation(tmp_path):
    src = str(tmp_path / "rot.mp4")
    _make_clip(src, "640x360", 30, 1.0, rotate=90)
    if ingest.probe(src).rotation == 0:
        pytest.skip("this ffmpeg build does not write rotation metadata")
    info = ingest.normalise(src, str(tmp_path / "rot_n.mp4"))
    assert (info.width, info.height, info.rotation) == (360, 640, 0)


@needs_ffmpeg
def test_normalise_rejects_audio_only(tmp_path):
    src = str(tmp_path / "audio.m4a")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                    "-i", "sine=duration=1", "-c:a", "aac", src], check=True)
    with pytest.raises(IngestError, match="no video"):
        ingest.normalise(src, str(tmp_path / "x.mp4"), label="Clip 2")


@needs_ffmpeg
def test_probe_rejects_garbage(tmp_path):
    bad = tmp_path / "bad.mp4"
    bad.write_bytes(b"not a video at all")
    with pytest.raises(IngestError):
        ingest.probe(str(bad))
