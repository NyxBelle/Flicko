"""
Edit document -> render instructions (roadmap P0.5). Pure: no I/O, no FFmpeg.

compile_document(doc) returns the cut list (one cut per clip, in source frames on
its asset's mezzanine) plus everything the renderer needs: caption phrases on the
output timeline, transition, hook text, music and audio settings. The worker
turns that into FFmpeg cuts and FlickoVideo props; tests check it against the
old segment-based render without running either.

v1 renders what the old pipeline rendered. Reserved parts of the schema
(per-cut transitions, speed ramps, crop keyframes, grades, music and SFX on
free tracks, overlay video, a hook placed anywhere but the opening) are refused
with Unsupported, so a version never renders differently from what it says.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

FPS = 30
HOOK_FRAMES = 75
MAX_CAPTION_WORDS = 4


class Unsupported(ValueError):
    """The document asks for something the v1 renderer cannot do. Safe to show to the user."""


def out_frames(n_source_frames: int, speed: float) -> int:
    """On-screen length of a clip: source frames / speed, rounded halves up, at least 1."""
    return max(1, int(math.floor(n_source_frames / speed + 0.5)))


def _refuse_reserved(doc: Dict[str, Any], clips: List[Dict[str, Any]]) -> None:
    if (doc.get("grade") or {}).get("preset", "none") != "none":
        raise Unsupported("Colour grades are not rendered yet.")
    music = doc["audio"]["music"]
    if music is not None and "gain_db" in music:
        raise Unsupported("Music volume changes are not rendered yet.")
    for t in doc["tracks"][1:]:
        if t["type"] != "text" and t["items"]:
            raise Unsupported(f"{t['type'].capitalize()} tracks are not rendered yet.")
    for c in clips:
        if "speed_ramp" in c:
            raise Unsupported("Speed ramps are not rendered yet.")
        if c["crop"].get("keyframes"):
            raise Unsupported("Hand-placed crops are not rendered yet.")
    kinds = {c["transition_in"]["type"] for c in clips[1:] if "transition_in" in c}
    if len(kinds) > 1:
        raise Unsupported("Different transitions between clips are not rendered yet.")


def _hook(doc: Dict[str, Any], starts: Dict[str, int]) -> str:
    items = [i for t in doc["tracks"][1:] if t["type"] == "text" for i in t["items"]]
    if not items:
        return ""
    if len(items) > 1:
        raise Unsupported("Only one text overlay is rendered yet.")
    item = items[0]
    start = item["start"] if "start" in item else starts[item["anchor"]["clip_id"]] + item["anchor"]["offset"]
    if start != 0 or item["duration"] != HOOK_FRAMES:
        raise Unsupported("Text is only rendered as the opening hook yet.")
    return item["text"]


def group_phrases(words: List[Dict[str, Any]], max_words: int = MAX_CAPTION_WORDS) -> List[Dict[str, Any]]:
    """
    Output-timeline words {word, start, end} (fractional frames) -> FlickoVideo captions.
    Same grouping as before P0.5: up to 4 words, a phrase also ends at . ! ? ,
    """
    phrases, buf = [], []

    def flush() -> None:
        phrases.append({
            "text": " ".join(x["word"] for x in buf),
            "startFrame": int(math.floor(buf[0]["start"])),
            "endFrame": int(math.floor(buf[-1]["end"])),
            "words": [{"word": x["word"], "startFrame": int(math.floor(x["start"]))} for x in buf],
        })

    for w in words:
        buf.append(w)
        if len(buf) >= max_words or w["word"].endswith((".", "!", "?", ",")):
            flush()
            buf = []
    if buf:
        flush()
    return phrases


def compile_document(doc: Dict[str, Any]) -> Dict[str, Any]:
    """`doc` must already be upgraded and valid (editdoc.load)."""
    clips = doc["tracks"][0]["clips"]
    _refuse_reserved(doc, clips)
    asset_index = {a["id"]: i for i, a in enumerate(doc["assets"])}

    cuts, starts, offset = [], {}, 0
    for c in clips:
        n = out_frames(c["out"] - c["in"], c["speed"])
        cuts.append({
            "clip_id": c["id"],
            "asset_id": c["asset_id"],
            "asset_index": asset_index[c["asset_id"]],
            "in": c["in"],
            "out": c["out"],
            "start_s": c["in"] / FPS,
            "end_s": c["out"] / FPS,
            "speed": c["speed"],
            "zoom": c["zoom"],
            "crop": c["crop"]["mode"],
            "out_start": offset,
            "out_frames": n,
        })
        starts[c["id"]] = offset
        offset += n

    captions = doc["captions"]
    hidden = set(captions.get("hidden") or [])
    by_asset: Dict[str, List[Dict[str, Any]]] = {}
    for w in captions["words"]:
        if w["id"] not in hidden:
            by_asset.setdefault(w["asset_id"], []).append(w)
    out_words = []
    for cut in cuts:
        for w in by_asset.get(cut["asset_id"], []):
            if cut["in"] <= w["frame"] < cut["out"]:
                s = cut["out_start"] + (w["frame"] - cut["in"]) / cut["speed"]
                e = cut["out_start"] + (min(w["end_frame"], cut["out"]) - cut["in"]) / cut["speed"]
                out_words.append({"word": w["text"], "start": s, "end": max(s, e)})

    transitions = [c["transition_in"]["type"] for c in clips[1:] if "transition_in" in c]
    audio = doc["audio"]
    return {
        "fps": FPS,
        "width": doc["canvas"]["width"],
        "height": doc["canvas"]["height"],
        "platform": doc["canvas"]["platform"],
        "cuts": cuts,
        "duration_frames": offset,
        "transition": transitions[0] if transitions else "cut",
        "captions": group_phrases(out_words) if captions["style"] != "none" else [],
        "caption_style": captions["style"],
        "caption_color": captions["color"],
        "hook_text": _hook(doc, starts),
        "music": audio["music"],
        "mute_original": audio["original"]["mute"],
        "denoise": audio["original"]["denoise"],
    }


def remotion_props(compiled: Dict[str, Any], clip_names: List[str]) -> Dict[str, Any]:
    """FlickoVideo props for the cut files `clip_names` (one per cut, same order)."""
    return {
        "clips": [
            {"id": cut["clip_id"], "name": name, "durationInFrames": cut["out_frames"],
             "zoomIn": cut["zoom"] == "ken_burns"}
            for cut, name in zip(compiled["cuts"], clip_names)
        ],
        "captions": compiled["captions"],
        "captionStyle": compiled["caption_style"],
        "transitionType": compiled["transition"],
        "hookText": compiled["hook_text"],
        "captionColor": compiled["caption_color"],
        "width": compiled["width"],
        "height": compiled["height"],
    }


def cut_list_lines(compiled: Dict[str, Any], label: Optional[str] = None) -> List[str]:
    """Human-readable cut list for logs and the staging comparison."""
    head = f"[cutlist] {label}: " if label else "[cutlist] "
    lines = [f"{head}{len(compiled['cuts'])} cuts, {compiled['duration_frames']} frames, "
             f"transition={compiled['transition']}"]
    for k, c in enumerate(compiled["cuts"], 1):
        lines.append(
            f"{head}{k:>2} asset#{c['asset_index'] + 1} {c['start_s']:8.3f}-{c['end_s']:8.3f}s "
            f"x{c['speed']:<4g} -> {c['out_frames']} frames {c['zoom']} {c['crop']}")
    return lines
