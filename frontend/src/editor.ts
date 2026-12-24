/** Phase 1.3.2 pure editing commands + reducer over a LOCAL canonical Project copy.
 * Nothing here touches MLT, Qt or the Python snapshot; writeback is Phase 1.3.3. */
import { IDENTITY_CLIP_TRANSFORM, type CanonicalProject, type Clip, type ClipTransform, type Sequence, type TimelineSnapshot, type Track } from "./model";

export type ClipEdit =
  | { type: "moveClip"; clipId: string; timelineStart: number }
  | { type: "trimClipStart"; clipId: string; timelineStart: number }
  | { type: "trimClipEnd"; clipId: string; timelineEnd: number }
  | { type: "deleteClip"; clipId: string; mode?: "lift" | "ripple" }
  | { type: "splitClip"; clipId: string; atFrame: number; newClipId: string }
  | { type: "addClip"; assetId: string; trackId: string; timelineStart: number; newClipId: string }
  | { type: "setClipTransform"; clipId: string; transform: ClipTransform }
  | { type: "moveClips"; clipIds: string[]; deltaFrames: number };

export type EditorState = {
  project: CanonicalProject;
  baseline: CanonicalProject;
  sequenceId: string;
  playheadFrame: number;
  selectedClipIds: string[];
  past: CanonicalProject[];
  future: CanonicalProject[];
  /** While dragging, `base` is the committed project before this uncommitted preview. */
  interaction: { base: CanonicalProject; changed: boolean; blocked: boolean } | null;
  dirty: boolean;
};

export type EditorAction =
  | { type: "selectClip"; clipId: string | null; mode?: "replace" | "toggle" }
  | { type: "setPlayhead"; frame: number }
  | { type: "previewClipEdit"; edit: ClipEdit }
  | { type: "commitClipEdit" }
  | { type: "cancelClipEdit" }
  | { type: "applyClipEdit"; edit: ClipEdit }
  | { type: "undo" }
  | { type: "redo" }
  | { type: "resetFromSnapshot"; snapshot: TimelineSnapshot; preserveSelection?: boolean };

export const MAX_HISTORY = 100;

export function createEditorState(snapshot: TimelineSnapshot): EditorState {
  const project = structuredClone(snapshot.project);
  return {
    project, baseline: structuredClone(snapshot.project), sequenceId: snapshot.sequence_id,
    playheadFrame: snapshot.playhead_frame, selectedClipIds: [], past: [], future: [],
    interaction: null, dirty: false,
  };
}

export function editorSnapshot(state: EditorState): TimelineSnapshot {
  return {
    schema: "mediastudio.timeline-ui", schema_version: 1, mode: "read-only-preview",
    revision: 0, project: state.project, sequence_id: state.sequenceId, playhead_frame: state.playheadFrame,
  };
}

function endOf(clip: Clip): number {
  return clip.timeline_start + clip.source_out - clip.source_in;
}

function sequenceOf(project: CanonicalProject, id: string): Sequence {
  const sequence = project.sequences.find((candidate) => candidate.id === id);
  if (!sequence) throw new Error(`sequence ${id}: missing in editor project`);
  return sequence;
}

export function locateClip(project: CanonicalProject, sequenceId: string, clipId: string): { track: Track; clip: Clip } | null {
  const sequence = sequenceOf(project, sequenceId);
  for (const track of sequence.tracks) {
    const clip = track.clips.find((candidate) => candidate.id === clipId);
    if (clip) return { track, clip };
  }
  return null;
}

/** Shared UI validation mirror of the authoritative addClip command. */
export function validateAddClip(project: CanonicalProject, sequenceId: string, assetId: string, trackId: string, timelineStart: number, newClipId = "preview"): { ok: boolean; code?: string; message?: string } {
  const sequence = project.sequences.find((candidate) => candidate.id === sequenceId);
  if (!sequence) return { ok: false, code: "unknown_sequence", message: "sequence does not exist" };
  const asset = project.media_assets.find((candidate) => candidate.id === assetId);
  if (!asset) return { ok: false, code: "unknown_asset", message: "asset is no longer in the library" };
  const track = sequence.tracks.find((candidate) => candidate.id === trackId);
  if (!track) return { ok: false, code: "unknown_track", message: "drop target track does not exist" };
  if (track.locked) return { ok: false, code: "track_locked", message: "track is locked; unlock it before adding clips" };
  if (asset.frame_rate.num !== sequence.frame_rate.num || asset.frame_rate.den !== sequence.frame_rate.den) return { ok: false, code: "frame_rate_mismatch", message: `asset is ${asset.frame_rate.num}/${asset.frame_rate.den} fps, sequence is ${sequence.frame_rate.num}/${sequence.frame_rate.den} fps (no conform in v1)` };
  if (track.kind === "audio" && !asset.has_audio) return { ok: false, code: "audio_track_without_audio", message: "this video asset has no embedded audio stream for an audio track" };
  if (track.kind === "video" && asset.kind === "audio") return { ok: false, code: "video_track_without_video", message: "audio-only asset cannot be placed on a video track" };
  if (!Number.isFinite(timelineStart) || !Number.isInteger(timelineStart) || timelineStart < 0) return { ok: false, code: "invalid_frame", message: "drop frame must be a non-negative integer" };
  if (!newClipId || project.sequences.some((seq) => seq.tracks.some((t) => t.clips.some((c) => c.id === newClipId)))) return { ok: false, code: "duplicate_clip_id", message: "new clip id must be unique" };
  const end = timelineStart + asset.duration_frames;
  const overlap = track.clips.find((clip) => clip.timeline_start < end && endOf(clip) > timelineStart);
  if (overlap) return { ok: false, code: "clip_overlap", message: `drop overlaps “${overlap.name || overlap.id}” at f${overlap.timeline_start}–${endOf(overlap)}` };
  return { ok: true };
}

export type AssetPlacementMode = "playhead" | "append";
export type AssetPlacement =
  | { ok: true; trackId: string; trackName: string; timelineStart: number; durationFrames: number }
  | { ok: false; code: string; message: string };

/** Choose a deterministic destination for one-click library placement.
 * Playhead uses the first compatible unlocked canonical track that can fit the
 * full asset at that frame. Append uses the compatible unlocked track with the
 * latest current end (ties use canonical order). Disabled tracks are eligible;
 * locked tracks are never selected. */
export function planAssetPlacement(
  project: CanonicalProject, sequenceId: string, assetId: string,
  playheadFrame: number, mode: AssetPlacementMode, newClipId = "preview",
): AssetPlacement {
  const sequence = project.sequences.find((candidate) => candidate.id === sequenceId);
  if (!sequence) return { ok: false, code: "unknown_sequence", message: "sequence does not exist" };
  const asset = project.media_assets.find((candidate) => candidate.id === assetId);
  if (!asset) return { ok: false, code: "unknown_asset", message: "asset is no longer in the library" };
  let timelineStart: number;
  if (mode === "playhead") {
    if (!Number.isInteger(playheadFrame) || playheadFrame < 0) {
      return { ok: false, code: "invalid_frame", message: "playhead must be a non-negative integer frame" };
    }
    timelineStart = playheadFrame;
  } else {
    timelineStart = sequenceDuration(project, sequenceId);
  }
  const wantedKind = asset.kind === "audio" ? "audio" : "video";
  const candidates = sequence.tracks
    .map((track, index) => ({ track, index }))
    .filter(({ track }) => track.kind === wantedKind);
  if (!candidates.length) {
    return { ok: false, code: "no_compatible_track", message: `No ${wantedKind} track is available for this asset.` };
  }
  const unlocked = candidates.filter(({ track }) => !track.locked);
  if (!unlocked.length) {
    return { ok: false, code: "track_locked", message: `All compatible ${wantedKind} tracks are locked.` };
  }
  const ordered = mode === "append"
    ? [...unlocked].sort((a, b) => {
        const aEnd = Math.max(0, ...a.track.clips.map(endOf));
        const bEnd = Math.max(0, ...b.track.clips.map(endOf));
        return bEnd - aEnd || a.index - b.index;
      })
    : unlocked;
  for (const { track } of ordered) {
    const check = validateAddClip(project, sequenceId, assetId, track.id, timelineStart, newClipId);
    if (check.ok) {
      return {
        ok: true, trackId: track.id, trackName: track.name || track.id, timelineStart,
        durationFrames: asset.duration_frames,
      };
    }
    if (check.code !== "clip_overlap") {
      return { ok: false, code: check.code ?? "invalid_placement", message: check.message ?? "cannot place asset" };
    }
  }
  return {
    ok: false, code: "clip_overlap",
    message: `No unlocked compatible ${wantedKind} track has room for the full asset at frame ${timelineStart}.`,
  };
}

export type NumericClipField = "timelineStart" | "sourceIn" | "sourceOut" | "x" | "y" | "width" | "height";

export const TRANSFORM_EDGE_EPSILON = 1e-12;

export type ClipTransformValidation = { ok: true } | { ok: false; message: string };

export function validateClipTransform(transform: ClipTransform): ClipTransformValidation {
  const { x, y, width, height } = transform;
  if ([x, y, width, height].some((value) => typeof value !== "number" || !Number.isFinite(value))) {
    return { ok: false, message: "Transform values must be finite numbers." };
  }
  if (x < 0) return { ok: false, message: "Transform x must be at least 0." };
  if (y < 0) return { ok: false, message: "Transform y must be at least 0." };
  if (width <= 0) return { ok: false, message: "Transform width must be greater than 0." };
  if (height <= 0) return { ok: false, message: "Transform height must be greater than 0." };
  if (width > 1 + TRANSFORM_EDGE_EPSILON) return { ok: false, message: "Transform width must be at most 1." };
  if (height > 1 + TRANSFORM_EDGE_EPSILON) return { ok: false, message: "Transform height must be at most 1." };
  if (x + width > 1 + TRANSFORM_EDGE_EPSILON) return { ok: false, message: "Transform x + width must be at most 1. Shrink WIDTH before moving X." };
  if (y + height > 1 + TRANSFORM_EDGE_EPSILON) return { ok: false, message: "Transform y + height must be at most 1. Shrink HEIGHT before moving Y." };
  return { ok: true };
}

export type NumericClipEditResult =
  | { ok: true; edit: ClipEdit | null; message?: string }
  | { ok: false; message: string };

/** Map the selected-clip numeric inspector to the existing authoritative ClipEdit contract.
 * timelineStart moves the clip; sourceIn/sourceOut trim their respective edges using
 * the current reducer/server semantics (the opposite edge stays fixed). */
export function numericClipEdit(
  clip: Pick<Clip, "id" | "timeline_start" | "source_in" | "source_out" | "transform">,
  field: NumericClipField,
  value: number,
  assetDurationFrames: number,
): NumericClipEditResult {
  if (field === "timelineStart" || field === "sourceIn" || field === "sourceOut") {
    if (!Number.isInteger(value) || value < 0) {
      return { ok: false, message: "Frames must be non-negative integers." };
    }
    if (field === "timelineStart") {
      if (value === clip.timeline_start) return { ok: true, edit: null };
      return { ok: true, edit: { type: "moveClip", clipId: clip.id, timelineStart: value } };
    }
    if (field === "sourceIn") {
      if (value === clip.source_in) return { ok: true, edit: null };
      if (value >= clip.source_out) return { ok: false, message: "Source in must be before source out." };
      const timelineStart = clip.timeline_start + (value - clip.source_in);
      if (timelineStart < 0) return { ok: false, message: "Source in needs a non-negative timeline start." };
      return { ok: true, edit: { type: "trimClipStart", clipId: clip.id, timelineStart } };
    }
    if (value === clip.source_out) return { ok: true, edit: null };
    if (value <= clip.source_in) return { ok: false, message: "Source out must be after source in." };
    if (value > assetDurationFrames) return { ok: false, message: `Source out cannot exceed the asset duration (${assetDurationFrames} frames).` };
    return {
      ok: true,
      edit: { type: "trimClipEnd", clipId: clip.id, timelineEnd: clip.timeline_start + (value - clip.source_in) },
    };
  }
  if (!Number.isFinite(value)) return { ok: false, message: "Transform values must be finite numbers." };
  const current = clip.transform ?? { ...IDENTITY_CLIP_TRANSFORM };
  const next: ClipTransform = { ...current, [field]: value };
  const validation = validateClipTransform(next);
  if (!validation.ok) return validation;
  if (next[field] === current[field]) return { ok: true, edit: null };
  return { ok: true, edit: { type: "setClipTransform", clipId: clip.id, transform: next } };
}

/** A dragged clip may only land where it fits without overlap. Snap to the
 * nearest valid boundary in the same track; if no gap exists, keep original. */
export function resolveMoveStart(track: Track, clip: Clip, requested: number): number {
  const duration = clip.source_out - clip.source_in;
  const others = track.clips.filter((candidate) => candidate.id !== clip.id);
  const fits = (start: number) => start >= 0 && others.every((other) => start + duration <= other.timeline_start || start >= endOf(other));
  const desired = Math.max(0, Math.round(requested));
  if (fits(desired)) return desired;
  const candidates = [0, ...others.flatMap((other) => [other.timeline_start - duration, endOf(other)])]
    .filter((start) => start >= 0 && fits(start));
  if (!candidates.length) return clip.timeline_start;
  return candidates.sort((a, b) => Math.abs(a - desired) - Math.abs(b - desired) || a - b)[0];
}

/** Return a new Project only when fields changed; never mutate the input. */
export function applyClipEdit(project: CanonicalProject, sequenceId: string, edit: ClipEdit): CanonicalProject {
  if (edit.type === "moveClips") {
    if (!Array.isArray(edit.clipIds) || edit.clipIds.length < 2) return project;
    if (edit.clipIds.some((id) => typeof id !== "string" || !id) || new Set(edit.clipIds).size !== edit.clipIds.length) return project;
    if (!Number.isInteger(edit.deltaFrames)) return project;
    const found = edit.clipIds.map((clipId) => locateClip(project, sequenceId, clipId));
    if (found.some((entry) => !entry)) return project;
    if (found.some((entry) => entry!.track.locked)) return project;
    if (edit.deltaFrames === 0) return project;
    if (found.some((entry) => entry!.clip.timeline_start + edit.deltaFrames < 0)) return project;
    const nextProject = structuredClone(project);
    const nextSequence = sequenceOf(nextProject, sequenceId);
    const selectedIds = new Set(edit.clipIds);
    const affected = new Set<string>();
    for (const track of nextSequence.tracks) {
      for (const clip of track.clips) {
        if (selectedIds.has(clip.id)) {
          clip.timeline_start += edit.deltaFrames;
          affected.add(track.id);
        }
      }
    }
    for (const track of nextSequence.tracks) {
      if (!affected.has(track.id)) continue;
      track.clips.sort((a, b) => a.timeline_start - b.timeline_start || a.id.localeCompare(b.id));
      for (let index = 1; index < track.clips.length; index += 1) {
        if (track.clips[index].timeline_start < endOf(track.clips[index - 1])) return project;
      }
    }
    return nextProject;
  }
  if (edit.type === "addClip") {
    const check = validateAddClip(project, sequenceId, edit.assetId, edit.trackId, edit.timelineStart, edit.newClipId);
    if (!check.ok) return project;
    const nextProject = structuredClone(project);
    const asset = project.media_assets.find((candidate) => candidate.id === edit.assetId)!;
    const destination = sequenceOf(nextProject, sequenceId).tracks.find((candidate) => candidate.id === edit.trackId)!;
    destination.clips.push({ id: edit.newClipId, name: "", asset_id: asset.id, timeline_start: edit.timelineStart, source_in: 0, source_out: asset.duration_frames, transform: { ...IDENTITY_CLIP_TRANSFORM } });
    destination.clips.sort((a, b) => a.timeline_start - b.timeline_start || a.id.localeCompare(b.id));
    return nextProject;
  }
  const located = locateClip(project, sequenceId, edit.clipId);
  if (!located) return project;
  if (located.track.locked) return project;
  const sequence = sequenceOf(project, sequenceId);
  const { track, clip } = located;
  const ci = track.clips.findIndex((candidate) => candidate.id === clip.id);
  const oldStart = clip.timeline_start;
  const oldEnd = endOf(clip);
  const asset = project.media_assets.find((candidate) => candidate.id === clip.asset_id);
  if (!asset) return project;
  const sorted = [...track.clips].sort((a, b) => a.timeline_start - b.timeline_start);
  const position = sorted.findIndex((candidate) => candidate.id === clip.id);
  const prev = position > 0 ? sorted[position - 1] : null;
  const next = position >= 0 && position < sorted.length - 1 ? sorted[position + 1] : null;
  const nextProject = structuredClone(project);
  const targetTrack = sequenceOf(nextProject, sequenceId).tracks.find((candidate) => candidate.id === track.id)!;
  const targetClip = targetTrack.clips[ci];

  if (edit.type === "setClipTransform") {
    const validation = validateClipTransform(edit.transform);
    if (!validation.ok) return project;
    const current = clip.transform ?? IDENTITY_CLIP_TRANSFORM;
    if (current.x === edit.transform.x && current.y === edit.transform.y
        && current.width === edit.transform.width && current.height === edit.transform.height) return project;
    targetClip.transform = { ...edit.transform };
    return nextProject;
  }
  if (edit.type === "deleteClip") {
    if (edit.mode !== undefined && edit.mode !== "lift" && edit.mode !== "ripple") return project;
    const duration = oldEnd - oldStart;
    targetTrack.clips.splice(ci, 1);
    if (edit.mode === "ripple") {
      for (const later of targetTrack.clips) {
        if (later.timeline_start >= oldEnd) later.timeline_start -= duration;
      }
      targetTrack.clips.sort((a, b) => a.timeline_start - b.timeline_start || a.id.localeCompare(b.id));
    }
    return nextProject;
  }
  if (edit.type === "splitClip") {
    if (!Number.isFinite(edit.atFrame) || typeof edit.newClipId !== "string" || !edit.newClipId || edit.newClipId === clip.id || locateClip(project, sequenceId, edit.newClipId)) return project;
    const at = Math.round(edit.atFrame);
    if (at <= oldStart || at >= oldEnd) return project;
    const offset = at - oldStart;
    targetClip.source_out = clip.source_in + offset;
    targetTrack.clips.splice(ci + 1, 0, {
      id: edit.newClipId, name: clip.name, asset_id: clip.asset_id, timeline_start: at,
      source_in: clip.source_in + offset, source_out: clip.source_out,
      transform: clip.transform ? { ...clip.transform } : { ...IDENTITY_CLIP_TRANSFORM },
    });
    return nextProject;
  }

  if (edit.type === "moveClip") {
    if (!Number.isFinite(edit.timelineStart)) return project;
    const start = resolveMoveStart(track, clip, edit.timelineStart);
    if (start === oldStart) return project;
    targetClip.timeline_start = start;
    targetTrack.clips.sort((a, b) => a.timeline_start - b.timeline_start || a.id.localeCompare(b.id));
    return nextProject;
  }
  if (edit.type === "trimClipStart") {
    if (!Number.isFinite(edit.timelineStart)) return project;
    const low = Math.max(prev ? endOf(prev) : 0, oldStart - clip.source_in);
    const high = oldEnd - 1;
    const start = Math.min(high, Math.max(low, Math.round(edit.timelineStart)));
    const delta = start - oldStart;
    if (delta === 0) return project;
    targetClip.timeline_start = start;
    targetClip.source_in += delta;
    // right edge and source_out stay fixed; source_in + duration remains source_out
    return nextProject;
  }
  if (!Number.isFinite(edit.timelineEnd)) return project;
  const low = oldStart + 1;
  const high = Math.min(next ? next.timeline_start : Infinity, oldStart + (asset.duration_frames - clip.source_in));
  const end = Math.min(high, Math.max(low, Math.round(edit.timelineEnd)));
  const duration = end - oldStart;
  if (end === oldEnd) return project;
  targetClip.source_out = targetClip.source_in + duration;
  // timeline_start and source_in stay fixed; source_out is exclusive.
  return nextProject;
}

function withProject(state: EditorState, project: CanonicalProject, past: CanonicalProject[], future: CanonicalProject[]): EditorState {
  return {
    ...state, project, past, future,
    playheadFrame: Math.min(state.playheadFrame, sequenceDuration(project, state.sequenceId)),
    dirty: JSON.stringify(project) !== JSON.stringify(state.baseline),
  };
}

function sequenceDuration(project: CanonicalProject, sequenceId: string): number {
  return Math.max(0, ...sequenceOf(project, sequenceId).tracks.flatMap((track) =>
    track.clips.map((clip) => clip.timeline_start + clip.source_out - clip.source_in)));
}

export function editorReducer(state: EditorState, action: EditorAction): EditorState {
  switch (action.type) {
    case "selectClip": {
      if (action.clipId === null) {
        return state.selectedClipIds.length ? { ...state, selectedClipIds: [] } : state;
      }
      if (!locateClip(state.project, state.sequenceId, action.clipId)) return state;
      if (action.mode === "toggle") {
        return state.selectedClipIds.includes(action.clipId)
          ? { ...state, selectedClipIds: state.selectedClipIds.filter((id) => id !== action.clipId) }
          : { ...state, selectedClipIds: [...state.selectedClipIds, action.clipId] };
      }
      return state.selectedClipIds.length === 1 && state.selectedClipIds[0] === action.clipId
        ? state : { ...state, selectedClipIds: [action.clipId] };
    }
    case "setPlayhead": {
      if (!Number.isFinite(action.frame)) return state;
      const frame = Math.min(sequenceDuration(state.project, state.sequenceId), Math.max(0, Math.round(action.frame)));
      return frame === state.playheadFrame ? state : { ...state, playheadFrame: frame };
    }
    case "previewClipEdit": {
      const base = state.interaction?.base ?? state.project;
      const candidate = applyClipEdit(base, state.sequenceId, action.edit);
      const blocked = Boolean(action.edit.type === "moveClips" && action.edit.deltaFrames !== 0 && candidate === base);
      return {
        ...state, project: candidate, interaction: { base, changed: candidate !== base, blocked },
        playheadFrame: Math.min(state.playheadFrame, sequenceDuration(candidate, state.sequenceId)),
        dirty: JSON.stringify(candidate) !== JSON.stringify(state.baseline),
      };
    }
    case "commitClipEdit": {
      if (!state.interaction) return state;
      const { base, changed } = state.interaction;
      if (!changed) return { ...state, project: base, interaction: null, dirty: JSON.stringify(base) !== JSON.stringify(state.baseline) };
      return { ...withProject(state, state.project, [...state.past, base].slice(-MAX_HISTORY), []), interaction: null };
    }
    case "cancelClipEdit": {
      if (!state.interaction) return state;
      const base = state.interaction.base;
      return { ...state, project: base, interaction: null, dirty: JSON.stringify(base) !== JSON.stringify(state.baseline) };
    }
    case "applyClipEdit": {
      if (state.interaction) return state;
      const candidate = applyClipEdit(state.project, state.sequenceId, action.edit);
      if (candidate === state.project) return state;
      return withProject(state, candidate, [...state.past, state.project].slice(-MAX_HISTORY), []);
    }
    case "undo": {
      if (state.interaction) return editorReducer(state, { type: "cancelClipEdit" });
      if (!state.past.length) return state;
      const previous = state.past[state.past.length - 1];
      const next = withProject(state, previous, state.past.slice(0, -1), [state.project, ...state.future].slice(0, MAX_HISTORY));
      return { ...next, selectedClipIds: state.selectedClipIds.filter((id) => locateClip(previous, state.sequenceId, id)) };
    }
    case "redo": {
      if (state.interaction || !state.future.length) return state;
      const following = state.future[0];
      const next = withProject(state, following, [...state.past, state.project].slice(-MAX_HISTORY), state.future.slice(1));
      return { ...next, selectedClipIds: state.selectedClipIds.filter((id) => locateClip(following, state.sequenceId, id)) };
    }
    case "resetFromSnapshot": {
      const next = createEditorState(action.snapshot);
      if (action.preserveSelection) {
        next.selectedClipIds = state.selectedClipIds.filter((id) => locateClip(next.project, next.sequenceId, id));
      }
      return next;
    }
    default:
      return state;
  }
}
