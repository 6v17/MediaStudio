import { describe, expect, it } from "vitest";
import rawSnapshot from "./fixtures/demoSnapshot.json";
import {
  deriveTimeline,
  parsePreview,
  parseTimelineSnapshot,
  previewTicketReason,
  type PreviewContext,
  type TimelineSnapshot,
} from "./model";
import {
  HEADER_WIDTH,
  MAX_PX_PER_FRAME,
  RULER_HEIGHT,
  chooseTickSpec,
  clampScrollFrame,
  clipGeometry,
  fitPxPerFrame,
  formatFrameTimecode,
  formatSeconds,
  formatTickLabel,
  frameToX,
  layoutTrackRows,
  makeFittedView,
  maxScrollFrame,
  maxScrollY,
  scrollByPixels,
  xToFrame,
  zoomAt,
  type TimelineView,
} from "./timelineMath";

const snapshot = parseTimelineSnapshot(rawSnapshot);
const timeline = deriveTimeline(snapshot);
const fitted = (width = 1300, height = 520): TimelineView => makeFittedView(width, height, 240, 30, 1);

describe("canonical snapshot → presentation adapter", () => {
  it("reads the verbatim Python Project and does not mutate it", () => {
    const before = structuredClone(snapshot);
    expect(snapshot.schema).toBe("mediastudio.timeline-ui");
    expect(snapshot.mode).toBe("read-only-preview");
    expect(snapshot.project.id).toBe("project_phase12_demo");
    expect(snapshot.playhead_frame).toBe(75);
    expect(timeline.totalFrames).toBe(240);
    expect(timeline.project).toBe(snapshot.project);
    deriveTimeline(snapshot);
    expect(snapshot).toEqual(before);
  });

  it("orders the highest video layer first, then audio lanes, without reordering canonical storage", () => {
    expect(snapshot.project.sequences[0].tracks.map((track) => track.id)).toEqual([
      "track_v1", "track_v2", "track_v3", "track_a1", "track_a2",
    ]);
    expect(timeline.tracks.map((track) => track.name)).toEqual(["V3", "V2", "V1", "A1", "A2"]);
    expect(timeline.tracks.map((track) => track.sourceIndex)).toEqual([2, 1, 0, 3, 4]);
    expect(timeline.videoTracks.map((track) => track.layerIndex)).toEqual([3, 2, 1]);
    expect(timeline.videoTracks.every((track) => track.rowsLabel.startsWith("LAYER") || track.rowsLabel === "BASE LAYER")).toBe(true);
    expect(timeline.audioTracks.map((track) => track.rowsLabel)).toEqual(["AUDIO 1", "AUDIO 2"]);
  });

  it("derives half-open timeline ends in integer frames and keeps source axes distinct", () => {
    const byId = new Map(timeline.tracks.flatMap((track) => track.clips.map((clip) => [clip.id, clip] as const)));
    const full = byId.get("clip_v1")!;
    expect([full.timeline_start, full.source_in, full.source_out, full.timelineEnd, full.durationFrames]).toEqual([0, 0, 240, 240, 240]);
    const blue = byId.get("clip_v2")!;
    expect([blue.timeline_start, blue.source_in, blue.source_out, blue.timelineEnd, blue.durationFrames]).toEqual([30, 0, 120, 150, 120]);
    expect(blue.assetName).toBe("Blue 440");
    expect(blue.assetPath).toContain("a1_blue_440.mp4");
    const green = byId.get("clip_v3")!;
    expect([green.timeline_start, green.timelineEnd, green.durationFrames]).toEqual([60, 120, 60]);
    expect(green.palette.top).not.toBe(blue.palette.top);
    expect(byId.get("clip_a1")!.timelineEnd).toBe(240);
    expect(byId.get("clip_a2")!.timelineEnd).toBe(150);
    expect(timeline.reservedTransitions).toBe(0);
  });

  it("rejects a foreign wrapper/version and previews without PNG assume a valid data URL", () => {
    expect(() => parseTimelineSnapshot({ ...rawSnapshot, schema_version: 2 })).toThrow(/unsupported UI contract/);
    expect(() => parseTimelineSnapshot({ ...rawSnapshot, mode: "editing" })).toThrow(/read-only-preview/);
    expect(parsePreview({ frame: null, data_url: "", width: 0, height: 0 })).toBeNull();
    expect(parsePreview({ frame: 75, data_url: "data:image/png;base64,AA==", width: 480, height: 270 })).toEqual({
      frame: 75, data_url: "data:image/png;base64,AA==", width: 480, height: 270,
    });
    expect(() => parsePreview({ frame: 75, data_url: "http://example/x.png", width: 1, height: 1 })).toThrow(/PNG data URL/);
  });

  it("parses formal preview tickets and rejects stale generation/revision/epoch or non-monotonic frames", () => {
    const ticket = { job_id: 7, generation: 3, sequence_id: "seq_p12", revision: 4, epoch: 2, frame: 75 };
    const preview = parsePreview({ frame: 75, data_url: "data:image/png;base64,AA==", width: 640, height: 360, ticket })!;
    expect(preview.ticket).toEqual(ticket);
    expect(() => parsePreview({ frame: 75, data_url: "data:image/png;base64,AA==", width: 640, height: 360, ticket: { ...ticket, frame: 74 } })).toThrow(/does not match/);
    const context: PreviewContext = { pipeline: "formal", status: "idle", generation: 3, revision: 4, epoch: 2, sequence_id: "seq_p12", worker_available: true };
    expect(previewTicketReason(preview, context, null)).toBeNull();
    expect(previewTicketReason(preview, { ...context, generation: 4 }, null)).toBe("wrong_generation");
    expect(previewTicketReason(preview, { ...context, revision: 5 }, null)).toBe("wrong_revision");
    expect(previewTicketReason(preview, { ...context, epoch: 3 }, null)).toBe("wrong_epoch");
    expect(previewTicketReason(preview, { ...context, sequence_id: "other" }, null)).toBe("wrong_sequence");
    expect(previewTicketReason(preview, context, { generation: 3, epoch: 2, frame: 75 })).toBe("duplicate_or_older_frame");
    expect(previewTicketReason(preview, context, { generation: 3, epoch: 1, frame: 90 })).toBeNull();
    expect(previewTicketReason({ ...preview, ticket: undefined }, context, null)).toBeNull();
  });
});

describe("timeline view math", () => {
  it("fits 240 frames with a right margin and clamps zoom", () => {
    const ppf = fitPxPerFrame(1300, 240);
    expect(ppf).toBeCloseTo((1300 - HEADER_WIDTH - 24) / 240, 9);
    expect(fitPxPerFrame(4000, 100_000)).toBe(0.12);
    expect(fitPxPerFrame(100_000, 1)).toBe(MAX_PX_PER_FRAME);
    expect(fitted().scrollFrame).toBe(0);
  });

  it("zooms around the pointer's frame and clamps scroll to sequence bounds", () => {
    const start = { ...fitted(1300, 520), scrollFrame: 20 };
    const anchorX = HEADER_WIDTH + 240;
    const anchorFrame = xToFrame(anchorX, start);
    const zoomed = zoomAt(start, 8, anchorX);
    expect(zoomed.pxPerFrame).toBe(8);
    expect(xToFrame(anchorX, zoomed)).toBeCloseTo(anchorFrame, 9);
    expect(frameToX(anchorFrame, zoomed)).toBeCloseTo(anchorX, 9);
    expect(zoomAt(start, 1000, anchorX).pxPerFrame).toBe(MAX_PX_PER_FRAME);
    expect(zoomAt(start, 0.0001, anchorX).pxPerFrame).toBe(0.12);
    expect(zoomed.scrollFrame).toBeLessThanOrEqual(maxScrollFrame(zoomed));
    expect(clampScrollFrame({ ...zoomed, scrollFrame: -50 }).scrollFrame).toBe(0);
    expect(clampScrollFrame({ ...zoomed, scrollFrame: 9999 }).scrollFrame).toBeCloseTo(maxScrollFrame(zoomed), 9);
  });

  it("scrolls horizontally in integer-frame coordinates by pixel deltas", () => {
    const zoomed: TimelineView = { ...fitted(1300, 520), pxPerFrame: 8, scrollFrame: 30 };
    const next = scrollByPixels(zoomed, 80, 0);
    expect(next.scrollFrame).toBeCloseTo(40, 9);
    expect(next.pxPerFrame).toBe(8);
    expect(next.totalFrames).toBe(240);
    expect(scrollByPixels(next, -100000, 0).scrollFrame).toBe(0);
  });

  it("chooses readable major/minor ticks from scale and formats frame-accurate display timecode", () => {
    const fit = fitted();
    const spec = chooseTickSpec(fit.pxPerFrame, 30, 1);
    expect(spec).toEqual({ majorFrames: 30, minorFrames: 6 });
    expect(chooseTickSpec(30, 30, 1).majorFrames).toBe(6);
    expect(formatTickLabel(0, 30, 30, 1)).toBe("0:00");
    expect(formatTickLabel(60, 30, 30, 1)).toBe("0:02");
    expect(formatTickLabel(6, 6, 30, 1)).toBe("0:00.20");
    expect(formatFrameTimecode(0, 30, 1)).toBe("00:00:00:00");
    expect(formatFrameTimecode(75, 30, 1)).toBe("00:00:02:15");
    expect(formatFrameTimecode(239, 30, 1)).toBe("00:00:07:29");
    expect(formatFrameTimecode(240, 30, 1)).toBe("00:00:08:00");
    expect(formatSeconds(75, 30, 1)).toBe("2.500");
    // Rational NTSC display uses nominal 30 fps frame labels without float storage.
    expect(formatFrameTimecode(30, 30_000, 1001)).toBe("00:00:01:00");
  });

  it("maps integer frame spans to exact canvas rectangles and lays out rows top-down", () => {
    const view = { ...fitted(1300, 520), pxPerFrame: 4, scrollFrame: 20 };
    const layout = layoutTrackRows(timeline.tracks, 0);
    expect(layout.rows.map((row) => row.track.name)).toEqual(["V3", "V2", "V1", "A1", "A2"]);
    const firstY = RULER_HEIGHT + 4;
    expect(layout.rows.map((row) => row.y)).toEqual([firstY, firstY + 60 + 6, firstY + 2 * 66, firstY + 3 * 66, firstY + 3 * 66 + 52 + 6]);
    const v2 = layout.rows[1];
    const clip = v2.track.clips[0];
    const rect = clipGeometry(clip, v2, view);
    expect(rect.x).toBeCloseTo(HEADER_WIDTH + (30 - 20) * 4, 9);
    expect(rect.width).toBe(120 * 4);
    expect(rect.y).toBe(v2.y + 5);
    expect(rect.height).toBe(60 - 10);
    // Adjacent canonical video slices land on shared boundaries, no half-frame offsets.
    expect(frameToX(clip.timeline_start, view) + clip.durationFrames * view.pxPerFrame).toBeCloseTo(frameToX(clip.timelineEnd, view), 9);
  });

  it("supports vertical track scrolling when the row stack exceeds the viewport", () => {
    const rows = layoutTrackRows(timeline.tracks, 0);
    expect(rows.contentHeight).toBe(firstRowY() + 3 * 66 + 2 * 58 + 10);
    expect(maxScrollY(timeline.tracks, 300)).toBeGreaterThan(0);
    const scrolled = layoutTrackRows(timeline.tracks, 40);
    expect(scrolled.rows[0].y).toBe(rows.rows[0].y - 40);
    expect(maxScrollY(timeline.tracks, 1000)).toBe(0);
  });
});

function firstRowY(): number {
  return RULER_HEIGHT + 4;
}
