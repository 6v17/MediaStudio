import { describe, expect, it } from "vitest";
import raw from "./fixtures/demoSnapshot.json";
import { parseTimelineSnapshot } from "./model";
import {
  applyClipEdit, createEditorState, editorReducer, editorSnapshot, locateClip,
  numericClipEdit, planAssetPlacement, validateAddClip, validateClipTransform,
  type EditorState,
} from "./editor";

const snapshot = parseTimelineSnapshot(raw);
const fresh = (): EditorState => createEditorState(snapshot);
const clipById = (state: EditorState, id: string) => locateClip(state.project, state.sequenceId, id)!.clip;
const trackById = (state: EditorState, id: string) => state.project.sequences[0].tracks.find((track) => track.id === id)!;
const apply = (state: EditorState, edit: Parameters<typeof applyClipEdit>[2]) => editorReducer(state, { type: "applyClipEdit", edit });

describe("Phase 1.3.2 pure edit commands", () => {
  it("clones the canonical snapshot; selection and playhead do not edit or enter history", () => {
    const state = fresh();
    expect(state.project).not.toBe(snapshot.project);
    expect(state.project).toEqual(snapshot.project);
    expect(state.dirty).toBe(false);
    const selected = editorReducer(state, { type: "selectClip", clipId: "clip_v2" });
    expect(selected.selectedClipIds).toEqual(["clip_v2"]);
    expect(selected.project).toBe(state.project);
    expect(editorReducer(state, { type: "selectClip", clipId: "missing" })).toBe(state);
    const movedPlayhead = editorReducer(selected, { type: "setPlayhead", frame: 191 });
    expect(movedPlayhead.playheadFrame).toBe(191);
    expect(movedPlayhead.dirty).toBe(false);
    expect(movedPlayhead.past).toEqual([]);
    expect(editorReducer(state, { type: "setPlayhead", frame: -5 }).playheadFrame).toBe(0);
    expect(editorReducer(state, { type: "setPlayhead", frame: 9999 }).playheadFrame).toBe(240);
    expect(editorSnapshot(state).project).toBe(state.project);
  });

  it("moves a clip in integer timeline frames without changing source_in/out", () => {
    const state = fresh();
    const next = apply(state, { type: "moveClip", clipId: "clip_v3", timelineStart: 180 });
    expect(next).not.toBe(state);
    const clip = clipById(next, "clip_v3");
    expect([clip.timeline_start, clip.source_in, clip.source_out]).toEqual([180, 0, 60]);
    expect(clip.timeline_start + clip.source_out - clip.source_in).toBe(240);
    expect(next.dirty).toBe(true);
    expect(next.past).toHaveLength(1);
    expect(next.past[0]).toBe(state.project);
    // Input state and the original JS snapshot never mutate.
    expect(clipById(state, "clip_v3").timeline_start).toBe(60);
    expect((raw.project.sequences[0].tracks[2].clips[0] as { timeline_start: number }).timeline_start).toBe(60);
  });

  it("snaps a move to the nearest non-overlapping gap and rejects impossible placement", () => {
    const state = fresh();
    const track = trackById(state, "track_v3");
    // Add an adjacent second clip only in this local draft for collision tests.
    track.clips.push({ id: "clip_v3b", name: "", asset_id: "asset_a1", timeline_start: 120, source_in: 0, source_out: 60 });
    const move = (target: number) => applyClipEdit(state.project, state.sequenceId, { type: "moveClip", clipId: "clip_v3", timelineStart: target });
    // [120,180) is occupied; duration 60. Nearest fitting gap to requested 110 is [0,60) or [60,120).
    expect(locateClip(move(110), "seq_phase12_demo", "clip_v3")!.clip.timeline_start).toBe(60);
    expect(locateClip(move(170), "seq_phase12_demo", "clip_v3")!.clip.timeline_start).toBe(180);
    expect(locateClip(move(121), "seq_phase12_demo", "clip_v3")!.clip.timeline_start).toBe(180);
    // It remains sorted after landing after the other clip.
    expect(trackById({ ...state, project: move(180) }, "track_v3").clips.map((clip) => clip.id)).toEqual(["clip_v3b", "clip_v3"]);
    // Blocker [0,10): requested 10 is a valid start immediately after it.
    const packed = fresh();
    const t = trackById(packed, "track_v2");
    t.clips.push({ id: "blocker", name: "", asset_id: "asset_a1", timeline_start: 0, source_in: 0, source_out: 10 });
    // clip_v2 is [30,150), duration 120; requested 10 overlaps blocker [0,10)
    // but candidate boundaries 0 and 150 are both valid fits.
    expect(locateClip(applyClipEdit(packed.project, packed.sequenceId, { type: "moveClip", clipId: "clip_v2", timelineStart: 10 }), packed.sequenceId, "clip_v2")!.clip.timeline_start).toBe(10);
  });

  it("trims the left edge by advancing source_in and timeline_start while keeping right edge/source_out", () => {
    const state = fresh();
    const next = apply(state, { type: "trimClipStart", clipId: "clip_v2", timelineStart: 50 });
    const clip = clipById(next, "clip_v2");
    expect([clip.timeline_start, clip.source_in, clip.source_out]).toEqual([50, 20, 120]);
    expect(clip.timeline_start + clip.source_out - clip.source_in).toBe(150);
    // Cannot extend before source frame 0 or before previous clip.
    expect(applyClipEdit(state.project, state.sequenceId, { type: "trimClipStart", clipId: "clip_v2", timelineStart: -100 })).toBe(state.project);
    const withHandle = structuredClone(state.project);
    locateClip(withHandle, state.sequenceId, "clip_v2")!.clip.source_in = 30;
    const extended = applyClipEdit(withHandle, state.sequenceId, { type: "trimClipStart", clipId: "clip_v2", timelineStart: 10 });
    expect(locateClip(extended, state.sequenceId, "clip_v2")!.clip).toMatchObject({ timeline_start: 10, source_in: 10, source_out: 120 });
    const trimmed = applyClipEdit(withHandle, state.sequenceId, { type: "trimClipStart", clipId: "clip_v2", timelineStart: 999 });
    expect(locateClip(trimmed, state.sequenceId, "clip_v2")!.clip).toMatchObject({ timeline_start: 119, source_in: 119, source_out: 120 });
  });

  it("trims the right edge via exclusive source_out and clamps to asset duration / next clip", () => {
    const state = fresh();
    const shorter = apply(state, { type: "trimClipEnd", clipId: "clip_v2", timelineEnd: 100 });
    expect(clipById(shorter, "clip_v2")).toMatchObject({ timeline_start: 30, source_in: 0, source_out: 70 });
    const longest = apply(state, { type: "trimClipEnd", clipId: "clip_v2", timelineEnd: 999 });
    // asset_a1.duration_frames=240, start=30, source_in=0 => max exclusive end=270.
    expect(clipById(longest, "clip_v2")).toMatchObject({ timeline_start: 30, source_in: 0, source_out: 240 });
    expect(clipById(longest, "clip_v2").source_out).toBeLessThanOrEqual(240);
    // Cannot shrink to zero frames; clamps to one frame, source_out exclusive=1.
    expect(locateClip(applyClipEdit(state.project, state.sequenceId, { type: "trimClipEnd", clipId: "clip_v2", timelineEnd: -999 }), state.sequenceId, "clip_v2")!.clip)
      .toMatchObject({ timeline_start: 30, source_in: 0, source_out: 1 });
    const withNext = structuredClone(state.project);
    trackById({ ...state, project: withNext }, "track_v2").clips.push({ id: "next", name: "", asset_id: "asset_a1", timeline_start: 200, source_in: 0, source_out: 20 });
    expect(locateClip(applyClipEdit(withNext, state.sequenceId, { type: "trimClipEnd", clipId: "clip_v2", timelineEnd: 999 }), state.sequenceId, "clip_v2")!.clip.source_out).toBe(170);
  });
});

describe("G6.5.2 multi-select and rigid batch move", () => {
  it("selects singly by default and Ctrl/Cmd toggles ids in selection order", () => {
    let state = fresh();
    state = editorReducer(state, { type: "selectClip", clipId: "clip_v2" });
    expect(state.selectedClipIds).toEqual(["clip_v2"]);
    const same = editorReducer(state, { type: "selectClip", clipId: "clip_v2" });
    expect(same).toBe(state);
    state = editorReducer(state, { type: "selectClip", clipId: "clip_v3", mode: "toggle" });
    expect(state.selectedClipIds).toEqual(["clip_v2", "clip_v3"]);
    state = editorReducer(state, { type: "selectClip", clipId: "clip_v2", mode: "toggle" });
    expect(state.selectedClipIds).toEqual(["clip_v3"]);
    expect(editorReducer(state, { type: "selectClip", clipId: "clip_v3", mode: "toggle" }).selectedClipIds).toEqual([]);
    expect(editorReducer(state, { type: "selectClip", clipId: null }).selectedClipIds).toEqual([]);
    expect(editorReducer(state, { type: "selectClip", clipId: "missing" })).toBe(state);
    expect(editorReducer(state, { type: "selectClip", clipId: "clip_v2", mode: "toggle" }).selectedClipIds)
      .toEqual(["clip_v3", "clip_v2"]);
  });

  it("previews, commits, undoes and redoes moveClips as one history entry", () => {
    let state = fresh();
    state = editorReducer(state, { type: "selectClip", clipId: "clip_v2" });
    state = editorReducer(state, { type: "selectClip", clipId: "clip_v3", mode: "toggle" });
    const edit = { type: "moveClips" as const, clipIds: ["clip_v2", "clip_v3"], deltaFrames: 10 };
    const preview = editorReducer(state, { type: "previewClipEdit", edit });
    expect(preview.interaction?.changed).toBe(true);
    expect(preview.interaction?.blocked).toBe(false);
    expect([clipById(preview, "clip_v2").timeline_start, clipById(preview, "clip_v3").timeline_start]).toEqual([40, 70]);
    expect(state.past).toHaveLength(0);
    state = apply(state, edit);
    expect(state.past).toHaveLength(1);
    expect(state.selectedClipIds).toEqual(["clip_v2", "clip_v3"]);
    expect([clipById(state, "clip_v2").timeline_start, clipById(state, "clip_v3").timeline_start]).toEqual([40, 70]);
    state = editorReducer(state, { type: "undo" });
    expect([clipById(state, "clip_v2").timeline_start, clipById(state, "clip_v3").timeline_start]).toEqual([30, 60]);
    expect(state.selectedClipIds).toEqual(["clip_v2", "clip_v3"]);
    state = editorReducer(state, { type: "redo" });
    expect([clipById(state, "clip_v2").timeline_start, clipById(state, "clip_v3").timeline_start]).toEqual([40, 70]);
  });

  it("reports a blocked preview without partial movement and cancel restores base", () => {
    const snapshotWithLate = structuredClone(snapshot);
    const track = snapshotWithLate.project.sequences[0].tracks.find((t) => t.id === "track_v2")!;
    track.clips.push(
      { id: "late_a", name: "", asset_id: "asset_a1", timeline_start: 170, source_in: 0, source_out: 30 },
      { id: "late_b", name: "", asset_id: "asset_a1", timeline_start: 210, source_in: 30, source_out: 50 },
    );
    const state = createEditorState(snapshotWithLate);
    const collision = editorReducer(state, {
      type: "previewClipEdit", edit: { type: "moveClips", clipIds: ["clip_v2", "late_a"], deltaFrames: 15 },
    });
    expect(collision.project).toBe(state.project);
    expect(collision.interaction?.changed).toBe(false);
    expect(collision.interaction?.blocked).toBe(true);
    expect(clipById(collision, "clip_v2").timeline_start).toBe(30);
    expect(clipById(collision, "late_a").timeline_start).toBe(170);
    expect(editorReducer(collision, { type: "cancelClipEdit" }).interaction).toBeNull();
    expect(editorReducer(collision, { type: "commitClipEdit" }).past).toHaveLength(0);
    expect(applyClipEdit(state.project, state.sequenceId, {
      type: "moveClips", clipIds: ["clip_v2", "clip_v3"], deltaFrames: -40,
    })).toBe(state.project);
  });

  it("rejects moveClips shapes and locked members as no-ops", () => {
    const state = fresh();
    const project = state.project;
    for (const edit of [
      { type: "moveClips" as const, clipIds: ["clip_v2"], deltaFrames: 10 },
      { type: "moveClips" as const, clipIds: ["clip_v2", "clip_v2"], deltaFrames: 10 },
      { type: "moveClips" as const, clipIds: ["clip_v2", "clip_v3"], deltaFrames: 0 },
      { type: "moveClips" as const, clipIds: ["clip_v2", "missing"], deltaFrames: 10 },
      { type: "moveClips" as const, clipIds: ["clip_v2", "clip_v3"], deltaFrames: 1.5 },
    ]) expect(applyClipEdit(project, state.sequenceId, edit)).toBe(project);
    const locked = structuredClone(project);
    locked.sequences[0].tracks.find((t) => t.id === "track_v3")!.locked = true;
    expect(applyClipEdit(locked, state.sequenceId, {
      type: "moveClips", clipIds: ["clip_v2", "clip_v3"], deltaFrames: 10,
    })).toBe(locked);
  });
});

describe("G6.7 asset-library placement planning", () => {
  it("adds at playhead to the first compatible unlocked track with room for the full asset", () => {
    const state = fresh();
    expect(planAssetPlacement(state.project, state.sequenceId, "asset_a2", 150, "playhead", "__plan__"))
      .toEqual({ ok: true, trackId: "track_v2", trackName: "V2", timelineStart: 150, durationFrames: 240 });
    const full = planAssetPlacement(state.project, state.sequenceId, "asset_a2", 75, "playhead", "__plan__");
    expect(full.ok).toBe(false);
    if (!full.ok) expect(full.code).toBe("clip_overlap");
  });

  it("appends at sequence end on the compatible unlocked track with the latest end", () => {
    const state = fresh();
    expect(planAssetPlacement(state.project, state.sequenceId, "asset_a2", 0, "append", "__plan__"))
      .toEqual({ ok: true, trackId: "track_v1", trackName: "V1", timelineStart: 240, durationFrames: 240 });
    const lockedV1 = structuredClone(state.project);
    lockedV1.sequences[0].tracks.find((t) => t.id === "track_v1")!.locked = true;
    expect(planAssetPlacement(lockedV1, state.sequenceId, "asset_a2", 0, "append", "__plan__"))
      .toMatchObject({ ok: true, trackId: "track_v2", timelineStart: 240 });
    for (const trackId of ["track_v2", "track_v3"]) {
      lockedV1.sequences[0].tracks.find((t) => t.id === trackId)!.locked = true;
    }
    const allLocked = planAssetPlacement(lockedV1, state.sequenceId, "asset_a2", 0, "append", "__plan__");
    expect(allLocked.ok).toBe(false);
    if (!allLocked.ok) expect(allLocked.code).toBe("track_locked");
  });

  it("keeps disabled tracks eligible but audio-only assets choose audio tracks", () => {
    const state = fresh();
    const disabled = structuredClone(state.project);
    disabled.sequences[0].tracks.find((t) => t.id === "track_v1")!.enabled = false;
    expect(planAssetPlacement(disabled, state.sequenceId, "asset_a2", 0, "append", "__plan__"))
      .toMatchObject({ ok: true, trackId: "track_v1", timelineStart: 240 });
    const audioProject = structuredClone(state.project);
    const base = audioProject.media_assets.find((a) => a.id === "asset_a1")!;
    audioProject.media_assets.push({ ...base, id: "asset_audio_only", name: "Audio only", kind: "audio", width: 0, height: 0 });
    expect(planAssetPlacement(audioProject, state.sequenceId, "asset_audio_only", 0, "append", "__plan__"))
      .toMatchObject({ ok: true, trackId: "track_a1", timelineStart: 240 });
  });
});

describe("transaction + history reducer", () => {
  it("keeps drag previews out of history until commit; cancel restores the committed project", () => {
    const state = fresh();
    const preview = editorReducer(state, { type: "previewClipEdit", edit: { type: "moveClip", clipId: "clip_v3", timelineStart: 100 } });
    expect(clipById(preview, "clip_v3").timeline_start).toBe(100);
    expect(preview.past).toHaveLength(0);
    expect(preview.interaction?.changed).toBe(true);
    const moved = editorReducer(preview, { type: "previewClipEdit", edit: { type: "moveClip", clipId: "clip_v3", timelineStart: 160 } });
    // Each preview is computed from the pre-drag base, not cumulatively.
    expect(clipById(moved, "clip_v3").timeline_start).toBe(160);
    const cancelled = editorReducer(moved, { type: "cancelClipEdit" });
    expect(cancelled.project).toBe(state.project);
    expect(cancelled.dirty).toBe(false);
    expect(cancelled.interaction).toBeNull();
    const committed = editorReducer(moved, { type: "commitClipEdit" });
    expect(clipById(committed, "clip_v3").timeline_start).toBe(160);
    expect(committed.past).toHaveLength(1);
    expect(committed.past[0]).toBe(state.project);
    expect(committed.interaction).toBeNull();
    expect(committed.dirty).toBe(true);
  });

  it("undo/redo restores canonical project snapshots and clears redo on a new edit", () => {
    let state = fresh();
    const original = JSON.stringify(state.project);
    state = apply(state, { type: "moveClip", clipId: "clip_v3", timelineStart: 100 });
    state = apply(state, { type: "trimClipEnd", clipId: "clip_v2", timelineEnd: 120 });
    expect(state.past).toHaveLength(2);
    const second = JSON.stringify(state.project);
    state = editorReducer(state, { type: "undo" });
    expect(clipById(state, "clip_v2").source_out).toBe(120);
    expect(clipById(state, "clip_v3").timeline_start).toBe(100);
    state = editorReducer(state, { type: "undo" });
    expect(JSON.stringify(state.project)).toBe(original);
    expect(state.dirty).toBe(false);
    expect(state.future).toHaveLength(2);
    state = editorReducer(state, { type: "redo" });
    state = editorReducer(state, { type: "redo" });
    expect(JSON.stringify(state.project)).toBe(second);
    expect(state.dirty).toBe(true);
    state = editorReducer(state, { type: "undo" });
    state = apply(state, { type: "moveClip", clipId: "clip_v1", timelineStart: 1 });
    expect(state.future).toEqual([]);
    expect(clipById(state, "clip_v1").timeline_start).toBe(1);
    expect(clipById(state, "clip_v3").timeline_start).toBe(100);
    // Immediate edit while a drag preview exists is ignored rather than stacked.
    const preview = editorReducer(state, { type: "previewClipEdit", edit: { type: "moveClip", clipId: "clip_v3", timelineStart: 150 } });
    expect(editorReducer(preview, { type: "applyClipEdit", edit: { type: "moveClip", clipId: "clip_v1", timelineStart: 10 } })).toBe(preview);
  });

  it("a no-op trim/move preview commits nothing and reset takes a new Python snapshot", () => {
    const state = fresh();
    const unchanged = editorReducer(state, { type: "previewClipEdit", edit: { type: "moveClip", clipId: "clip_v3", timelineStart: 60 } });
    expect(unchanged.project).toBe(state.project);
    expect(unchanged.interaction?.changed).toBe(false);
    const committed = editorReducer(unchanged, { type: "commitClipEdit" });
    expect(committed.past).toHaveLength(0);
    expect(committed.dirty).toBe(false);
    const dirty = apply(state, { type: "moveClip", clipId: "clip_v3", timelineStart: 120 });
    const reset = editorReducer(dirty, { type: "resetFromSnapshot", snapshot });
    expect(reset.project).toEqual(snapshot.project);
    expect(reset.dirty).toBe(false);
    expect(reset.past).toEqual([]);
    expect(reset.selectedClipIds).toEqual([]);
  });
});

describe("Phase 1.6 delete / ripple / split", () => {
  it("lift delete removes only selected clip and leaves following gaps/clips untouched", () => {
    const state = fresh();
    const track = trackById(state, "track_v3");
    track.clips.push({ id: "later", name: "", asset_id: "asset_a1", timeline_start: 180, source_in: 0, source_out: 40 });
    const next = apply(state, { type: "deleteClip", clipId: "clip_v3" });
    const ids = trackById(next, "track_v3").clips.map((c) => [c.id, c.timeline_start]);
    expect(ids).toEqual([["later", 180]]);
    expect(trackById(next, "track_v2").clips[0].timeline_start).toBe(30);
    expect(next.past).toHaveLength(1);
    const undone = editorReducer(next, { type: "undo" });
    expect(trackById(undone, "track_v3").clips.map((c) => c.id)).toEqual(["clip_v3", "later"]);
  });

  it("ripple delete closes only same-track gap by shifting later clips left by deleted duration", () => {
    const state = fresh();
    trackById(state, "track_v3").clips.push({ id: "later", name: "", asset_id: "asset_a1", timeline_start: 180, source_in: 0, source_out: 40 });
    trackById(state, "track_v1").clips.push({ id: "other", name: "", asset_id: "asset_v1", timeline_start: 240, source_in: 0, source_out: 20 });
    const next = apply(state, { type: "deleteClip", clipId: "clip_v3", mode: "ripple" });
    const later = trackById(next, "track_v3").clips[0];
    expect([later.id, later.timeline_start, later.source_in, later.source_out]).toEqual(["later", 120, 0, 40]);
    // Other tracks are not rippled.
    expect(trackById(next, "track_v1").clips.find((c) => c.id === "other")!.timeline_start).toBe(240);
  });

  it("split divides timeline and source at exact frame; boundaries/duplicate IDs are no-ops", () => {
    const state = fresh();
    const next = apply(state, { type: "splitClip", clipId: "clip_v2", atFrame: 90, newClipId: "clip_v2_right" });
    const clips = trackById(next, "track_v2").clips;
    expect(clips.map((c) => ({ id: c.id, start: c.timeline_start, si: c.source_in, so: c.source_out }))).toEqual([
      { id: "clip_v2", start: 30, si: 0, so: 60 },
      { id: "clip_v2_right", start: 90, si: 60, so: 120 },
    ]);
    expect(clips[0].timeline_start + clips[0].source_out - clips[0].source_in).toBe(90);
    expect(clips[1].timeline_start + clips[1].source_out - clips[1].source_in).toBe(150);
    expect(next.past).toHaveLength(1);
    expect(applyClipEdit(state.project, state.sequenceId, { type: "splitClip", clipId: "clip_v2", atFrame: 30, newClipId: "x" })).toBe(state.project);
    expect(applyClipEdit(state.project, state.sequenceId, { type: "splitClip", clipId: "clip_v2", atFrame: 150, newClipId: "x" })).toBe(state.project);
    expect(applyClipEdit(state.project, state.sequenceId, { type: "splitClip", clipId: "clip_v2", atFrame: 90, newClipId: "clip_v1" })).toBe(state.project);
    expect(editorReducer(next, { type: "undo" }).project).toBe(state.project);
  });
});

describe("Phase 1.7.4 add asset as Clip", () => {
  it("adds full source range at integer frame to a compatible track; same asset can be reused", () => {
    const state = fresh();
    const edit = { type: "addClip" as const, assetId: "asset_a1", trackId: "track_v3", timelineStart: 150, newClipId: "clip_added" };
    expect(validateAddClip(state.project, state.sequenceId, edit.assetId, edit.trackId, edit.timelineStart, edit.newClipId)).toEqual({ ok: true });
    const next = apply(state, edit);
    const row = trackById(next, "track_v3").clips.find((c) => c.id === "clip_added")!;
    expect([row.asset_id, row.timeline_start, row.source_in, row.source_out]).toEqual(["asset_a1", 150, 0, 240]);
    expect(trackById(next, "track_v3").clips.map((c) => c.id)).toEqual(["clip_v3", "clip_added"]);
    // asset_a1 already backs clip_v2 and clip_a1; the new Clip is independent.
    expect(trackById(next, "track_v2").clips[0].timeline_start).toBe(30);
    expect(next.past).toHaveLength(1);
    expect(editorReducer(next, { type: "undo" }).project).toBe(state.project);
  });

  it("adds audio-bearing asset to audio track but rejects video-only asset there", () => {
    const state = fresh();
    expect(validateAddClip(state.project, state.sequenceId, "asset_a1", "track_a1", 240, "clip_audio_extra")).toEqual({ ok: true });
    const added = applyClipEdit(state.project, state.sequenceId, { type: "addClip", assetId: "asset_a1", trackId: "track_a1", timelineStart: 240, newClipId: "clip_audio_extra" });
    expect(locateClip(added, state.sequenceId, "clip_audio_extra")!.clip).toMatchObject({ asset_id: "asset_a1", timeline_start: 240, source_in: 0, source_out: 240 });
    const videoOnly = applyClipEdit(state.project, state.sequenceId, { type: "addClip", assetId: "asset_v1", trackId: "track_a2", timelineStart: 150, newClipId: "clip_bad_audio" });
    expect(videoOnly).toBe(state.project);
    expect(validateAddClip(state.project, state.sequenceId, "asset_v1", "track_a2", 150, "clip_bad_audio").code).toBe("audio_track_without_audio");
  });

  it("rejects overlap, fps mismatch, missing asset/track and duplicate clip IDs", () => {
    const state = fresh();
    const project = structuredClone(state.project);
    project.media_assets.push({ ...project.media_assets[0], id: "asset_25fps", name: "25 fps", frame_rate: { num: 25, den: 1 } });
    const validate = (assetId: string, trackId: string, start: number, id = "new_clip") => validateAddClip(project, state.sequenceId, assetId, trackId, start, id);
    expect(validate("asset_a1", "track_v3", 50).code).toBe("clip_overlap");
    expect(validate("asset_25fps", "track_v3", 150).code).toBe("frame_rate_mismatch");
    expect(validate("ghost", "track_v3", 150).code).toBe("unknown_asset");
    expect(validate("asset_a1", "ghost", 150).code).toBe("unknown_track");
    expect(validate("asset_a1", "track_v3", 150, "clip_v1").code).toBe("duplicate_clip_id");
    expect(validate("asset_a1", "track_v3", -1).code).toBe("invalid_frame");
    expect(applyClipEdit(project, state.sequenceId, { type: "addClip", assetId: "asset_25fps", trackId: "track_v3", timelineStart: 150, newClipId: "nope" })).toBe(project);
  });
});

describe("G6.1 numeric Clip property inspector mapping", () => {
  it("maps timeline_start to moveClip without changing source bounds", () => {
    const state = fresh();
    const clip = clipById(state, "clip_v3");
    const result = numericClipEdit(clip, "timelineStart", 120, 240);
    expect(result).toEqual({ ok: true, edit: { type: "moveClip", clipId: "clip_v3", timelineStart: 120 } });
    if (!result.ok || !result.edit) throw new Error("expected move edit");
    const moved = clipById(apply(state, result.edit), "clip_v3");
    expect([moved.timeline_start, moved.source_in, moved.source_out]).toEqual([120, 0, 60]);
    expect(numericClipEdit(clip, "timelineStart", 60, 240)).toEqual({ ok: true, edit: null });
  });

  it("maps source_in to trimClipStart, preserving the timeline right edge", () => {
    const state = fresh();
    const clip = clipById(state, "clip_v3");
    const result = numericClipEdit(clip, "sourceIn", 10, 240);
    expect(result).toEqual({
      ok: true,
      edit: { type: "trimClipStart", clipId: "clip_v3", timelineStart: 70 },
    });
    if (!result.ok || !result.edit) throw new Error("expected trim-start edit");
    const trimmed = clipById(apply(state, result.edit), "clip_v3");
    expect([trimmed.timeline_start, trimmed.source_in, trimmed.source_out]).toEqual([60 + 10, 10, 60]);
    expect(trimmed.timeline_start + trimmed.source_out - trimmed.source_in).toBe(120);
    // Extending left moves start earlier by the same delta and keeps the same right edge.
    const extended = numericClipEdit(
      { id: "clip_custom", timeline_start: 30, source_in: 20, source_out: 50 },
      "sourceIn", 10, 240,
    );
    expect(extended).toEqual({
      ok: true,
      edit: { type: "trimClipStart", clipId: "clip_custom", timelineStart: 20 },
    });
  });

  it("maps source_out to trimClipEnd, changing timelineEnd while start stays fixed", () => {
    const state = fresh();
    const clip = clipById(state, "clip_v3");
    const result = numericClipEdit(clip, "sourceOut", 90, 240);
    expect(result).toEqual({
      ok: true,
      edit: { type: "trimClipEnd", clipId: "clip_v3", timelineEnd: 150 },
    });
    if (!result.ok || !result.edit) throw new Error("expected trim-end edit");
    const trimmed = clipById(apply(state, result.edit), "clip_v3");
    expect([trimmed.timeline_start, trimmed.source_in, trimmed.source_out]).toEqual([60, 0, 90]);
    expect(trimmed.timeline_start + trimmed.source_out - trimmed.source_in).toBe(150);
    expect(numericClipEdit(clip, "sourceOut", 60, 240)).toEqual({ ok: true, edit: null });
  });

  it("rejects non-integers and invalid source bounds before dispatch", () => {
    const clip = clipById(fresh(), "clip_v3");
    expect(numericClipEdit(clip, "timelineStart", -1, 240).ok).toBe(false);
    expect(numericClipEdit(clip, "timelineStart", 1.5, 240).ok).toBe(false);
    expect(numericClipEdit(clip, "sourceIn", -1, 240).ok).toBe(false);
    expect(numericClipEdit(clip, "sourceIn", 60, 240)).toMatchObject({ ok: false });
    expect(numericClipEdit(clip, "sourceOut", 0, 240)).toMatchObject({ ok: false });
    expect(numericClipEdit(clip, "sourceOut", 241, 240)).toMatchObject({ ok: false });
    expect(numericClipEdit(
      { id: "clip_edge", timeline_start: 5, source_in: 10, source_out: 20 },
      "sourceIn", 0, 240,
    )).toMatchObject({ ok: false, message: "Source in needs a non-negative timeline start." });
  });
});

describe("G6.2 authoritative Track.locked edit mirrors", () => {
  const lockedProject = () => {
    const project = structuredClone(fresh().project);
    project.sequences[0].tracks.find((track) => track.id === "track_v2")!.locked = true;
    return project;
  };

  it("rejects addClip validation with track_locked on a locked track", () => {
    const project = lockedProject();
    const check = validateAddClip(project, fresh().sequenceId, "asset_a1", "track_v2", 150, "clip_locked_add");
    expect(check).toMatchObject({ ok: false, code: "track_locked" });
  });

  it("keeps every existing ClipEdit type a no-op on a locked track", () => {
    const project = lockedProject();
    const sequenceId = fresh().sequenceId;
    const edits = [
      { type: "moveClip" as const, clipId: "clip_v2", timelineStart: 90 },
      { type: "trimClipStart" as const, clipId: "clip_v2", timelineStart: 40 },
      { type: "trimClipEnd" as const, clipId: "clip_v2", timelineEnd: 100 },
      { type: "deleteClip" as const, clipId: "clip_v2" },
      { type: "splitClip" as const, clipId: "clip_v2", atFrame: 90, newClipId: "clip_v2_locked_split" },
      { type: "addClip" as const, assetId: "asset_a1", trackId: "track_v2", timelineStart: 150, newClipId: "clip_locked_add" },
    ];
    for (const edit of edits) expect(applyClipEdit(project, sequenceId, edit)).toBe(project);
  });

  it("keeps other tracks editable while track_v2 is locked", () => {
    const project = lockedProject();
    const sequenceId = fresh().sequenceId;
    const moved = applyClipEdit(project, sequenceId, { type: "moveClip", clipId: "clip_v3", timelineStart: 180 });
    expect(moved).not.toBe(project);
    expect(locateClip(moved, sequenceId, "clip_v3")!.clip.timeline_start).toBe(180);
    expect(locateClip(moved, sequenceId, "clip_v2")!.clip.timeline_start).toBe(30);
    expect(moved.sequences[0].tracks.find((track) => track.id === "track_v2")!.locked).toBe(true);
  });
});

describe("G6.3 Track.enabled is presentation, not edit permission", () => {
  it("keeps clip edits and addClip available on a disabled track", () => {
    const state = fresh();
    const sequenceId = state.sequenceId;
    const project = structuredClone(state.project);
    project.sequences[0].tracks.find((track) => track.id === "track_v2")!.enabled = false;
    expect(validateAddClip(project, sequenceId, "asset_a1", "track_v2", 150, "clip_disabled_add")).toEqual({ ok: true });
    const added = applyClipEdit(project, sequenceId, {
      type: "addClip", assetId: "asset_a1", trackId: "track_v2", timelineStart: 150, newClipId: "clip_disabled_add",
    });
    expect(locateClip(added, sequenceId, "clip_disabled_add")!.clip).toMatchObject({ timeline_start: 150, source_in: 0, source_out: 240 });
    const moved = applyClipEdit(project, sequenceId, { type: "moveClip", clipId: "clip_v2", timelineStart: 90 });
    expect(moved).not.toBe(project);
    expect(locateClip(moved, sequenceId, "clip_v2")!.clip.timeline_start).toBe(90);
    expect(moved.sequences[0].tracks.find((track) => track.id === "track_v2")!.enabled).toBe(false);
  });
});

describe("G6.4 ClipTransform schema data preservation", () => {
  it("gives a newly added Clip the full-frame identity transform", () => {
    const state = fresh();
    const added = apply(state, {
      type: "addClip", assetId: "asset_a1", trackId: "track_v3", timelineStart: 150, newClipId: "clip_transform_new",
    });
    expect(locateClip(added.project, state.sequenceId, "clip_transform_new")!.clip.transform)
      .toEqual({ x: 0, y: 0, width: 1, height: 1 });
  });

  it("copies a nonidentity ClipTransform to both halves when splitting", () => {
    const state = fresh();
    const project = structuredClone(state.project);
    const original = locateClip(project, state.sequenceId, "clip_v2")!.clip;
    original.transform = { x: 0.25, y: 0.25, width: 0.5, height: 0.5 };
    const split = applyClipEdit(project, state.sequenceId, {
      type: "splitClip", clipId: "clip_v2", atFrame: 90, newClipId: "clip_v2_right_transform",
    });
    expect(locateClip(split, state.sequenceId, "clip_v2")!.clip.transform).toEqual(original.transform);
    expect(locateClip(split, state.sequenceId, "clip_v2_right_transform")!.clip.transform).toEqual(original.transform);
    expect(locateClip(split, state.sequenceId, "clip_v2_right_transform")!.clip.transform).not.toBe(original.transform);
  });
});

describe("G6.4d.4 transform inspector numeric editing", () => {
  const quarter = { x: 0.25, y: 0.25, width: 0.5, height: 0.5 };

  it("parses legacy missing transform as identity and preserves a supplied transform", () => {
    const legacy = parseTimelineSnapshot(raw);
    expect(locateClip(legacy.project, legacy.sequence_id, "clip_v2")!.clip.transform)
      .toEqual({ x: 0, y: 0, width: 1, height: 1 });
    const supplied: any = JSON.parse(JSON.stringify(raw));
    supplied.project.sequences[0].tracks[1].clips[0].transform = quarter;
    const parsed = parseTimelineSnapshot(supplied);
    expect(locateClip(parsed.project, parsed.sequence_id, "clip_v2")!.clip.transform).toEqual(quarter);
  });

  it("maps x/y/width/height to setClipTransform without changing frame fields", () => {
    const state = fresh();
    const clip = clipById(state, "clip_v2");
    expect(clip.transform).toEqual({ x: 0, y: 0, width: 1, height: 1 });
    expect(numericClipEdit(clip, "x", 0.25, 240).ok).toBe(false);
    const width = numericClipEdit(clip, "width", 0.5, 240);
    expect(width).toEqual({
      ok: true,
      edit: { type: "setClipTransform", clipId: "clip_v2", transform: { x: 0, y: 0, width: 0.5, height: 1 } },
    });
    if (!width.ok || !width.edit) throw new Error("expected width edit");
    const widthProject = applyClipEdit(state.project, state.sequenceId, width.edit);
    const widthClip = locateClip(widthProject, state.sequenceId, "clip_v2")!.clip;
    const x = numericClipEdit(widthClip, "x", 0.25, 240);
    if (!x.ok || !x.edit) throw new Error("expected x edit");
    const xProject = applyClipEdit(widthProject, state.sequenceId, x.edit);
    const xClip = locateClip(xProject, state.sequenceId, "clip_v2")!.clip;
    const h = numericClipEdit(xClip, "height", 0.5, 240);
    if (!h.ok || !h.edit) throw new Error("expected height edit");
    const hProject = applyClipEdit(xProject, state.sequenceId, h.edit);
    const hClip = locateClip(hProject, state.sequenceId, "clip_v2")!.clip;
    const y = numericClipEdit(hClip, "y", 0.25, 240);
    if (!y.ok || !y.edit) throw new Error("expected y edit");
    const final = locateClip(applyClipEdit(hProject, state.sequenceId, y.edit), state.sequenceId, "clip_v2")!.clip;
    expect(final.transform).toEqual(quarter);
    expect([final.timeline_start, final.source_in, final.source_out]).toEqual([30, 0, 120]);
  });

  it("accepts exact in-canvas float boundaries and returns no-op for unchanged values", () => {
    const state = fresh();
    const clip = clipById(state, "clip_v2");
    const full = { ...clip, transform: { x: 0, y: 0, width: 1, height: 1 } };
    expect(validateClipTransform(full.transform)).toEqual({ ok: true });
    expect(numericClipEdit(full, "x", 0, 240)).toEqual({ ok: true, edit: null });
    const edge = { ...clip, transform: { x: 0.75, y: 0.5, width: 0.25, height: 0.5 } };
    expect(validateClipTransform(edge.transform)).toEqual({ ok: true });
    expect(numericClipEdit(edge, "width", 0.25, 240)).toEqual({ ok: true, edit: null });
  });

  it("rejects nonfinite/negative/zero/out-of-canvas values before commit", () => {
    const state = fresh();
    const clip = clipById(state, "clip_v2");
    for (const [field, value] of [
      ["x", -0.01], ["y", -0.01], ["width", 0], ["height", 0],
      ["width", 1.2], ["height", 1.2], ["x", 0.6], ["y", 0.6],
      ["width", Number.NaN], ["height", Number.POSITIVE_INFINITY],
    ] as const) {
      const candidate = { ...clip, transform: { ...quarter } };
      const result = numericClipEdit(candidate, field, value, 240);
      expect(result.ok).toBe(false);
    }
    expect(numericClipEdit({ ...clip, transform: { x: 0.25, y: 0.25, width: 0.5, height: 0.5 } }, "width", 0.76, 240).ok).toBe(false);
    expect(numericClipEdit({ ...clip, transform: { x: 0.25, y: 0.25, width: 0.5, height: 0.5 } }, "height", 0.76, 240).ok).toBe(false);
    expect(numericClipEdit(clip, "x", Number.NaN, 240).ok).toBe(false);
    const overflowX = numericClipEdit({ ...clip, transform: { ...quarter } }, "x", 0.6, 240);
    expect(overflowX.ok).toBe(false);
    if (!overflowX.ok) expect(overflowX.message).toContain("Shrink WIDTH before moving X.");
    const overflowY = numericClipEdit({ ...clip, transform: { ...quarter } }, "y", 0.6, 240);
    expect(overflowY.ok).toBe(false);
    if (!overflowY.ok) expect(overflowY.message).toContain("Shrink HEIGHT before moving Y.");
  });

  it("supports setClipTransform preview, cancel, undo, redo, and locked no-op", () => {
    let state = fresh();
    const edit = { type: "setClipTransform" as const, clipId: "clip_v2", transform: quarter };
    const preview = editorReducer(state, { type: "previewClipEdit", edit });
    expect(clipById(preview, "clip_v2").transform).toEqual(quarter);
    expect(clipById(editorReducer(preview, { type: "cancelClipEdit" }), "clip_v2").transform)
      .toEqual({ x: 0, y: 0, width: 1, height: 1 });
    state = apply(state, edit);
    expect(clipById(state, "clip_v2").transform).toEqual(quarter);
    expect(state.past).toHaveLength(1);
    state = editorReducer(state, { type: "undo" });
    expect(clipById(state, "clip_v2").transform).toEqual({ x: 0, y: 0, width: 1, height: 1 });
    state = editorReducer(state, { type: "redo" });
    expect(clipById(state, "clip_v2").transform).toEqual(quarter);
    const locked = structuredClone(state.project);
    locked.sequences[0].tracks.find((track) => track.id === "track_v2")!.locked = true;
    expect(applyClipEdit(locked, state.sequenceId, { type: "setClipTransform", clipId: "clip_v2", transform: { ...quarter, x: 0.3 } }))
      .toBe(locked);
    expect(applyClipEdit(state.project, state.sequenceId, { type: "setClipTransform", clipId: "clip_v2", transform: quarter }))
      .toBe(state.project);
  });
});
