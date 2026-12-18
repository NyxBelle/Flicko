# PLACEHOLDER: replaced by the output of datamodel-codegen (see .github/workflows/ci.yml, codegen job).

from __future__ import annotations

from typing import Annotated, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field

Id = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")]
Uuid = Annotated[str, Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")]
Frame = Annotated[int, Field(ge=0)]


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Canvas(_M):
    width: Annotated[int, Field(ge=1)]
    height: Annotated[int, Field(ge=1)]
    platform: Literal["tiktok", "reels", "shorts", "linkedin", "youtube"]


class Asset(_M):
    id: Uuid
    duration_frames: Annotated[int, Field(ge=1)]
    source_fps: Annotated[float, Field(ge=0)]
    has_audio: bool


class CropKeyframe(_M):
    frame: Frame
    x: Annotated[float, Field(ge=0, le=1)]


class Crop(_M):
    mode: Literal["face", "center", "fit"]
    keyframes: Optional[List[CropKeyframe]] = None


class Transition(_M):
    type: Literal["cut", "fade", "zoom", "swipe"]
    frames: Annotated[int, Field(ge=0)]


class SpeedKeyframe(_M):
    frame: Frame
    speed: Annotated[float, Field(ge=0.25, le=4)]


class SpeedRamp(_M):
    keyframes: Annotated[List[SpeedKeyframe], Field(min_length=2)]


class ClipMeta(_M):
    beat_id: Optional[Annotated[str, Field(max_length=64)]] = None
    reason: Optional[Annotated[str, Field(max_length=2000)]] = None


class Clip(_M):
    id: Id
    asset_id: Uuid
    in_: Frame = Field(alias="in")
    out: Frame
    speed: Annotated[float, Field(ge=0.25, le=4)]
    zoom: Literal["none", "ken_burns"]
    crop: Crop
    transition_in: Optional[Transition] = None
    speed_ramp: Optional[SpeedRamp] = None
    meta: Optional[ClipMeta] = None


class SequenceTrack(_M):
    id: Id
    type: Literal["video"]
    layout: Literal["sequence"]
    clips: Annotated[List[Clip], Field(min_length=1)]


class Anchor(_M):
    clip_id: Id
    offset: Frame


class TextItem(_M):
    id: Id
    kind: Literal["hook"]
    text: Annotated[str, Field(min_length=1, max_length=200)]
    duration: Annotated[int, Field(ge=1)]
    start: Optional[Frame] = None
    anchor: Optional[Anchor] = None


class MusicTrackRef(_M):
    source: Literal["jamendo", "bucket"]
    ref: Annotated[str, Field(min_length=1, max_length=2000)]
    title: Optional[Annotated[str, Field(max_length=300)]] = None


class AudioItem(_M):
    id: Id
    source: MusicTrackRef
    start: Frame
    in_: Frame = Field(alias="in")
    out: Frame
    gain_db: Optional[Annotated[float, Field(ge=-60, le=12)]] = None


class FreeTrack(_M):
    id: Id
    type: Literal["text", "music", "sfx", "video"]
    layout: Literal["free"]
    items: List[Union[TextItem, AudioItem]]


class Word(_M):
    id: Id
    text: Annotated[str, Field(max_length=200)]
    asset_id: Uuid
    frame: Frame
    end_frame: Frame


class Captions(_M):
    style: Literal["bold_center", "minimal_bottom", "viral_highlight", "professional", "none"]
    color: Annotated[str, Field(pattern=r"^#[0-9A-Fa-f]{6}$")]
    words: List[Word]
    hidden: Optional[List[Id]] = None


class Original(_M):
    mute: bool
    denoise: bool


class Music(_M):
    energy_level: Annotated[int, Field(ge=1, le=5)]
    track: Optional[MusicTrackRef]
    gain_db: Optional[Annotated[float, Field(ge=-60, le=12)]] = None


class Audio(_M):
    original: Original
    music: Optional[Music]


class Notes(_M):
    pacing: Literal["slow", "medium", "fast", "very_fast"]
    energy_level: Annotated[int, Field(ge=1, le=5)]
    rationale: Annotated[str, Field(max_length=5000)]
    editorial_note: Optional[Annotated[str, Field(max_length=2000)]] = None
    energy_arc: Optional[Annotated[str, Field(max_length=2000)]] = None
    suggested_title: Optional[Annotated[str, Field(max_length=300)]] = None
    content_type: Optional[Annotated[str, Field(max_length=64)]] = None


class Grade(_M):
    preset: Literal["none", "normalize", "warm", "moody", "bright_clean", "cinematic"]


class EditDocument(_M):
    schema_version: Literal[1]
    fps: Literal[30]
    canvas: Canvas
    assets: Annotated[List[Asset], Field(min_length=1)]
    tracks: Annotated[List[Union[SequenceTrack, FreeTrack]], Field(min_length=1)]
    captions: Captions
    audio: Audio
    notes: Notes
    grade: Optional[Grade] = None
