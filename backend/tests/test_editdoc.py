"""
Edit document tests (roadmap P0.5): shared fixtures through the Pydantic + semantic
validator, upgrade, the planner adapter, and the compiler against the cutting
rules the worker used before P0.5 (copied below as the reference).
"""

import copy
import json
import math
import os
import sys

import pytest

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, ".."))

import doc_compile  # noqa: E402
import editdoc  # noqa: E402

SCHEMA_DIR = os.path.join(HERE, "..", "..", "schema")


def _read(name):
    with open(os.path.join(SCHEMA_DIR, name), encoding="utf-8") as f:
        return json.load(f)


FX = _read("fixtures/edit-document.v1.json")
PLANS = _read("fixtures/plan.v1.json")


def apply_patch(base, patch):
    doc = copy.deepcopy(base)
    for op in patch:
        parts = [p.replace("~1", "/").replace("~0", "~") for p in op["path"].split("/")[1:]]
        last = parts.pop()
        parent = doc
        for p in parts:
            parent = parent[int(p)] if isinstance(parent, list) else parent[p]
        if op["op"] == "move_first_to_end":
            arr = parent[last]
            arr.append(arr.pop(0))
        elif op["op"] == "remove":
            if isinstance(parent, list):
                parent.pop(int(last))
            else:
                del parent[last]
        elif op["op"] == "add" and isinstance(parent, list):
            if last == "-":
                parent.append(op["value"])
            else:
                parent.insert(int(last), op["value"])
        elif op["op"] in ("add", "replace"):
            if isinstance(parent, list):
                parent[int(last)] = op["value"]
            else:
                parent[last] = op["value"]
        else:
            raise AssertionError(f"unknown op {op['op']}")
    return doc


# ─── Shared validator fixtures ────────────────────────────────────────────────

@pytest.mark.parametrize("case", FX["valid"], ids=lambda c: c["name"])
def test_valid_documents(case):
    assert editdoc.validate(apply_patch(FX["base"], case["patch"])) == []


@pytest.mark.parametrize("case", FX["invalid"], ids=lambda c: c["name"])
def test_invalid_documents(case):
    codes = [e["code"] for e in editdoc.validate(apply_patch(FX["base"], case["patch"]))]
    assert case["code"] in codes, codes


@pytest.mark.parametrize("case", FX["upgrade"], ids=lambda c: c["name"])
def test_upgrade(case):
    doc = apply_patch(FX["base"], case["patch"])
    if case.get("code"):
        with pytest.raises(editdoc.InvalidDocument) as e:
            editdoc.upgrade(doc)
        assert e.value.code == case["code"]
    else:
        out = editdoc.upgrade(doc)
        assert out == doc and out is not doc


def test_upgrade_runs_registered_steps(monkeypatch):
    """The upgrade loop calls each step in order; v1 has none, so fake a v0 -> v1 step."""
    seen = []

    def step(d):
        seen.append(d["schema_version"])
        return {**d, "schema_version": d["schema_version"] + 1, "upgraded": True}

    monkeypatch.setattr(editdoc, "CURRENT_VERSION", 2)
    monkeypatch.setitem(editdoc.UPGRADES, 1, step)
    out = editdoc.upgrade(FX["base"])
    assert seen == [1] and out["schema_version"] == 2 and out["upgraded"]


def test_check_raises_first_error():
    bad = apply_patch(FX["base"], [{"op": "replace", "path": "/tracks/0/clips/0/out", "value": 30}])
    with pytest.raises(editdoc.InvalidDocument) as e:
        editdoc.check(bad)
    assert e.value.code == "in_not_before_out"


# ─── Planner adapter ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("case", PLANS["cases"], ids=lambda c: c["name"])
def test_from_plan(case):
    doc = editdoc.from_plan(case["plan"], case["assets"], case["asset_words"], case["platform"])
    assert doc == case["expected"]
    assert editdoc.validate(doc) == []


def test_from_plan_with_no_usable_segment_is_refused():
    case = PLANS["cases"][1]
    plan = {**case["plan"], "segments": [{"start": 100.0, "end": 100.01, "order": 1}]}
    with pytest.raises(editdoc.InvalidDocument) as e:
        editdoc.from_plan(plan, case["assets"], case["asset_words"], case["platform"])
    assert e.value.code == "no_clips"


def test_split_words_assigns_each_word_to_its_clip():
    assets = PLANS["cases"][0]["assets"]  # 300 + 150 frames
    words = [
        {"word": " Hello", "start": 1.0, "end": 1.33},
        {"word": "edge", "start": 9.96, "end": 10.2},  # starts in clip 1, ends in clip 2
        {"word": "wow", "start": 10.5, "end": 11.0},
    ]
    out = editdoc.split_words(words, assets)
    assert out[0] == [{"text": "Hello", "frame": 30, "end_frame": 40},
                      {"text": "edge", "frame": 299, "end_frame": 300}]
    assert out[1] == [{"text": "wow", "frame": 15, "end_frame": 30}]


# ─── Compiler vs the pre-P0.5 render ──────────────────────────────────────────

def legacy_cuts(decision, src_durs):
    """The segment cutting from _do_render before P0.5 (seconds on the joined timeline)."""
    cumul, acc = [], 0.0
    for d in src_durs:
        cumul.append(acc)
        acc += d
    out = []
    for seg in sorted(decision["segments"], key=lambda s: s["order"]):
        gs, ge = seg["start"], seg["end"]
        src_i = max((i for i in range(len(src_durs)) if cumul[i] <= gs), default=0)
        ls = max(0.0, gs - cumul[src_i])
        le = min(ge - cumul[src_i], src_durs[src_i])
        if le <= ls:
            continue
        out.append({"src": src_i, "ls": ls, "le": le, "speed": seg.get("speed") or 1.0, "seg": seg})
    return out


def legacy_captions(words, cuts, fps=30):
    """remap_words_to_output + _group_to_phrase_captions, with each clip lasting (le - ls) / speed."""
    out_words, t = [], 0.0
    for c in cuts:
        seg, speed = c["seg"], c["speed"]
        for w in words:
            if seg["start"] <= w["start"] < seg["end"]:
                s = t + (w["start"] - seg["start"]) / speed
                e = t + (min(w["end"], seg["end"]) - seg["start"]) / speed
                out_words.append({"word": w["word"], "start": s, "end": max(s, e)})
        t += (c["le"] - c["ls"]) / speed
    phrases, buf = [], []
    for w in out_words:
        buf.append(w)
        if len(buf) >= 4 or w["word"].endswith((".", "!", "?", ",")):
            phrases.append((" ".join(x["word"] for x in buf), int(buf[0]["start"] * fps), int(buf[-1]["end"] * fps)))
            buf = []
    if buf:
        phrases.append((" ".join(x["word"] for x in buf), int(buf[0]["start"] * fps), int(buf[-1]["end"] * fps)))
    return phrases


EQUIV_ASSETS = [
    {"id": "11111111-1111-4111-8111-111111111111", "duration_frames": 600, "source_fps": 30, "has_audio": True},
    {"id": "22222222-2222-4222-8222-222222222222", "duration_frames": 450, "source_fps": 60, "has_audio": True},
    {"id": "33333333-3333-4333-8333-333333333333", "duration_frames": 301, "source_fps": 24, "has_audio": True},
]
EQUIV_WORDS = [  # joined timeline: clip 1 0-20 s, clip 2 20-35 s, clip 3 35-45.03 s
    {"word": w, "start": s, "end": s + 0.4}
    for w, s in [("So", 1.2), ("here's", 1.7), ("the", 2.2), ("thing.", 2.6), ("Nobody", 3.4), ("tells", 3.9),
                 ("you", 4.3), ("this,", 4.7), ("but", 5.3), ("it", 5.8), ("works", 6.2), ("Look", 21.0),
                 ("at", 21.5), ("that!", 22.0), ("Wow", 23.1), ("okay", 36.2), ("last", 36.9), ("one.", 37.4)]
]
EQUIV_PLAN = {
    "segments": [
        {"start": 1.0, "end": 6.7, "order": 1, "reason": "hook", "speed": 1.0},
        {"start": 20.9, "end": 23.6, "order": 2, "reason": "reaction", "speed": 0.5, "zoom_in": True},
        {"start": 3.3, "end": 5.1, "order": 3, "reason": "rewind", "speed": 2.0},
        {"start": 19.5, "end": 21.0, "order": 4, "reason": "crosses a clip boundary"},
        {"start": 36.0, "end": 45.0333, "order": 5, "reason": "runs to the very end"},
    ],
    "pacing": "fast", "transition_type": "zoom", "audio_treatment": "keep_original",
    "caption_style": "bold_center", "caption_color": "#FFFFFF", "energy_level": 4,
    "hook_text": "Nobody tells you this", "rationale": "r",
}


def _compiled():
    words = editdoc.split_words(EQUIV_WORDS, EQUIV_ASSETS)
    doc = editdoc.check(editdoc.from_plan(EQUIV_PLAN, EQUIV_ASSETS, words, "tiktok"))
    return doc, doc_compile.compile_document(doc)


def test_compiled_cuts_match_the_legacy_render_within_a_frame():
    _, compiled = _compiled()
    legacy = legacy_cuts(EQUIV_PLAN, [a["duration_frames"] / 30 for a in EQUIV_ASSETS])
    assert len(compiled["cuts"]) == len(legacy) == 5
    for new, old in zip(compiled["cuts"], legacy):
        assert new["asset_index"] == old["src"]
        assert abs(new["start_s"] - old["ls"]) <= 1 / 30 + 1e-9
        assert abs(new["end_s"] - old["le"]) <= 1 / 30 + 1e-9
        assert new["speed"] == old["speed"]
        assert abs(new["out_frames"] - (old["le"] - old["ls"]) / old["speed"] * 30) <= 1
    assert compiled["transition"] == "zoom"
    assert compiled["hook_text"] == "Nobody tells you this"
    assert [c["zoom"] for c in compiled["cuts"]] == ["none", "ken_burns", "none", "none", "none"]


def test_compiled_captions_match_the_legacy_render_within_a_frame():
    _, compiled = _compiled()
    legacy = legacy_captions(EQUIV_WORDS, legacy_cuts(EQUIV_PLAN, [a["duration_frames"] / 30 for a in EQUIV_ASSETS]))
    new = [(p["text"], p["startFrame"], p["endFrame"]) for p in compiled["captions"]]
    assert [p[0] for p in new] == [p[0] for p in legacy]
    for (_, ns, ne), (_, ls, le) in zip(new, legacy):
        assert abs(ns - ls) <= 1 and abs(ne - le) <= 1


def test_remotion_props_keep_the_old_shape():
    _, compiled = _compiled()
    props = doc_compile.remotion_props(compiled, [f"x_{i}.mp4" for i in range(5)])
    assert set(props) == {"clips", "captions", "captionStyle", "transitionType", "hookText",
                          "captionColor", "width", "height"}
    assert props["clips"][1] == {"id": "c2", "name": "x_1.mp4", "durationInFrames": 162, "zoomIn": True}
    assert (props["width"], props["height"]) == (1080, 1920)


def test_hidden_words_and_no_captions():
    doc, _ = _compiled()
    doc["captions"]["hidden"] = ["a0w0"]
    first = doc_compile.compile_document(doc)["captions"][0]["text"]
    assert not first.startswith("So ")
    doc["captions"]["style"] = "none"
    assert doc_compile.compile_document(doc)["captions"] == []


@pytest.mark.parametrize("patch, message", [
    ([{"op": "replace", "path": "/tracks/0/clips/2/transition_in/type", "value": "fade"}], "transitions"),
    ([{"op": "add", "path": "/tracks/0/clips/0/speed_ramp",
       "value": {"keyframes": [{"frame": 0, "speed": 1}, {"frame": 9, "speed": 2}]}}], "Speed ramps"),
    ([{"op": "add", "path": "/grade", "value": {"preset": "warm"}}], "grades"),
    ([{"op": "replace", "path": "/tracks/1/items/0/start", "value": 30}], "opening hook"),
    ([{"op": "add", "path": "/tracks/-", "value": {"id": "m", "type": "music", "layout": "free", "items": [
        {"id": "m1", "source": {"source": "bucket", "ref": "a.mp3"}, "start": 0, "in": 0, "out": 30}]}}], "Music tracks"),
])
def test_reserved_features_are_refused_not_ignored(patch, message):
    doc, _ = _compiled()
    doc = apply_patch(doc, patch)
    assert editdoc.validate(doc) == []
    with pytest.raises(doc_compile.Unsupported, match=message):
        doc_compile.compile_document(doc)


def test_out_frames_rounds_halves_up():
    assert doc_compile.out_frames(81, 0.5) == 162
    assert doc_compile.out_frames(3, 2.0) == 2  # 1.5 -> 2
    assert doc_compile.out_frames(1, 4.0) == 1
    assert math.isclose(editdoc.frames(9.9), 297)
