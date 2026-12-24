/** Canvas 2D painting for the read-only Phase 1.3.1 timeline. All geometry is
 * supplied by timelineMath; this file has no project-model mutation or hit logic. */

import type { ClipView, TrackView } from "./model";
import type { DerivedTimeline } from "./model";
import {
  HEADER_WIDTH,
  RULER_HEIGHT,
  chooseTickSpec,
  clamp,
  clipGeometry,
  frameToX,
  formatFrameTimecode,
  formatTickLabel,
  layoutTrackRows,
  type TimelineView,
  type TrackRowLayout,
} from "./timelineMath";

const UI_FONT = '"Segoe UI", "Microsoft YaHei UI", sans-serif';
const MONO_FONT = '"Cascadia Code", Consolas, "SFMono-Regular", monospace';
const ACCENT = "#ff795f";
const INK = "#f1f6ff";
const MUTED = "#8da3be";

function rgba(hex: string, alpha: number): string {
  const clean = hex.replace("#", "");
  const n = Number.parseInt(clean, 16);
  return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${alpha})`;
}

function rounded(ctx: CanvasRenderingContext2D, x: number, y: number, w: number, h: number, radius: number) {
  const r = Math.min(radius, w / 2, h / 2);
  ctx.beginPath();
  ctx.roundRect(x, y, w, h, r);
}

function drawRuler(ctx: CanvasRenderingContext2D, timeline: DerivedTimeline, view: TimelineView) {
  const { width } = view;
  ctx.fillStyle = "#0a1220";
  ctx.fillRect(0, 0, width, RULER_HEIGHT);
  ctx.fillStyle = "rgba(137, 163, 196, 0.13)";
  ctx.fillRect(0, RULER_HEIGHT - 1, width, 1);
  ctx.fillStyle = "rgba(48, 70, 98, 0.45)";
  ctx.fillRect(HEADER_WIDTH - 1, 0, 1, RULER_HEIGHT);

  ctx.textBaseline = "middle";
  ctx.textAlign = "left";
  ctx.font = `700 10px ${UI_FONT}`;
  ctx.fillStyle = "#7c96b8";
  ctx.save();
  ctx.letterSpacing = "1.7px";
  ctx.fillText("TRACKS", 18, RULER_HEIGHT / 2 + 1);
  ctx.restore();
  ctx.textAlign = "right";
  ctx.font = `600 10px ${MONO_FONT}`;
  ctx.fillStyle = "#5f7a9d";
  ctx.fillText(`${timeline.sequence.frame_rate.num}/${timeline.sequence.frame_rate.den} FPS`, HEADER_WIDTH - 16, RULER_HEIGHT / 2 + 1);

  const spec = chooseTickSpec(view.pxPerFrame, timeline.fpsNum, timeline.fpsDen);
  const bodyWidth = Math.max(0, width - HEADER_WIDTH);
  const first = Math.max(0, Math.floor(view.scrollFrame / spec.minorFrames) * spec.minorFrames);
  const lastVisible = view.scrollFrame + bodyWidth / view.pxPerFrame;
  const last = Math.min(timeline.totalFrames, Math.ceil(lastVisible / spec.minorFrames) * spec.minorFrames + spec.minorFrames);

  ctx.save();
  ctx.beginPath();
  ctx.rect(HEADER_WIDTH, 0, bodyWidth, RULER_HEIGHT);
  ctx.clip();
  for (let frame = first; frame <= last; frame += spec.minorFrames) {
    const x = HEADER_WIDTH + (frame - view.scrollFrame) * view.pxPerFrame;
    if (x < HEADER_WIDTH - 1 || x > width + 1) continue;
    const major = frame % spec.majorFrames === 0;
    const tickTop = major ? RULER_HEIGHT - 14 : RULER_HEIGHT - 7;
    ctx.fillStyle = major ? "rgba(181, 205, 232, 0.78)" : "rgba(131, 157, 189, 0.45)";
    ctx.fillRect(Math.round(x) + 0.5, tickTop, 1, RULER_HEIGHT - tickTop);
    if (major) {
      ctx.font = `550 10.5px ${MONO_FONT}`;
      ctx.fillStyle = "#9fb8d5";
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      const label = formatTickLabel(frame, spec.majorFrames, timeline.fpsNum, timeline.fpsDen);
      if (x + 7 + ctx.measureText(label).width <= width - 3) ctx.fillText(label, x + 5, 13);
    }
  }
  ctx.restore();
}

function drawTrackHeader(ctx: CanvasRenderingContext2D, row: TrackRowLayout) {
  const { track, y, height } = row;
  const video = track.kind === "video";
  const accent = video ? "#66b9ff" : "#ffc476";
  ctx.save();
  rounded(ctx, 12, y, HEADER_WIDTH - 24, height, 11);
  ctx.fillStyle = video ? "rgba(30, 53, 82, 0.68)" : "rgba(58, 47, 34, 0.64)";
  ctx.fill();
  ctx.strokeStyle = video ? "rgba(96, 152, 212, 0.22)" : "rgba(228, 167, 91, 0.2)";
  ctx.lineWidth = 1;
  ctx.stroke();

  // kind tile
  const tileX = 23;
  const tileY = y + (height - 30) / 2;
  rounded(ctx, tileX, tileY, 30, 30, 8);
  const tileGradient = ctx.createLinearGradient(tileX, tileY, tileX + 30, tileY + 30);
  tileGradient.addColorStop(0, video ? "#2a7fd7" : "#bd7d2d");
  tileGradient.addColorStop(1, video ? "#1a5296" : "#855111");
  ctx.fillStyle = tileGradient;
  ctx.fill();
  ctx.fillStyle = video ? "#eef8ff" : "#fff8e9";
  ctx.font = `800 13px ${UI_FONT}`;
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  ctx.fillText(video ? "V" : "A", tileX + 15, tileY + 16);

  // name + layer caption
  const textX = 64;
  ctx.textAlign = "left";
  ctx.fillStyle = INK;
  ctx.font = `650 14px ${UI_FONT}`;
  ctx.fillText(track.name, textX, y + height / 2 - 9);
  ctx.font = `700 8.5px ${MONO_FONT}`;
  ctx.fillStyle = accent;
  ctx.save();
  ctx.letterSpacing = "0.8px";
  ctx.fillText(track.rowsLabel, textX, y + height / 2 + 11);
  ctx.restore();

  // enabled dot and clip count, right aligned
  ctx.font = `600 9px ${MONO_FONT}`;
  ctx.fillStyle = track.enabled ? "#83a9ce" : "#6e7f93";
  ctx.textAlign = "right";
  ctx.fillText(`${track.clips.length} CLIP${track.clips.length === 1 ? "" : "S"}`, HEADER_WIDTH - 23, y + height / 2 - 9);
  const dotX = HEADER_WIDTH - 27;
  const dotY = y + height / 2 + 11;
  ctx.fillStyle = track.enabled ? "#60d7a2" : "#657487";
  ctx.beginPath();
  ctx.arc(dotX, dotY, 3, 0, Math.PI * 2);
  ctx.fill();
  ctx.font = `600 8px ${MONO_FONT}`;
  ctx.fillStyle = "#819bb8";
  ctx.fillText(track.locked ? "LOCKED" : track.enabled ? "ON" : "OFF", dotX - 8, dotY + 0.5);
  ctx.restore();
}

function drawClip(
  ctx: CanvasRenderingContext2D,
  clip: ClipView,
  row: TrackRowLayout,
  view: TimelineView,
  playheadX: number,
  selected: boolean,
) {
  const rect = clipGeometry(clip, row, view);
  if (rect.x > view.width || rect.x + rect.width < HEADER_WIDTH) return;
  const { palette } = clip;
  const audio = row.track.kind === "audio";
  ctx.save();
  ctx.shadowColor = selected ? rgba(palette.border, 0.75) : "rgba(0, 0, 0, 0.32)";
  ctx.shadowBlur = selected ? 16 : 9;
  ctx.shadowOffsetY = 3;
  rounded(ctx, rect.x, rect.y, rect.width, rect.height, 8);
  const gradient = ctx.createLinearGradient(rect.x, rect.y, rect.x, rect.y + rect.height);
  gradient.addColorStop(0, palette.top);
  gradient.addColorStop(1, palette.bottom);
  ctx.fillStyle = gradient;
  ctx.fill();
  ctx.shadowColor = "transparent";
  ctx.shadowBlur = 0;
  ctx.shadowOffsetY = 0;
  ctx.strokeStyle = selected ? "#ffffff" : rgba(palette.border, 0.68);
  ctx.lineWidth = selected ? 2 : 1;
  ctx.stroke();

  // subtle top highlight and left accent strip
  ctx.save();
  rounded(ctx, rect.x, rect.y, rect.width, rect.height, 8);
  ctx.clip();
  ctx.fillStyle = "rgba(255,255,255,0.075)";
  ctx.fillRect(rect.x, rect.y, rect.width, Math.min(17, rect.height / 3));
  ctx.fillStyle = rgba(palette.accent, 0.88);
  ctx.fillRect(rect.x, rect.y, 3, rect.height);
  if (audio) {
    // Decorative kind glyph only: Phase 1.3.1 does not have real waveform peaks.
    ctx.strokeStyle = "rgba(255,255,255,0.09)";
    ctx.lineWidth = 1;
    const step = 8;
    for (let x = rect.x + 12; x < rect.x + rect.width - 4; x += step) {
      const h = 4 + ((Math.floor((x - rect.x) / step) * 7) % 13);
      ctx.beginPath();
      ctx.moveTo(x + 0.5, rect.y + rect.height - 6);
      ctx.lineTo(x + 0.5, rect.y + rect.height - 6 - h);
      ctx.stroke();
    }
  }
  ctx.restore();

  // Text belongs to the body region so scrolled clips never draw under headers.
  ctx.save();
  ctx.beginPath();
  ctx.rect(HEADER_WIDTH, 0, view.width - HEADER_WIDTH, view.height);
  ctx.clip();
  const visibleLeft = Math.max(rect.x, HEADER_WIDTH);
  const visibleRight = Math.min(rect.x + rect.width, view.width);
  const visibleWidth = Math.max(0, visibleRight - visibleLeft);
  const textX = visibleLeft + (rect.x >= HEADER_WIDTH ? 13 : 12);
  const textRight = visibleRight - 12;
  if (visibleWidth >= 44 && rect.height >= 25) {
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    ctx.fillStyle = palette.text;
    ctx.font = `650 13px ${UI_FONT}`;
    const title = clip.name || clip.assetName;
    ctx.fillText(title, textX, rect.y + 19, Math.max(8, textRight - textX));
    if (visibleWidth >= 128 && rect.height >= 42) {
      ctx.fillStyle = palette.muted;
      ctx.font = `550 10.5px ${UI_FONT}`;
      ctx.fillText(`${clip.assetName}  ·  timeline f${clip.timeline_start}–${clip.timelineEnd}`, textX, rect.y + 36, Math.max(8, textRight - textX));
    }
    if (visibleWidth >= 190 && rect.height >= 47) {
      ctx.textAlign = "right";
      ctx.font = `600 9.5px ${MONO_FONT}`;
      ctx.fillStyle = palette.accent;
      ctx.fillText(clip.sourceLabel, rect.x + rect.width - 12, rect.y + 18);
    }
  }
  // Soft playhead tint over a clip, clipped to the rounded clip silhouette.
  if (playheadX >= rect.x && playheadX <= rect.x + rect.width) {
    rounded(ctx, rect.x, rect.y, rect.width, rect.height, 8);
    ctx.clip();
    const shade = ctx.createLinearGradient(playheadX - 24, 0, playheadX + 24, 0);
    shade.addColorStop(0, "rgba(255,121,95,0)");
    shade.addColorStop(0.5, "rgba(255,121,95,0.08)");
    shade.addColorStop(1, "rgba(255,121,95,0)");
    ctx.fillStyle = shade;
    ctx.fillRect(playheadX - 24, rect.y, 48, rect.height);
  }
  ctx.restore();
  ctx.restore();

  if (selected) {
    // Selection affordance: bright outline plus left/right trim grips.
    ctx.save();
    rounded(ctx, rect.x, rect.y, rect.width, rect.height, 8);
    ctx.strokeStyle = palette.accent;
    ctx.lineWidth = 2;
    ctx.stroke();
    for (const gripX of [rect.x + 2, rect.x + rect.width - 2]) {
      if (gripX < HEADER_WIDTH || gripX > view.width) continue;
      rounded(ctx, Math.round(gripX) - 2, rect.y + rect.height / 2 - 10, 4, 20, 2);
      ctx.fillStyle = "#ffffff";
      ctx.fill();
      ctx.strokeStyle = "rgba(7, 18, 32, 0.55)";
      ctx.lineWidth = 1;
      ctx.stroke();
    }
    ctx.restore();
  }
}

function drawPlayhead(ctx: CanvasRenderingContext2D, timeline: DerivedTimeline, view: TimelineView, frame: number) {
  const x = HEADER_WIDTH + (frame - view.scrollFrame) * view.pxPerFrame;
  const bodyRight = view.width - 5;
  if (x < HEADER_WIDTH || x > bodyRight) {
    // Off-screen marker keeps the current frame discoverable at either edge.
    const rightSide = x > bodyRight;
    const label = `${rightSide ? "→" : "←"} f${frame}`;
    ctx.font = `700 10px ${MONO_FONT}`;
    const w = ctx.measureText(label).width + 18;
    const bx = rightSide ? view.width - w - 8 : HEADER_WIDTH + 8;
    rounded(ctx, bx, RULER_HEIGHT + 8, w, 23, 6);
    ctx.fillStyle = "rgba(97, 35, 27, 0.9)";
    ctx.fill();
    ctx.fillStyle = "#ffb09f";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(label, bx + w / 2, RULER_HEIGHT + 20);
    return;
  }
  ctx.save();
  ctx.strokeStyle = ACCENT;
  ctx.lineWidth = 1.5;
  ctx.shadowColor = "rgba(255, 121, 95, 0.48)";
  ctx.shadowBlur = 6;
  ctx.beginPath();
  ctx.moveTo(Math.round(x) + 0.5, RULER_HEIGHT - 6);
  ctx.lineTo(Math.round(x) + 0.5, view.height);
  ctx.stroke();
  ctx.shadowColor = "transparent";
  // Caret triangle in the ruler + compact frame label.
  ctx.fillStyle = ACCENT;
  ctx.beginPath();
  ctx.moveTo(x - 6, RULER_HEIGHT - 11);
  ctx.lineTo(x + 6, RULER_HEIGHT - 11);
  ctx.lineTo(x, RULER_HEIGHT - 1);
  ctx.closePath();
  ctx.fill();
  const label = `f ${frame}`;
  ctx.font = `700 10.5px ${MONO_FONT}`;
  const labelWidth = ctx.measureText(label).width + 18;
  const labelX = clamp(x - labelWidth / 2, HEADER_WIDTH + 4, view.width - labelWidth - 4);
  rounded(ctx, labelX, 5, labelWidth, 20, 6);
  ctx.fillStyle = ACCENT;
  ctx.fill();
  ctx.fillStyle = "#24120e";
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  ctx.fillText(label, labelX + labelWidth / 2, 15.5);
  ctx.restore();
}

export function drawTimeline(
  ctx: CanvasRenderingContext2D,
  timeline: DerivedTimeline,
  view: TimelineView,
  playheadFrame: number,
  selectedClipIds: readonly string[] = [],
): void {
  const { width, height } = view;
  const dpr = window.devicePixelRatio || 1;
  const pixelWidth = Math.max(1, Math.round(width * dpr));
  const pixelHeight = Math.max(1, Math.round(height * dpr));
  const canvas = ctx.canvas;
  if (canvas.width !== pixelWidth || canvas.height !== pixelHeight) {
    canvas.width = pixelWidth;
    canvas.height = pixelHeight;
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, width, height);

  ctx.fillStyle = "#0b1421";
  ctx.fillRect(0, 0, width, height);
  const { rows } = layoutTrackRows(timeline.tracks, view.scrollY);
  const bodyWidth = Math.max(0, width - HEADER_WIDTH);
  const bodyX = HEADER_WIDTH;
  const playheadX = frameToX(playheadFrame, view);

  ctx.save();
  ctx.beginPath();
  ctx.rect(0, RULER_HEIGHT, width, height - RULER_HEIGHT);
  ctx.clip();

  // Lane backplates and grid.
  for (let index = 0; index < rows.length; index += 1) {
    const row = rows[index];
    if (row.y > height || row.y + row.height < RULER_HEIGHT) continue;
    ctx.fillStyle = row.track.kind === "video" ? (index % 2 === 0 ? "#101d2e" : "#0e1928") : (index % 2 === 0 ? "#111b28" : "#0e1824");
    rounded(ctx, 10, row.y, width - 20, row.height, 10);
    ctx.fill();
    ctx.strokeStyle = "rgba(100, 133, 174, 0.10)";
    ctx.lineWidth = 1;
    ctx.stroke();
  }

  const spec = chooseTickSpec(view.pxPerFrame, timeline.fpsNum, timeline.fpsDen);
  const first = Math.max(0, Math.floor(view.scrollFrame / spec.majorFrames) * spec.majorFrames);
  const lastVisible = view.scrollFrame + bodyWidth / view.pxPerFrame;
  ctx.save();
  ctx.beginPath();
  ctx.rect(HEADER_WIDTH, RULER_HEIGHT, bodyWidth, height - RULER_HEIGHT);
  ctx.clip();
  for (let frame = first; frame <= lastVisible + spec.majorFrames; frame += spec.majorFrames) {
    if (frame > timeline.totalFrames) break;
    const x = HEADER_WIDTH + (frame - view.scrollFrame) * view.pxPerFrame;
    if (x < HEADER_WIDTH - 1 || x > width + 1) continue;
    ctx.fillStyle = "rgba(130, 160, 198, 0.085)";
    ctx.fillRect(Math.round(x) + 0.5, RULER_HEIGHT, 1, height - RULER_HEIGHT);
  }
  // Exclusive timeline end marker.
  const endX = frameToX(timeline.totalFrames, view);
  if (endX >= HEADER_WIDTH && endX <= width) {
    ctx.fillStyle = "rgba(171, 192, 219, 0.22)";
    ctx.fillRect(Math.round(endX) + 0.5, RULER_HEIGHT, 1, height - RULER_HEIGHT);
  }
  ctx.restore();

  for (const row of rows) {
    if (row.y > height || row.y + row.height < RULER_HEIGHT) continue;
    drawTrackHeader(ctx, row);
  }

  ctx.save();
  ctx.beginPath();
  ctx.rect(HEADER_WIDTH, RULER_HEIGHT, bodyWidth, height - RULER_HEIGHT);
  ctx.clip();
  const selectedIds = new Set(selectedClipIds);
  for (const row of rows) {
    if (row.y > height || row.y + row.height < RULER_HEIGHT) continue;
    for (const clip of row.track.clips) {
      if (!selectedIds.has(clip.id)) drawClip(ctx, clip, row, view, playheadX, false);
    }
    for (const selected of row.track.clips.filter((clip) => selectedIds.has(clip.id))) {
      drawClip(ctx, selected, row, view, playheadX, true);
    }
  }
  ctx.restore();
  ctx.restore();

  drawRuler(ctx, timeline, view);
  drawPlayhead(ctx, timeline, view, playheadFrame);
  // Keep header column above the playhead line/labels while ruler stay visible.
  ctx.fillStyle = "rgba(90, 120, 155, 0.28)";
  ctx.fillRect(HEADER_WIDTH - 1, RULER_HEIGHT, 1, height - RULER_HEIGHT);

  // Empty-project poster if the model has no clips at all.
  if (timeline.totalFrames === 0) {
    ctx.fillStyle = "#0a1220";
    ctx.fillRect(HEADER_WIDTH, RULER_HEIGHT, bodyWidth, height - RULER_HEIGHT);
    ctx.fillStyle = MUTED;
    ctx.font = `600 14px ${UI_FONT}`;
    ctx.textAlign = "center";
    ctx.fillText("This sequence has no clips yet", HEADER_WIDTH + bodyWidth / 2, height / 2);
  }
}

export function frameReadout(frame: number, timeline: DerivedTimeline): string {
  return formatFrameTimecode(frame, timeline.fpsNum, timeline.fpsDen);
}

export function trackAccent(track: TrackView): string {
  return track.kind === "video" ? "#66b9ff" : "#ffc476";
}
