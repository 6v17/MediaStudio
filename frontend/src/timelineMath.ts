/** Pure frame/geometry math for the Canvas timeline. All positions are derived
 * from integer canonical frames; pixels are only a presentation projection. */

import type { FrameRate, TrackKind, TrackView, ClipView, TrackView as TrackModelView } from "./model";

export const HEADER_WIDTH = 232;
export const RULER_HEIGHT = 38;
export const RIGHT_PADDING = 24;
export const ROW_GAP = 6;
export const TOP_PADDING = 4;
export const BOTTOM_PADDING = 10;
export const CLIP_INSET_Y = 5;
export const MIN_PX_PER_FRAME = 0.12;
export const MAX_PX_PER_FRAME = 40;
export const ZOOM_FACTOR = 1.35;

export interface TimelineView {
  /** Horizontal scale: CSS pixels per Sequence frame. */
  pxPerFrame: number;
  /** Sequence frame at the left edge of the timeline body (may be fractional). */
  scrollFrame: number;
  /** Vertical track-row scroll in CSS pixels. */
  scrollY: number;
  /** Canvas viewport in CSS pixels. */
  width: number;
  height: number;
  totalFrames: number;
  fpsNum: number;
  fpsDen: number;
}

export interface TickSpec {
  majorFrames: number;
  minorFrames: number;
}

export interface TrackRowLayout {
  track: TrackView;
  y: number;
  height: number;
}

export function clamp(value: number, low: number, high: number): number {
  return Math.min(high, Math.max(low, value));
}

export function timelineBodyWidth(canvasWidth: number): number {
  return Math.max(120, canvasWidth - HEADER_WIDTH);
}

export function fitPxPerFrame(canvasWidth: number, totalFrames: number): number {
  const usable = Math.max(80, timelineBodyWidth(canvasWidth) - RIGHT_PADDING);
  return clamp(usable / Math.max(1, totalFrames), MIN_PX_PER_FRAME, MAX_PX_PER_FRAME);
}

export function maxScrollFrame(view: Pick<TimelineView, "pxPerFrame" | "width" | "totalFrames">): number {
  const usable = Math.max(0, timelineBodyWidth(view.width) - RIGHT_PADDING);
  return Math.max(0, view.totalFrames - usable / view.pxPerFrame);
}

export function clampScrollFrame(view: TimelineView): TimelineView {
  return { ...view, scrollFrame: clamp(view.scrollFrame, 0, maxScrollFrame(view)) };
}

/** Fit the complete sequence with a small right breathing margin. */
export function makeFittedView(
  width: number,
  height: number,
  totalFrames: number,
  fpsNum: number,
  fpsDen: number,
  previous?: Partial<TimelineView>,
): TimelineView {
  return {
    ...(previous ?? {}),
    pxPerFrame: fitPxPerFrame(width, totalFrames),
    scrollFrame: 0,
    scrollY: previous?.scrollY ?? 0,
    width,
    height,
    totalFrames,
    fpsNum,
    fpsDen,
  };
}

/** Change scale while keeping the frame under anchorX stationary. */
export function zoomAt(view: TimelineView, requestedPxPerFrame: number, anchorX: number): TimelineView {
  const nextPxPerFrame = clamp(requestedPxPerFrame, MIN_PX_PER_FRAME, MAX_PX_PER_FRAME);
  const bodyAnchor = clamp(anchorX - HEADER_WIDTH, 0, timelineBodyWidth(view.width));
  const anchorFrame = view.scrollFrame + bodyAnchor / view.pxPerFrame;
  const next: TimelineView = {
    ...view,
    pxPerFrame: nextPxPerFrame,
    scrollFrame: anchorFrame - bodyAnchor / nextPxPerFrame,
  };
  return clampScrollFrame(next);
}

export function scrollByPixels(view: TimelineView, deltaX: number, deltaY: number): TimelineView {
  return clampScrollFrame({
    ...view,
    scrollFrame: view.scrollFrame + deltaX / view.pxPerFrame,
    scrollY: view.scrollY + deltaY,
  });
}

export function frameToX(frame: number, view: Pick<TimelineView, "pxPerFrame" | "scrollFrame">): number {
  return HEADER_WIDTH + (frame - view.scrollFrame) * view.pxPerFrame;
}

export function xToFrame(x: number, view: Pick<TimelineView, "pxPerFrame" | "scrollFrame">): number {
  return view.scrollFrame + (x - HEADER_WIDTH) / view.pxPerFrame;
}

const TICK_SECONDS = [
  1 / 240, 1 / 120, 1 / 60, 1 / 30, 1 / 24, 1 / 15, 1 / 12, 1 / 10, 1 / 5,
  1 / 4, 1 / 3, 1 / 2, 2 / 3, 1, 2, 3, 5, 10, 15, 30, 60, 120, 300, 600,
];

export function chooseTickSpec(pxPerFrame: number, fpsNum: number, fpsDen: number): TickSpec {
  const fps = fpsNum / fpsDen;
  const candidates = [...new Set(TICK_SECONDS.map((seconds) => Math.max(1, Math.round(seconds * fps))))].sort((a, b) => a - b);
  const majorFrames = candidates.find((frames) => frames * pxPerFrame >= 96) ?? candidates[candidates.length - 1];
  const minorFrames = Math.max(1, Math.round(majorFrames / 5));
  return { majorFrames, minorFrames };
}

function pad(value: number | string, width = 2): string {
  return String(value).padStart(width, "0");
}

/** Editor-style HH:MM:SS:FF derived from a non-drop nominal integer fps.
 * This is a display projection only; persisted timing stays integer frames. */
export function formatFrameTimecode(frame: number, fpsNum: number, fpsDen: number): string {
  const nominal = Math.max(1, Math.round(fpsNum / fpsDen));
  const safeFrame = Math.max(0, Math.trunc(frame));
  const ff = safeFrame % nominal;
  const totalSeconds = Math.floor((safeFrame * fpsDen) / fpsNum);
  const hh = Math.floor(totalSeconds / 3600);
  const mm = Math.floor((totalSeconds % 3600) / 60);
  const ss = totalSeconds % 60;
  return `${pad(hh)}:${pad(mm)}:${pad(ss)}:${pad(ff)}`;
}

export function formatSeconds(frame: number, fpsNum: number, fpsDen: number): string {
  return ((frame * fpsDen) / fpsNum).toFixed(3);
}

export function formatTickLabel(frame: number, majorFrames: number, fpsNum: number, fpsDen: number): string {
  const seconds = (frame * fpsDen) / fpsNum;
  const stepSeconds = (majorFrames * fpsDen) / fpsNum;
  const minutes = Math.floor(seconds / 60);
  const withinMinute = seconds - minutes * 60;
  if (stepSeconds >= 0.999) return `${minutes}:${pad(Math.round(withinMinute))}`;
  const decimals = stepSeconds >= 0.45 ? 1 : 2;
  return `${minutes}:${pad(withinMinute.toFixed(decimals), decimals + 3)}`;
}

export function trackRowHeight(kind: TrackKind): number {
  return kind === "video" ? 60 : 52;
}

export function layoutTrackRows(tracks: TrackModelView[], scrollY: number): { rows: TrackRowLayout[]; contentHeight: number } {
  let cursor = RULER_HEIGHT + TOP_PADDING - scrollY;
  const rows: TrackRowLayout[] = [];
  for (const track of tracks) {
    const height = trackRowHeight(track.kind);
    rows.push({ track, y: cursor, height });
    cursor += height + ROW_GAP;
  }
  return { rows, contentHeight: cursor + BOTTOM_PADDING };
}

export function maxScrollY(tracks: TrackView[], viewportHeight: number): number {
  return Math.max(0, layoutTrackRows(tracks, 0).contentHeight - viewportHeight);
}

export interface ClipGeometry {
  x: number;
  y: number;
  width: number;
  height: number;
}

export function clipGeometry(clip: ClipView, row: TrackRowLayout, view: Pick<TimelineView, "pxPerFrame" | "scrollFrame">): ClipGeometry {
  return {
    x: frameToX(clip.timeline_start, view),
    y: row.y + CLIP_INSET_Y,
    width: clip.durationFrames * view.pxPerFrame,
    height: row.height - CLIP_INSET_Y * 2,
  };
}

export function rateRatio(rate: FrameRate): string {
  return `${rate.num}/${rate.den}`;
}
