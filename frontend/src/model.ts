/** Runtime shapes of the canonical MediaStudio project (schema_version 1).
 * Python owns validation/semantics; this adapter only reads the JSON snapshot
 * and derives presentation geometry without mutating or rounding frame data.
 */

export interface FrameRate {
  num: number;
  den: number;
}

export interface ProjectSettings {
  width: number;
  height: number;
  frame_rate: FrameRate;
  audio_sample_rate: number;
}

export interface MediaAsset {
  id: string;
  name: string;
  path: string;
  duration_frames: number;
  frame_rate: FrameRate;
  width: number;
  height: number;
  has_audio: boolean;
  kind: "video" | "audio";
}

export interface ClipTransform {
  /** Normalized top-left rectangle on the sequence canvas; full frame = 0,0,1,1. */
  x: number;
  y: number;
  width: number;
  height: number;
}

export const IDENTITY_CLIP_TRANSFORM: ClipTransform = { x: 0, y: 0, width: 1, height: 1 };

export interface Clip {
  id: string;
  name: string;
  asset_id: string;
  timeline_start: number;
  source_in: number;
  source_out: number;
  /** Optional for legacy/demo snapshots; canonical Python clips serialize it explicitly. */
  transform?: ClipTransform;
}

export type TrackKind = "video" | "audio";

export interface Track {
  id: string;
  name: string;
  kind: TrackKind;
  enabled: boolean;
  locked: boolean;
  clips: Clip[];
}

export interface ReservedTransition {
  id: string;
  kind: string;
  from_clip_id: string;
  to_clip_id: string;
  duration_frames: number;
}

export interface Sequence {
  id: string;
  name: string;
  frame_rate: FrameRate;
  width: number;
  height: number;
  audio_sample_rate: number;
  tracks: Track[];
  transitions: ReservedTransition[];
}

export interface CanonicalProject {
  schema: "mediastudio.project";
  schema_version: 1;
  id: string;
  name: string;
  settings: ProjectSettings;
  active_sequence_id: string | null;
  media_assets: MediaAsset[];
  sequences: Sequence[];
}

/** Wrapper emitted verbatim by Python's `TimelineHost.getSnapshot()`. */
export interface TimelineSnapshot {
  schema: "mediastudio.timeline-ui";
  schema_version: 1;
  mode: "read-only-preview";
  revision: number;
  project: CanonicalProject;
  sequence_id: string;
  playhead_frame: number;
  history?: { undo_depth: number; redo_depth: number; can_undo: boolean; can_redo: boolean };
    persistence?: { dirty: boolean; save_available: boolean; file_name: string | null; autosave_status: string; autosave_file: string | null; recovery_available: boolean; error: string | null };
    media_health?: { count: number; missing_assets: { asset_id: string; name: string; path: string; references: number }[] };
}

export interface PreviewPayload {
  frame: number;
  data_url: string;
  width: number;
  height: number;
  ticket?: PreviewTicket;
}

export interface PreviewTicket {
  job_id: number;
  generation: number;
  sequence_id: string;
  revision: number;
  epoch: number;
  frame: number;
  requested_at?: number;
}

export interface PreviewContext {
  pipeline: string;
  status: string;
  generation: number | null;
  revision: number;
  epoch: number | null;
  sequence_id: string;
  worker_available: boolean;
  has_active_session?: boolean;
  activation_pending?: number | null;
}

/** Second validation gate for formal preview frames. Decode has completed before
 * this is called again, so an epoch/context change during decode is rejected. */
export function previewTicketReason(
  preview: PreviewPayload,
  context: PreviewContext | null,
  last: { generation: number; epoch: number; frame: number } | null,
): string | null {
  const ticket = preview.ticket;
  if (!ticket) return null;
  if (!context || context.pipeline !== "formal") return "no_formal_context";
  if (ticket.generation !== context.generation) return "wrong_generation";
  if (ticket.sequence_id !== context.sequence_id) return "wrong_sequence";
  if (ticket.revision !== context.revision) return "wrong_revision";
  if (ticket.epoch !== context.epoch) return "wrong_epoch";
  if (last && last.generation === ticket.generation && last.epoch === ticket.epoch && ticket.frame <= last.frame) return "duplicate_or_older_frame";
  return null;
}

export interface ClipView extends Clip {
  /** Exclusive timeline end: timeline_start + (source_out - source_in), v1 CFR. */
  timelineEnd: number;
  durationFrames: number;
  assetName: string;
  assetPath: string;
  hasAudio: boolean;
  palette: ClipPalette;
  sourceLabel: string;
}

export interface ClipPalette {
  top: string;
  bottom: string;
  border: string;
  accent: string;
  text: string;
  muted: string;
}

export interface TrackView extends Omit<Track, "clips"> {
  /** Zero-based index in the canonical `sequence.tracks` array. */
  sourceIndex: number;
  /** For video: 1 = lowest/base layer; higher numbers composite above. */
  layerIndex: number | null;
  clips: ClipView[];
  rowsLabel: string;
}

export interface DerivedTimeline {
  project: CanonicalProject;
  sequence: Sequence;
  assets: Map<string, MediaAsset>;
  /** Presentation order: topmost video first, then audio tracks. */
  tracks: TrackView[];
  videoTracks: TrackView[];
  audioTracks: TrackView[];
  totalFrames: number;
  fpsNum: number;
  fpsDen: number;
  reservedTransitions: number;
}

export const VIDEO_PALETTES: ClipPalette[] = [
  { top: "#2477d4", bottom: "#1956a3", border: "#79b9ff", accent: "#d9efff", text: "#f7fbff", muted: "#c6ddf6" },
  { top: "#1b8995", bottom: "#12636f", border: "#74d7df", accent: "#c7faf5", text: "#f2feff", muted: "#b9e6e7" },
  { top: "#7655df", bottom: "#5434aa", border: "#b7a2ff", accent: "#e5dcff", text: "#fbf8ff", muted: "#d6cbf1" },
  { top: "#278a67", bottom: "#19644c", border: "#7cdab5", accent: "#b8f5dd", text: "#f4fff9", muted: "#b6dfd0" },
];

export const AUDIO_PALETTES: ClipPalette[] = [
  { top: "#ad6b20", bottom: "#7e4a12", border: "#f0b35e", accent: "#ffe3b8", text: "#fffaf0", muted: "#f2d2a2" },
  { top: "#a24f7c", bottom: "#743153", border: "#ec9bc5", accent: "#ffd2e9", text: "#fff7fb", muted: "#efc0d8" },
  { top: "#3f78b3", bottom: "#295584", border: "#8ec5f5", accent: "#d3ebff", text: "#f7fbff", muted: "#bdd7ec" },
];

type Obj = Record<string, unknown>;

function object(value: unknown, path: string): Obj {
  if (value === null || typeof value !== "object" || Array.isArray(value)) throw new Error(`${path}: expected object`);
  return value as Obj;
}
function array(value: unknown, path: string): unknown[] {
  if (!Array.isArray(value)) throw new Error(`${path}: expected array`);
  return value;
}
function str(value: unknown, path: string): string {
  if (typeof value !== "string") throw new Error(`${path}: expected string`);
  return value;
}
function bool(value: unknown, path: string): boolean {
  if (typeof value !== "boolean") throw new Error(`${path}: expected boolean`);
  return value;
}
function int(value: unknown, path: string): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value)) throw new Error(`${path}: expected safe integer`);
  return value;
}
function finiteNumber(value: unknown, path: string): number {
  if (typeof value !== "number" || !Number.isFinite(value)) throw new Error(`${path}: expected a finite number`);
  return value;
}
function rate(value: unknown, path: string): FrameRate {
  const o = object(value, path);
  const parsed = { num: int(o.num, `${path}.num`), den: int(o.den, `${path}.den`) };
  if (parsed.num <= 0 || parsed.den <= 0) throw new Error(`${path}: expected positive rational`);
  return parsed;
}
function optionalString(value: unknown, path: string): string {
  if (value === null || value === undefined) return "";
  return str(value, path);
}

function parseAsset(value: unknown, path: string): MediaAsset {
  const o = object(value, path);
  return {
    id: str(o.id, `${path}.id`), name: str(o.name, `${path}.name`), path: str(o.path, `${path}.path`),
    duration_frames: int(o.duration_frames, `${path}.duration_frames`),
    frame_rate: rate(o.frame_rate, `${path}.frame_rate`),
    width: int(o.width, `${path}.width`), height: int(o.height, `${path}.height`),
    has_audio: bool(o.has_audio, `${path}.has_audio`),
    kind: o.kind === undefined ? "video" : (o.kind === "video" || o.kind === "audio" ? o.kind : (() => { throw new Error(`${path}.kind: expected video/audio`); })()),
  };
}

function parseClipTransform(value: unknown, path: string): ClipTransform {
  if (value === undefined) return { ...IDENTITY_CLIP_TRANSFORM };
  const t = object(value, path);
  return {
    x: finiteNumber(t.x, `${path}.x`), y: finiteNumber(t.y, `${path}.y`),
    width: finiteNumber(t.width, `${path}.width`), height: finiteNumber(t.height, `${path}.height`),
  };
}

function parseClip(value: unknown, path: string): Clip {
  const o = object(value, path);
  return {
    id: str(o.id, `${path}.id`), name: optionalString(o.name, `${path}.name`), asset_id: str(o.asset_id, `${path}.asset_id`),
    timeline_start: int(o.timeline_start, `${path}.timeline_start`),
    source_in: int(o.source_in, `${path}.source_in`), source_out: int(o.source_out, `${path}.source_out`),
    transform: parseClipTransform(o.transform, `${path}.transform`),
  };
}

function parseTrack(value: unknown, path: string): Track {
  const o = object(value, path);
  const kind = str(o.kind, `${path}.kind`);
  if (kind !== "video" && kind !== "audio") throw new Error(`${path}.kind: expected video/audio`);
  return {
    id: str(o.id, `${path}.id`), name: str(o.name, `${path}.name`), kind,
    enabled: bool(o.enabled, `${path}.enabled`), locked: bool(o.locked, `${path}.locked`),
    clips: array(o.clips, `${path}.clips`).map((v, i) => parseClip(v, `${path}.clips[${i}]`)),
  };
}

function parseSequence(value: unknown, path: string): Sequence {
  const o = object(value, path);
  return {
    id: str(o.id, `${path}.id`), name: str(o.name, `${path}.name`),
    frame_rate: rate(o.frame_rate, `${path}.frame_rate`),
    width: int(o.width, `${path}.width`), height: int(o.height, `${path}.height`),
    audio_sample_rate: int(o.audio_sample_rate, `${path}.audio_sample_rate`),
    tracks: array(o.tracks, `${path}.tracks`).map((v, i) => parseTrack(v, `${path}.tracks[${i}]`)),
    transitions: array(o.transitions, `${path}.transitions`).map((v, i) => {
      const t = object(v, `${path}.transitions[${i}]`);
      return {
        id: str(t.id, `${path}.transitions[${i}].id`), kind: str(t.kind, `${path}.transitions[${i}].kind`),
        from_clip_id: str(t.from_clip_id, `${path}.transitions[${i}].from_clip_id`),
        to_clip_id: str(t.to_clip_id, `${path}.transitions[${i}].to_clip_id`),
        duration_frames: int(t.duration_frames, `${path}.transitions[${i}].duration_frames`),
      };
    }),
  };
}

export function parseTimelineSnapshot(raw: unknown): TimelineSnapshot {
  const root = object(raw, "snapshot");
  if (root.schema !== "mediastudio.timeline-ui" || root.schema_version !== 1) throw new Error("snapshot: unsupported UI contract");
  if (root.mode !== "read-only-preview") throw new Error("snapshot.mode: expected read-only-preview");
  const project = object(root.project, "project");
  if (project.schema !== "mediastudio.project" || project.schema_version !== 1) throw new Error("project: unsupported schema");
  const settings = object(project.settings, "project.settings");
  const active = project.active_sequence_id;
  if (active !== null && typeof active !== "string") throw new Error("project.active_sequence_id: expected string|null");
  const historyRaw = root.history;
  let history: TimelineSnapshot["history"];
  if (historyRaw !== undefined) {
    const h = object(historyRaw, "snapshot.history");
    const undoDepth = int(h.undo_depth, "snapshot.history.undo_depth");
    const redoDepth = int(h.redo_depth, "snapshot.history.redo_depth");
    if (undoDepth < 0 || redoDepth < 0) throw new Error("snapshot.history: depths must be >= 0");
    history = { undo_depth: undoDepth, redo_depth: redoDepth, can_undo: bool(h.can_undo, "snapshot.history.can_undo"), can_redo: bool(h.can_redo, "snapshot.history.can_redo") };
  }
  const parsed: TimelineSnapshot = {
    schema: "mediastudio.timeline-ui", schema_version: 1, mode: "read-only-preview",
    revision: int(root.revision, "snapshot.revision"),
    sequence_id: str(root.sequence_id, "snapshot.sequence_id"),
    playhead_frame: int(root.playhead_frame, "snapshot.playhead_frame"),
    ...(history ? { history } : {}),
    project: {
      schema: "mediastudio.project", schema_version: 1,
      id: str(project.id, "project.id"), name: str(project.name, "project.name"),
      settings: {
        width: int(settings.width, "project.settings.width"), height: int(settings.height, "project.settings.height"),
        frame_rate: rate(settings.frame_rate, "project.settings.frame_rate"),
        audio_sample_rate: int(settings.audio_sample_rate, "project.settings.audio_sample_rate"),
      },
      active_sequence_id: active,
      media_assets: array(project.media_assets, "project.media_assets").map((v, i) => parseAsset(v, `project.media_assets[${i}]`)),
      sequences: array(project.sequences, "project.sequences").map((v, i) => parseSequence(v, `project.sequences[${i}]`)),
    },
  };
  if (root.persistence !== undefined) {
    const p = object(root.persistence, "snapshot.persistence");
    parsed.persistence = {
      dirty: bool(p.dirty, "snapshot.persistence.dirty"), save_available: bool(p.save_available, "snapshot.persistence.save_available"),
      file_name: p.file_name === null ? null : str(p.file_name, "snapshot.persistence.file_name"),
      autosave_status: str(p.autosave_status, "snapshot.persistence.autosave_status"),
      autosave_file: p.autosave_file === null ? null : str(p.autosave_file, "snapshot.persistence.autosave_file"),
      recovery_available: bool(p.recovery_available, "snapshot.persistence.recovery_available"),
      error: p.error === null || p.error === undefined ? null : str(p.error, "snapshot.persistence.error"),
    };
  }
  if (root.media_health !== undefined) {
    const h = object(root.media_health, "snapshot.media_health");
    const missing = array(h.missing_assets, "snapshot.media_health.missing_assets").map((value, index) => {
      const m = object(value, `snapshot.media_health.missing_assets[${index}]`);
      return { asset_id: str(m.asset_id, "missing.asset_id"), name: str(m.name, "missing.name"), path: str(m.path, "missing.path"), references: int(m.references, "missing.references") };
    });
    parsed.media_health = { count: int(h.count, "snapshot.media_health.count"), missing_assets: missing };
  }
  if (parsed.revision < 0) throw new Error("snapshot.revision: must be >= 0");
  if (parsed.playhead_frame < 0) throw new Error("snapshot.playhead_frame: must be >= 0");
  return parsed;
}

export function parsePreview(raw: unknown): PreviewPayload | null {
  if (raw === null || raw === undefined) return null;
  const o = object(raw, "preview");
  if (o.frame === null || o.frame === undefined) return null;
  const prefix = "data:image/png;base64,";
  const url = str(o.data_url, "preview.data_url");
  if (!url.startsWith(prefix)) throw new Error("preview.data_url: expected PNG data URL");
  const parsed: PreviewPayload = {
    frame: int(o.frame, "preview.frame"),
    data_url: url,
    width: int(o.width, "preview.width"),
    height: int(o.height, "preview.height"),
  };
  if (o.ticket !== undefined && o.ticket !== null) {
    const t = object(o.ticket, "preview.ticket");
    const ticket: PreviewTicket = {
      job_id: int(t.job_id, "preview.ticket.job_id"),
      generation: int(t.generation, "preview.ticket.generation"),
      sequence_id: str(t.sequence_id, "preview.ticket.sequence_id"),
      revision: int(t.revision, "preview.ticket.revision"),
      epoch: int(t.epoch, "preview.ticket.epoch"),
      frame: int(t.frame, "preview.ticket.frame"),
    };
    if (typeof t.requested_at === "number" && Number.isFinite(t.requested_at)) ticket.requested_at = t.requested_at;
    if (ticket.frame !== parsed.frame) throw new Error("preview.ticket.frame does not match preview.frame");
    parsed.ticket = ticket;
  }
  return parsed;
}

/** Pure, deterministic presentation adapter. It never mutates canonical data. */
export function deriveTimeline(snapshot: TimelineSnapshot): DerivedTimeline {
  const { project, sequence_id } = snapshot;
  const sequence = project.sequences.find((candidate) => candidate.id === sequence_id);
  if (!sequence) throw new Error(`sequence ${sequence_id}: not found in project`);
  const assets = new Map(project.media_assets.map((asset) => [asset.id, asset]));
  const assetIndex = new Map(project.media_assets.map((asset, index) => [asset.id, index]));
  let totalFrames = 0;
  for (const track of sequence.tracks) {
    for (const clip of track.clips) totalFrames = Math.max(totalFrames, clip.timeline_start + clip.source_out - clip.source_in);
  }
  if (snapshot.playhead_frame > totalFrames) throw new Error("snapshot.playhead_frame: outside derived sequence duration");

  const parsedTracks = sequence.tracks.map((track, sourceIndex): TrackView => {
    const video = track.kind === "video";
    const videoOrdinal = sequence.tracks.filter((candidate, i) => i < sourceIndex && candidate.kind === "video").length;
    const audioOrdinal = sequence.tracks.filter((candidate, i) => i < sourceIndex && candidate.kind === "audio").length;
    const layerIndex = video ? videoOrdinal + 1 : null;
    const clips = track.clips.map((clip): ClipView => {
      const asset = assets.get(clip.asset_id);
      if (!asset) throw new Error(`clip ${clip.id}: unknown asset ${clip.asset_id}`);
      const durationFrames = clip.source_out - clip.source_in;
      if (clip.timeline_start < 0 || durationFrames <= 0) throw new Error(`clip ${clip.id}: invalid frame range`);
      return {
        ...clip,
        timelineEnd: clip.timeline_start + durationFrames,
        durationFrames,
        assetName: asset.name,
        assetPath: asset.path,
        hasAudio: asset.has_audio,
        palette: video
          ? VIDEO_PALETTES[(assetIndex.get(asset.id) ?? 0) % VIDEO_PALETTES.length]
          : AUDIO_PALETTES[(assetIndex.get(asset.id) ?? 0) % AUDIO_PALETTES.length],
        sourceLabel: `SRC ${clip.source_in}–${clip.source_out} · ${durationFrames}f`,
      };
    });
    return {
      ...track, clips, sourceIndex, layerIndex,
      rowsLabel: video ? (layerIndex === 1 ? "BASE LAYER" : `LAYER ${layerIndex}`) : `AUDIO ${audioOrdinal + 1}`,
    };
  });
  const videoTracks = parsedTracks.filter((track) => track.kind === "video").reverse();
  const audioTracks = parsedTracks.filter((track) => track.kind === "audio");
  return {
    project, sequence, assets,
    // Presentation convention: higher video layer at the top of the timeline,
    // then audio lanes below. Canonical storage order is unchanged.
    tracks: [...videoTracks, ...audioTracks],
    videoTracks, audioTracks, totalFrames,
    fpsNum: sequence.frame_rate.num, fpsDen: sequence.frame_rate.den,
    reservedTransitions: sequence.transitions.length,
  };
}
