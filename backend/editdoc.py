"""
Edit document helpers for the worker (roadmap P0.5).

The document's shape is defined once, in schema/edit-document.v1.json; the
Pydantic models in edit_document.py are generated from it (CI fails if they are
stale). This module adds what JSON Schema cannot say:

  upgrade(doc)            bring an older document to the current schema_version
  validate(doc)           structural (Pydantic, strict) + semantic rules; returns errors
  check(doc)              validate(), raising InvalidDocument on the first error
  from_plan(...)          the planner's segment list -> a document (temporary, see below)
  split_words(...)        joined-timeline transcript words -> per-asset frames

The semantic rules mirror frontend/lib/edit-document/validate.ts; both run the
shared cases in schema/fixtures/edit-document.v1.json in CI.
"""

from __future__ import annotations

import copy
import json
import math
from typing import Any, Dict, Iterable, List, Optional

FPS = 30
CURRENT_VERSION = 1
HOOK_FRAMES = 75          # FlickoVideo HOOK_DURATION
TRANSITION_FRAMES = 9     # FlickoVideo TRANSITION_FRAMES
VERTICAL = ("tiktok", "reels", "shorts")


class InvalidDocument(ValueError):
    def __init__(self, errors: List[Dict[str, str]]):
        self.errors = errors
        first = errors[0] if errors else {"code": "schema", "path": "", "message": "invalid"}
        super().__init__(f"{first['code']} at {first['path'] or '/'}: {first['message']}")

    @property
    def code(self) -> str:
        return self.errors[0]["code"] if self.errors else "schema"


def frames(seconds: float) -> int:
    """Seconds -> nearest frame, rounding halves up (same as Math.round in the TS adapter)."""
    return int(math.floor(seconds * FPS + 0.5))


# ─── upgrade ──────────────────────────────────────────────────────────────────

# schema_version -> function returning the document at schema_version + 1.
# Empty while v1 is the only version; v2 adds UPGRADES[1].
UPGRADES: Dict[int, Any] = {}


def upgrade(doc: Dict[str, Any]) -> Dict[str, Any]:
    """Return `doc` at CURRENT_VERSION. Never mutates the input."""
    v = doc.get("schema_version") if isinstance(doc, dict) else None
    if not isinstance(v, int) or isinstance(v, bool) or v < 1 or v > CURRENT_VERSION:
        raise InvalidDocument([{"code": "version", "path": "/schema_version",
                                "message": f"unsupported schema_version {v!r}"}])
    out = copy.deepcopy(doc)
    while out["schema_version"] < CURRENT_VERSION:
        out = UPGRADES[out["schema_version"]](out)
    return out


# ─── validation ───────────────────────────────────────────────────────────────

def _err(code: str, path: str, message: str) -> Dict[str, str]:
    return {"code": code, "path": path, "message": message}


def structural_errors(doc: Any) -> List[Dict[str, str]]:
    from pydantic import ValidationError
    import edit_document

    try:
        # JSON mode: strict types, but enum strings and nested dicts validate as JSON would.
        edit_document.EditDocument.model_validate_json(json.dumps(doc, allow_nan=False), strict=True)
    except (TypeError, ValueError) as e:
        if not isinstance(e, ValidationError):
            return [_err("schema", "", f"not JSON: {e}")]
        return [_err("schema", "/" + "/".join(str(p) for p in x["loc"]), x["msg"]) for x in e.errors()]
    # datamodel-codegen gives required-but-nullable keys a None default; the schema
    # (and the TS validator) require the key itself.
    audio = doc["audio"]
    if "music" not in audio:
        return [_err("schema", "/audio/music", "Field required")]
    if isinstance(audio["music"], dict) and "track" not in audio["music"]:
        return [_err("schema", "/audio/music/track", "Field required")]
    return []


def semantic_errors(doc: Dict[str, Any]) -> List[Dict[str, str]]:
    """Rules beyond the schema. Assumes `doc` passed structural validation."""
    errors: List[Dict[str, str]] = []
    assets = {}
    for i, a in enumerate(doc["assets"]):
        if a["id"] in assets:
            errors.append(_err("duplicate_id", f"/assets/{i}/id", f"asset {a['id']} listed twice"))
        assets[a["id"]] = a

    seen_ids: Dict[str, str] = {}

    def claim(id_: str, path: str) -> None:
        if id_ in seen_ids:
            errors.append(_err("duplicate_id", path, f"id {id_!r} also used at {seen_ids[id_]}"))
        else:
            seen_ids[id_] = path

    tracks = doc["tracks"]
    sequences = [i for i, t in enumerate(tracks) if t["layout"] == "sequence"]
    if sequences != [0]:
        errors.append(_err("main_track", "/tracks",
                           "tracks[0] must be the only {type: video, layout: sequence} track"))

    clip_ids = set()
    used_assets = set()
    for ti, t in enumerate(tracks):
        claim(t["id"], f"/tracks/{ti}/id")
        if t["layout"] == "sequence":
            for ci, c in enumerate(t["clips"]):
                p = f"/tracks/{ti}/clips/{ci}"
                claim(c["id"], p + "/id")
                clip_ids.add(c["id"])
                a = assets.get(c["asset_id"])
                if a is None:
                    errors.append(_err("unknown_asset", p + "/asset_id", f"asset {c['asset_id']} is not in assets"))
                else:
                    used_assets.add(c["asset_id"])
                if c["in"] >= c["out"]:
                    errors.append(_err("in_not_before_out", p, f"in {c['in']} must be before out {c['out']}"))
                elif a is not None and c["out"] > a["duration_frames"]:
                    errors.append(_err("out_of_range", p + "/out",
                                       f"out {c['out']} is past the asset's {a['duration_frames']} frames"))
                if ci == 0 and ti == 0 and "transition_in" in c:
                    errors.append(_err("transition_first", p + "/transition_in", "the first clip has no transition in"))
        else:
            for ii, item in enumerate(t["items"]):
                p = f"/tracks/{ti}/items/{ii}"
                claim(item["id"], p + "/id")
                is_text = "kind" in item
                if t["type"] == "text" and not is_text or t["type"] in ("music", "sfx") and is_text or t["type"] == "video":
                    errors.append(_err("track_item_type", p, f"a {t['type']} track cannot hold this item"))
                if not is_text and item["in"] >= item["out"]:
                    errors.append(_err("in_not_before_out", p, f"in {item['in']} must be before out {item['out']}"))

    # Text anchors need every clip id, so check them after the loop.
    for ti, t in enumerate(tracks):
        if t["layout"] != "free":
            continue
        for ii, item in enumerate(t["items"]):
            if "kind" not in item:
                continue
            p = f"/tracks/{ti}/items/{ii}"
            if ("start" in item) == ("anchor" in item):
                errors.append(_err("text_position", p, "give exactly one of start or anchor"))
            if "anchor" in item and item["anchor"]["clip_id"] not in clip_ids:
                errors.append(_err("unknown_id", p + "/anchor/clip_id", f"no clip {item['anchor']['clip_id']!r}"))

    words = doc["captions"]["words"]
    word_ids = set()
    for wi, w in enumerate(words):
        p = f"/captions/words/{wi}"
        claim(w["id"], p + "/id")
        word_ids.add(w["id"])
        a = assets.get(w["asset_id"])
        if a is None:
            errors.append(_err("unknown_asset", p + "/asset_id", f"asset {w['asset_id']} is not in assets"))
        elif w["asset_id"] not in used_assets:
            errors.append(_err("caption_asset_unused", p + "/asset_id", "no clip uses this word's asset"))
        if w["end_frame"] < w["frame"]:
            errors.append(_err("word_frames", p, "end_frame is before frame"))
        elif a is not None and w["end_frame"] > a["duration_frames"]:
            errors.append(_err("out_of_range", p, f"word runs past the asset's {a['duration_frames']} frames"))
    for hi, h in enumerate(doc["captions"].get("hidden") or []):
        if h not in word_ids:
            errors.append(_err("unknown_id", f"/captions/hidden/{hi}", f"no caption word {h!r}"))
    return errors


def validate(doc: Any) -> List[Dict[str, str]]:
    """All errors: structural first; semantic rules only run on a structurally valid document."""
    errs = structural_errors(doc)
    return errs if errs else semantic_errors(doc)


def check(doc: Any) -> Dict[str, Any]:
    errs = validate(doc)
    if errs:
        raise InvalidDocument(errs)
    return doc


def load(doc: Any) -> Dict[str, Any]:
    """Upgrade then validate a stored document."""
    return check(upgrade(doc))


# ─── Planner adapter (temporary: P0.6 makes the planner write documents) ──────
#
# Until P0.6 both planners (the worker's first edit, the frontend's refine) still
# answer with the old segment list on the joined timeline of all clips. These
# turn that answer into a document. frontend/lib/edit-document/plan.ts holds the
# same logic for refine; the shared case in schema/fixtures/plan.v1.json keeps them equal.

def split_words(words: Iterable[Dict[str, Any]], assets: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """Joined-timeline words {word, start, end} (seconds) -> per asset [{text, frame, end_frame}]."""
    out: List[List[Dict[str, Any]]] = [[] for _ in assets]
    starts, acc = [], 0
    for a in assets:
        starts.append(acc)
        acc += a["duration_frames"]
    for w in words:
        f = frames(w["start"])
        i = max((k for k in range(len(assets)) if starts[k] <= f), default=0)
        dur = assets[i]["duration_frames"]
        frame = min(max(f - starts[i], 0), dur)
        end = min(max(frames(w["end"]) - starts[i], frame), dur)
        out[i].append({"text": str(w.get("word", "")).strip(), "frame": frame, "end_frame": end})
    return out


_CAPTION_STYLES = ("bold_center", "minimal_bottom", "viral_highlight", "professional", "none")
_TRANSITIONS = ("cut", "fade", "zoom", "swipe")
_PACING = ("slow", "medium", "fast", "very_fast")


def _clamp_int(v: Any, lo: int, hi: int, default: int) -> int:
    """Numbers only (as the TS adapter): truncate toward zero, then clamp."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return default
    return max(lo, min(hi, int(v)))


def _color(v: Any) -> str:
    s = str(v or "")
    ok = len(s) == 7 and s[0] == "#" and all(ch in "0123456789abcdefABCDEF" for ch in s[1:])
    return s.upper() if ok else "#FFFFFF"


def _opt_text(notes: Dict[str, Any], key: str, value: Any, limit: int) -> None:
    if isinstance(value, str) and value.strip():
        notes[key] = value.strip()[:limit]


def from_plan(
    plan: Dict[str, Any],
    assets: List[Dict[str, Any]],
    asset_words: List[List[Dict[str, Any]]],
    platform: str,
) -> Dict[str, Any]:
    """
    Build a document from the planner's answer.

    assets: [{id, duration_frames, source_fps, has_audio}] in upload order.
    asset_words: per asset, [{text, frame, end_frame}] on that asset's timeline.
    A segment is placed on the clip where it starts and stops at that clip's end,
    as the renderer has always done; segments that end up empty are dropped.
    """
    starts, acc = [], 0
    for a in assets:
        starts.append(acc)
        acc += a["duration_frames"]

    transition = plan.get("transition_type") if plan.get("transition_type") in _TRANSITIONS else "cut"
    vertical = platform in VERTICAL
    clips: List[Dict[str, Any]] = []
    for seg in sorted(plan.get("segments") or [], key=lambda s: s.get("order", 0)):
        gs, ge = frames(float(seg["start"])), frames(float(seg["end"]))
        i = max((k for k in range(len(assets)) if starts[k] <= gs), default=0)
        a = assets[i]
        in_ = max(0, gs - starts[i])
        out = min(ge - starts[i], a["duration_frames"])
        if out <= in_:
            continue
        speed = seg.get("speed") or 1.0
        clip: Dict[str, Any] = {
            "id": f"c{len(clips) + 1}",
            "asset_id": a["id"],
            "in": in_,
            "out": out,
            "speed": max(0.25, min(4.0, float(speed))),
            "zoom": "ken_burns" if seg.get("zoom_in") else "none",
            "crop": {"mode": "face" if vertical else "fit"},
        }
        if clips:
            clip["transition_in"] = {"type": transition, "frames": 0 if transition == "cut" else TRANSITION_FRAMES}
        reason = str(seg.get("reason") or "").strip()
        if reason:
            clip["meta"] = {"reason": reason[:2000]}
        clips.append(clip)
    if not clips:
        raise InvalidDocument([{"code": "no_clips", "path": "/tracks/0/clips",
                                "message": "None of the chosen moments fall inside your clips."}])

    used = {c["asset_id"] for c in clips}
    words = []
    for i, a in enumerate(assets):
        if a["id"] not in used:
            continue
        for n, w in enumerate(asset_words[i] if i < len(asset_words) else []):
            words.append({"id": f"a{i}w{n}", "text": w["text"][:200], "asset_id": a["id"],
                          "frame": w["frame"], "end_frame": w["end_frame"]})

    energy = _clamp_int(plan.get("energy_level"), 1, 5, 3)
    tracks: List[Dict[str, Any]] = [{"id": "main", "type": "video", "layout": "sequence", "clips": clips}]
    hook = str(plan.get("hook_text") or plan.get("suggested_title") or "").strip()
    if hook:
        tracks.append({"id": "text", "type": "text", "layout": "free", "items": [
            {"id": "hook", "kind": "hook", "text": hook[:200], "duration": HOOK_FRAMES, "start": 0}]})

    notes: Dict[str, Any] = {
        "pacing": plan.get("pacing") if plan.get("pacing") in _PACING else "medium",
        "energy_level": energy,
        "rationale": str(plan.get("rationale") or "")[:5000],
    }
    _opt_text(notes, "editorial_note", plan.get("editorial_note"), 2000)
    _opt_text(notes, "energy_arc", plan.get("energy_arc"), 2000)
    _opt_text(notes, "suggested_title", plan.get("suggested_title"), 300)
    _opt_text(notes, "content_type", plan.get("content_type"), 64)

    music = plan.get("audio_treatment") in ("trending_sound", "flicko_decides")
    return {
        "schema_version": CURRENT_VERSION,
        "fps": FPS,
        "canvas": {"width": 1080 if vertical else 1920, "height": 1920 if vertical else 1080, "platform": platform},
        "assets": [{"id": a["id"], "duration_frames": a["duration_frames"],
                    "source_fps": a["source_fps"], "has_audio": a["has_audio"]} for a in assets],
        "tracks": tracks,
        "captions": {
            "style": plan.get("caption_style") if plan.get("caption_style") in _CAPTION_STYLES else "bold_center",
            "color": _color(plan.get("caption_color")),
            "words": words,
            "hidden": [],
        },
        "audio": {
            "original": {"mute": bool(plan.get("mute_original")) and music, "denoise": True},
            "music": {"energy_level": energy, "track": None} if music else None,
        },
        "notes": notes,
    }
