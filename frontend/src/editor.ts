/** Phase 1.3.2 pure editing commands + reducer over a LOCAL canonical Project copy.
 * Nothing here touches MLT, Qt or the Python snapshot; writeback is Phase 1.3.3. */
import type { CanonicalProject, Clip, Sequence, TimelineSnapshot, Track } from "./model";

export type ClipEdit =
  | { type: "moveClip"; clipId: string; timelineStart: number }
  | { type: "trimClipStart"; clipId: string; timelineStart: number }
  | { type: "trimClipEnd"; clipId: string; timelineEnd: number }
  | { type: "deleteClip"; clipId: string; mode?: "lift" | "ripple" }
  | { type: "splitClip"; clipId: string; atFrame: number; newClipId: string };

export type EditorState = {
  project: CanonicalProject;
  baseline: CanonicalProject;
  sequenceId: string;
  playheadFrame: number;
  selectedClipId: string | null;
  past: CanonicalProject[];
  future: CanonicalProject[];
  /** While dragging, `base` is the committed project before this uncommitted preview. */
  interaction: { base: CanonicalProject; changed: boolean } | null;
  dirty: boolean;
};

export type EditorAction =
  | { type: "selectClip"; clipId: string | null }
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
    playheadFrame: snapshot.playhead_frame, selectedClipId: null, past: [], future: [],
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
  const located = locateClip(project, sequenceId, edit.clipId);
  if (!located) return project;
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
      if (action.clipId === null) return { ...state, selectedClipId: null };
      return locateClip(state.project, state.sequenceId, action.clipId)
        ? { ...state, selectedClipId: action.clipId } : state;
    }
    case "setPlayhead": {
      if (!Number.isFinite(action.frame)) return state;
      const frame = Math.min(sequenceDuration(state.project, state.sequenceId), Math.max(0, Math.round(action.frame)));
      return frame === state.playheadFrame ? state : { ...state, playheadFrame: frame };
    }
    case "previewClipEdit": {
      const base = state.interaction?.base ?? state.project;
      const candidate = applyClipEdit(base, state.sequenceId, action.edit);
      return {
        ...state, project: candidate, interaction: { base, changed: candidate !== base },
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
      return { ...next, selectedClipId: state.selectedClipId && locateClip(previous, state.sequenceId, state.selectedClipId) ? state.selectedClipId : null };
    }
    case "redo": {
      if (state.interaction || !state.future.length) return state;
      const following = state.future[0];
      const next = withProject(state, following, [...state.past, state.project].slice(-MAX_HISTORY), state.future.slice(1));
      return { ...next, selectedClipId: state.selectedClipId && locateClip(following, state.sequenceId, state.selectedClipId) ? state.selectedClipId : null };
    }
    case "resetFromSnapshot": {
      const next = createEditorState(action.snapshot);
      if (action.preserveSelection && state.selectedClipId && locateClip(next.project, next.sequenceId, state.selectedClipId)) next.selectedClipId = state.selectedClipId;
      return next;
    }
    default:
      return state;
  }
}
