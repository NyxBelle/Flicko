/* PLACEHOLDER: replaced by the output of `json2ts` (see .github/workflows/ci.yml, codegen job). */

export type Id = string;
export type Uuid = string;
export type Frame = number;

export interface EditDocument {
  schema_version: 1;
  fps: 30;
  canvas: Canvas;
  assets: [Asset, ...Asset[]];
  tracks: [SequenceTrack | FreeTrack, ...(SequenceTrack | FreeTrack)[]];
  captions: Captions;
  audio: Audio;
  notes: Notes;
  grade?: Grade;
}
export interface Canvas {
  width: number;
  height: number;
  platform: "tiktok" | "reels" | "shorts" | "linkedin" | "youtube";
}
export interface Asset {
  id: Uuid;
  duration_frames: number;
  source_fps: number;
  has_audio: boolean;
}
export interface SequenceTrack {
  id: Id;
  type: "video";
  layout: "sequence";
  clips: [Clip, ...Clip[]];
}
export interface Clip {
  id: Id;
  asset_id: Uuid;
  in: Frame;
  out: Frame;
  speed: number;
  zoom: "none" | "ken_burns";
  crop: Crop;
  transition_in?: Transition;
  speed_ramp?: SpeedRamp;
  meta?: ClipMeta;
}
export interface Crop {
  mode: "face" | "center" | "fit";
  keyframes?: CropKeyframe[];
}
export interface CropKeyframe {
  frame: Frame;
  x: number;
}
export interface Transition {
  type: "cut" | "fade" | "zoom" | "swipe";
  frames: number;
}
export interface SpeedRamp {
  keyframes: [{ frame: Frame; speed: number }, { frame: Frame; speed: number }, ...{ frame: Frame; speed: number }[]];
}
export interface ClipMeta {
  beat_id?: string;
  reason?: string;
}
export interface FreeTrack {
  id: Id;
  type: "text" | "music" | "sfx" | "video";
  layout: "free";
  items: (TextItem | AudioItem)[];
}
export interface TextItem {
  id: Id;
  kind: "hook";
  text: string;
  duration: number;
  start?: Frame;
  anchor?: Anchor;
}
export interface Anchor {
  clip_id: Id;
  offset: Frame;
}
export interface AudioItem {
  id: Id;
  source: MusicTrackRef;
  start: Frame;
  in: Frame;
  out: Frame;
  gain_db?: number;
}
export interface MusicTrackRef {
  source: "jamendo" | "bucket";
  ref: string;
  title?: string;
}
export interface Captions {
  style: "bold_center" | "minimal_bottom" | "viral_highlight" | "professional" | "none";
  color: string;
  words: Word[];
  hidden?: Id[];
}
export interface Word {
  id: Id;
  text: string;
  asset_id: Uuid;
  frame: Frame;
  end_frame: Frame;
}
export interface Audio {
  original: { mute: boolean; denoise: boolean };
  music: null | Music;
}
export interface Music {
  energy_level: number;
  track: null | MusicTrackRef;
  gain_db?: number;
}
export interface Notes {
  pacing: "slow" | "medium" | "fast" | "very_fast";
  energy_level: number;
  rationale: string;
  editorial_note?: string;
  energy_arc?: string;
  suggested_title?: string;
  content_type?: string;
}
export interface Grade {
  preset: "none" | "normalize" | "warm" | "moody" | "bright_clean" | "cinematic";
}
