import { useCallback, useEffect, useMemo, useRef, useState, type Dispatch } from "react";
import { drawTimeline } from "./drawTimeline";
import type { ClipView, DerivedTimeline } from "./model";
import { applyClipEdit, validateAddClip, type ClipEdit, type EditorAction, type EditorState } from "./editor";
import {
  HEADER_WIDTH,
  MAX_PX_PER_FRAME,
  MIN_PX_PER_FRAME,
  RULER_HEIGHT,
  ZOOM_FACTOR,
  clamp,
  clampScrollFrame,
  clipGeometry,
  formatFrameTimecode,
  formatSeconds,
  frameToX,
  layoutTrackRows,
  makeFittedView,
  maxScrollFrame,
  maxScrollY,
  scrollByPixels,
  timelineBodyWidth,
  xToFrame,
  zoomAt,
  type TimelineView,
} from "./timelineMath";

interface Props {
  timeline: DerivedTimeline;
  editor: EditorState;
  dispatchEditor: Dispatch<EditorAction>;
  serverHistory?: { undo_depth: number; redo_depth: number; can_undo: boolean; can_redo: boolean };
  pendingCommand?: boolean;
  onCommitEdit?: (edit: ClipEdit) => void;
  onUndo?: () => void;
  onRedo?: () => void;
  onSave?: () => void;
  draggedAssetId?: string | null;
  onAssetDragEnd?: () => void;
  onSeek?: (frame: number) => void;
  isPlaying?: boolean;
  onTogglePlayback?: () => void;
}

interface ViewportSize {
  width: number;
  height: number;
}

type DragMode = "move" | "trim-start" | "trim-end" | "playhead";
interface DragState {
  mode: DragMode;
  pointerId: number;
  originFrame: number;
  originStart: number;
  originEnd: number;
  clipId: string | null;
  clipIds: string[];
  moved: boolean;
  edit: ClipEdit | null;
  collapseOnClick: boolean;
  blocked: boolean;
}

interface DropPreview {
  trackId: string;
  trackName: string;
  frame: number;
  x: number;
  y: number;
  width: number;
  height: number;
  valid: boolean;
  code?: string;
  message?: string;
  assetName: string;
}

export function TimelinePanel({ timeline, editor, dispatchEditor, serverHistory, pendingCommand = false, onCommitEdit, onUndo, onRedo, onSave, onSeek, isPlaying = false, onTogglePlayback, draggedAssetId = null, onAssetDragEnd }: Props) {
  const stageRef = useRef<HTMLDivElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const [size, setSize] = useState<ViewportSize>({ width: 0, height: 0 });
  const [view, setView] = useState<TimelineView | null>(null);
  const [fitMode, setFitMode] = useState(true);
  const dragRef = useRef<DragState | null>(null);
  const [canvasCursor, setCanvasCursor] = useState("default");
  const [dropPreview, setDropPreview] = useState<DropPreview | null>(null);
  const [moveBlocked, setMoveBlocked] = useState(false);

  useEffect(() => {
    const stage = stageRef.current;
    if (!stage) return undefined;
    const measure = () => {
      const rect = stage.getBoundingClientRect();
      const next = { width: Math.max(0, Math.round(rect.width)), height: Math.max(0, Math.round(rect.height)) };
      setSize((previous) => (previous.width === next.width && previous.height === next.height ? previous : next));
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(stage);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    if (size.width < 100 || size.height < 100) return;
    setView((previous) => {
      if (!previous || fitMode) {
        return makeFittedView(size.width, size.height, timeline.totalFrames, timeline.fpsNum, timeline.fpsDen, previous ?? undefined);
      }
      return clampScrollFrame({
        ...previous,
        width: size.width,
        height: size.height,
        scrollY: clamp(previous.scrollY, 0, maxScrollY(timeline.tracks, size.height)),
      });
    });
  }, [size.width, size.height, fitMode, timeline.totalFrames, timeline.fpsNum, timeline.fpsDen, timeline.tracks]);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas || !view) return;
    const context = canvas.getContext("2d");
    if (!context) return;
    drawTimeline(context, timeline, view, editor.playheadFrame, editor.selectedClipIds);
  }, [timeline, view, editor.playheadFrame, editor.selectedClipIds]);

  const setZoom = useCallback((requested: number, anchorX: number) => {
    setFitMode(false);
    setView((previous) => (previous ? zoomAt(previous, requested, anchorX) : previous));
  }, []);

  const zoomBy = useCallback((factor: number) => {
    setFitMode(false);
    setView((previous) => (previous ? zoomAt(previous, previous.pxPerFrame * factor, HEADER_WIDTH + timelineBodyWidth(previous.width) / 2) : previous));
  }, []);

  const fitAll = useCallback(() => {
    setFitMode(true);
    setView((previous) => (previous ? makeFittedView(previous.width, previous.height, timeline.totalFrames, timeline.fpsNum, timeline.fpsDen, previous) : previous));
  }, [timeline.totalFrames, timeline.fpsNum, timeline.fpsDen]);

  // Native wheel listener with passive:false so Ctrl+wheel can zoom without
  // scrolling the QWebEngine page. All mutation is to view state only.
  useEffect(() => {
    const stage = stageRef.current;
    if (!stage) return undefined;
    const onWheel = (event: WheelEvent) => {
      event.preventDefault();
      const rect = stage.getBoundingClientRect();
      if (event.ctrlKey || event.metaKey) {
        const direction = event.deltaY < 0 ? 1 : -1;
        const factor = direction > 0 ? Math.pow(ZOOM_FACTOR, 0.75) : 1 / Math.pow(ZOOM_FACTOR, 0.75);
        const anchor = event.clientX - rect.left;
        setFitMode(false);
        setView((previous) => (previous ? zoomAt(previous, previous.pxPerFrame * factor, anchor) : previous));
        return;
      }
      const canScrollVertically = maxScrollY(timeline.tracks, size.height) > 0;
      const horizontal = event.shiftKey || Math.abs(event.deltaX) > Math.abs(event.deltaY) || !canScrollVertically;
      setView((previous) => {
        if (!previous) return previous;
        if (horizontal) {
          const delta = event.deltaX + event.deltaY;
          return clampScrollFrame(scrollByPixels(previous, delta, 0));
        }
        return { ...previous, scrollY: clamp(previous.scrollY + event.deltaY, 0, maxScrollY(timeline.tracks, previous.height)) };
      });
    };
    stage.addEventListener("wheel", onWheel, { passive: false });
    return () => stage.removeEventListener("wheel", onWheel);
  }, [timeline.tracks, size.height]);

  const hitTest = useCallback((x: number, y: number) => {
    if (!view) return null;
    if (y < RULER_HEIGHT && x >= HEADER_WIDTH) return { mode: "playhead" as const, clip: null };
    const row = layoutTrackRows(timeline.tracks, view.scrollY).rows.find((candidate) => y >= candidate.y && y < candidate.y + candidate.height);
    if (!row || x < HEADER_WIDTH) return { mode: "playhead" as const, clip: null };
    for (const clip of [...row.track.clips].reverse()) {
      const rect = clipGeometry(clip, row, view);
      if (x < rect.x || x > rect.x + rect.width || y < rect.y || y > rect.y + rect.height) continue;
      const edge = Math.min(8, rect.width * 0.24);
      return { mode: x <= rect.x + edge ? "trim-start" as const : x >= rect.x + rect.width - edge ? "trim-end" as const : "move" as const, clip, locked: row.track.locked };
    }
    return { mode: "playhead" as const, clip: null };
  }, [timeline.tracks, view]);

  const localPoint = (event: React.PointerEvent<HTMLDivElement>) => {
    const rect = event.currentTarget.getBoundingClientRect();
    return { x: event.clientX - rect.left, y: event.clientY - rect.top };
  };

  const onPointerDown = (event: React.PointerEvent<HTMLDivElement>) => {
    if (!view || event.button !== 0) return;
    setMoveBlocked(false);
    const { x, y } = localPoint(event);
    const hit = hitTest(x, y);
    if (!hit) return;
    event.currentTarget.focus();
    dispatchEditor({ type: "setPlayhead", frame: Math.floor(xToFrame(x, view)) });
    onSeek?.(Math.min(timeline.totalFrames, Math.max(0, Math.floor(xToFrame(x, view)))));
    if (hit.mode === "playhead") {
      dragRef.current = { mode: "playhead", pointerId: event.pointerId, originFrame: xToFrame(x, view), originStart: 0, originEnd: 0, clipId: null, clipIds: [], moved: false, edit: null, collapseOnClick: false, blocked: false };
      try { event.currentTarget.setPointerCapture(event.pointerId); } catch { /* synthetic pointer event */ }
      setCanvasCursor("col-resize");
      event.preventDefault();
      return;
    }
    const clip = hit.clip as ClipView;
    const toggle = event.ctrlKey || event.metaKey;
    if (toggle) {
      dispatchEditor({ type: "selectClip", clipId: clip.id, mode: "toggle" });
      setCanvasCursor(hit.locked ? "not-allowed" : "grab");
      event.preventDefault();
      return;
    }
    if (hit.locked) {
      dispatchEditor({ type: "selectClip", clipId: clip.id });
      setCanvasCursor("not-allowed");
      event.preventDefault();
      return;
    }
    let clipIds: string[];
    let collapseOnClick = false;
    if (hit.mode === "move" && editor.selectedClipIds.includes(clip.id)) {
      clipIds = [...editor.selectedClipIds];
      collapseOnClick = clipIds.length > 1;
    } else {
      clipIds = [clip.id];
      dispatchEditor({ type: "selectClip", clipId: clip.id });
    }
    dragRef.current = {
      mode: hit.mode, pointerId: event.pointerId, originFrame: xToFrame(x, view),
      originStart: clip.timeline_start, originEnd: clip.timelineEnd, clipId: clip.id, clipIds,
      moved: false, edit: null, collapseOnClick, blocked: false,
    };
    try { event.currentTarget.setPointerCapture(event.pointerId); } catch { /* synthetic pointer event */ }
    setCanvasCursor(hit.mode === "move" ? "grabbing" : hit.mode === "trim-start" ? "w-resize" : "e-resize");
    event.preventDefault();
  };

  const onPointerMove = (event: React.PointerEvent<HTMLDivElement>) => {
    if (!view) return;
    const { x, y } = localPoint(event);
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) {
      const hit = hitTest(x, y);
      setCanvasCursor(!hit || hit.mode === "playhead" ? "default" : ("locked" in hit && hit.locked) ? "not-allowed" : hit.mode === "move" ? "grab" : hit.mode === "trim-start" ? "w-resize" : "e-resize");
      return;
    }
    if (drag.mode === "playhead") {
      dispatchEditor({ type: "setPlayhead", frame: Math.floor(xToFrame(x, view)) });
      onSeek?.(Math.min(timeline.totalFrames, Math.max(0, Math.floor(xToFrame(x, view)))));
      return;
    }
    if (!drag.clipId) return;
    const delta = Math.round(xToFrame(x, view) - drag.originFrame);
    if (delta === 0 && !drag.moved) return;
    drag.moved = true;
    let edit: ClipEdit;
    if (drag.mode === "move") {
      edit = drag.clipIds.length > 1
        ? { type: "moveClips", clipIds: [...drag.clipIds], deltaFrames: delta }
        : { type: "moveClip", clipId: drag.clipId, timelineStart: drag.originStart + delta };
    } else if (drag.mode === "trim-start") {
      edit = { type: "trimClipStart", clipId: drag.clipId, timelineStart: drag.originStart + delta };
    } else {
      edit = { type: "trimClipEnd", clipId: drag.clipId, timelineEnd: drag.originEnd + delta };
    }
    drag.edit = edit;
    let blocked = false;
    if (edit.type === "moveClips") {
      const base = editor.interaction?.base ?? editor.project;
      blocked = applyClipEdit(base, editor.sequenceId, edit) === base && edit.deltaFrames !== 0;
    }
    drag.blocked = blocked;
    setMoveBlocked(blocked);
    setCanvasCursor(blocked ? "not-allowed" : drag.mode === "move" ? "grabbing" : drag.mode === "trim-start" ? "w-resize" : "e-resize");
    dispatchEditor({ type: "previewClipEdit", edit });
  };

  const finishDrag = (event: React.PointerEvent<HTMLDivElement>, cancelled = false) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    if (drag.mode !== "playhead" && drag.moved) {
      if (cancelled) {
        dispatchEditor({ type: "cancelClipEdit" });
        setMoveBlocked(false);
      } else if (drag.blocked) {
        dispatchEditor({ type: "cancelClipEdit" });
        // Keep moveBlocked sticky until the next pointerdown so the blocked state is visible after release.
      } else {
        setMoveBlocked(false);
        if (onCommitEdit && drag.edit) onCommitEdit(drag.edit);
        else dispatchEditor({ type: "commitClipEdit" });
      }
    }
    else if (drag.mode !== "playhead") {
      dispatchEditor({ type: "cancelClipEdit" });
      if (drag.collapseOnClick && drag.clipId) {
        dispatchEditor({ type: "selectClip", clipId: drag.clipId });
      }
      setMoveBlocked(false);
    }
    dragRef.current = null;
    try { event.currentTarget.releasePointerCapture(event.pointerId); } catch { /* capture may already be released */ }
    setCanvasCursor("default");
  };

  const onKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    const key = event.key.toLowerCase();
    if (event.code === "Space" && !event.ctrlKey && !event.metaKey && !event.altKey) {
      event.preventDefault();
      onTogglePlayback?.();
      return;
    }
    if ((event.ctrlKey || event.metaKey) && key === "s") {
      event.preventDefault();
      onSave?.();
      return;
    }
    if ((event.ctrlKey || event.metaKey) && key === "z") {
      event.preventDefault();
      if (editor.interaction) dispatchEditor({ type: "cancelClipEdit" });
      else if (event.shiftKey) (onRedo ?? (() => dispatchEditor({ type: "redo" })))();
      else (onUndo ?? (() => dispatchEditor({ type: "undo" })))();
      return;
    }
    if ((event.ctrlKey || event.metaKey) && key === "y") {
      event.preventDefault();
      (onRedo ?? (() => dispatchEditor({ type: "redo" })))();
      return;
    }
    if (!event.ctrlKey && !event.metaKey && !event.altKey && (event.key === "Delete" || event.key === "Backspace")) {
      event.preventDefault();
      emitDelete(event.shiftKey ? "ripple" : "lift");
      return;
    }
    if ((event.ctrlKey || event.metaKey) && key === "b") {
      event.preventDefault();
      emitSplit();
      return;
    }
    if (event.key === "Escape" && dragRef.current) {
      dispatchEditor({ type: "cancelClipEdit" });
      dragRef.current = null;
      setCanvasCursor("default");
      return;
    }
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    if (event.key === "+" || event.key === "=") {
      event.preventDefault();
      zoomBy(ZOOM_FACTOR);
    } else if (event.key === "-" || event.key === "_") {
      event.preventDefault();
      zoomBy(1 / ZOOM_FACTOR);
    } else if (event.key === "0") {
      event.preventDefault();
      fitAll();
    } else if (event.key === "Home" || event.key === "End") {
      event.preventDefault();
      setFitMode(false);
      setView((previous) => {
        if (!previous) return previous;
        return clampScrollFrame({ ...previous, scrollFrame: event.key === "Home" ? 0 : maxScrollFrame(previous) });
      });
    }
  };

  const clipCount = useMemo(() => timeline.tracks.reduce((count, track) => count + track.clips.length, 0), [timeline.tracks]);
  const maxFrameScroll = view ? maxScrollFrame(view) : 0;
  const zoomValue = view?.pxPerFrame ?? 1;
  const singleSelectedId = editor.selectedClipIds.length === 1 ? editor.selectedClipIds[0] : null;
  const selectedTrack = singleSelectedId
    ? timeline.tracks.find((track) => track.clips.some((clip) => clip.id === singleSelectedId))
    : undefined;
  const selectedClip = selectedTrack?.clips.find((clip) => clip.id === singleSelectedId);
  const selectedTrackLocked = Boolean(selectedTrack?.locked);
  const canSplit = Boolean(selectedClip && !selectedTrackLocked && editor.playheadFrame > selectedClip.timeline_start && editor.playheadFrame < selectedClip.timelineEnd);
  const emitDelete = (mode: "lift" | "ripple") => {
    if (!selectedClip || pendingCommand || selectedTrackLocked) return;
    const edit: ClipEdit = { type: "deleteClip", clipId: selectedClip.id, mode };
    if (onCommitEdit) onCommitEdit(edit); else dispatchEditor({ type: "applyClipEdit", edit });
  };
  const emitSplit = () => {
    if (!selectedClip || !canSplit || pendingCommand) return;
    const suffix = typeof crypto.randomUUID === "function" ? crypto.randomUUID() : `${Date.now()}-${Math.floor(Math.random() * 1e8)}`;
    const edit: ClipEdit = { type: "splitClip", clipId: selectedClip.id, atFrame: editor.playheadFrame, newClipId: `clip_${suffix}` };
    if (onCommitEdit) onCommitEdit(edit); else dispatchEditor({ type: "applyClipEdit", edit });
  };
  const calculateDrop = (clientX: number, clientY: number): DropPreview | null => {
    const stage = stageRef.current;
    if (!stage || !view || !draggedAssetId || pendingCommand) return null;
    const asset = timeline.assets.get(draggedAssetId);
    if (!asset) return null;
    const bounds = stage.getBoundingClientRect();
    const x = clientX - bounds.left;
    const y = clientY - bounds.top;
    const row = layoutTrackRows(timeline.tracks, view.scrollY).rows.find((candidate) => y >= candidate.y && y < candidate.y + candidate.height);
    if (!row || x < HEADER_WIDTH - 0.5 || y < RULER_HEIGHT - 0.5) return null;
    const frame = Math.max(0, Math.round(xToFrame(x, view)));
    const validation = validateAddClip(timeline.project, timeline.sequence.id, asset.id, row.track.id, frame);
    return {
      trackId: row.track.id, trackName: row.track.name, frame, x: frameToX(frame, view), y: row.y + 5,
      width: asset.duration_frames * view.pxPerFrame, height: row.height - 10,
      valid: validation.ok, code: validation.code, message: validation.message, assetName: asset.name,
    };
  };
  const onAssetDragOver = (event: React.DragEvent<HTMLDivElement>) => {
    if (!draggedAssetId) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
    setDropPreview(calculateDrop(event.clientX, event.clientY));
  };
  const onAssetDragLeave = (event: React.DragEvent<HTMLDivElement>) => {
    if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDropPreview(null);
  };
  const onAssetDrop = (event: React.DragEvent<HTMLDivElement>) => {
    if (!draggedAssetId) return;
    event.preventDefault();
    const drop = calculateDrop(event.clientX, event.clientY);
    setDropPreview(null);
    if (drop?.valid && !pendingCommand) {
      const suffix = typeof crypto.randomUUID === "function" ? crypto.randomUUID() : `${Date.now()}-${Math.floor(Math.random() * 1e8)}`;
      const edit: ClipEdit = { type: "addClip", assetId: draggedAssetId, trackId: drop.trackId, timelineStart: drop.frame, newClipId: `clip_${suffix}` };
      if (onCommitEdit) onCommitEdit(edit); else dispatchEditor({ type: "applyClipEdit", edit });
    }
    onAssetDragEnd?.();
  };
  const undoDepth = serverHistory ? serverHistory.undo_depth : editor.past.length;
  const redoDepth = serverHistory ? serverHistory.redo_depth : editor.future.length;
  const canUndo = serverHistory ? serverHistory.can_undo : editor.past.length > 0 || Boolean(editor.interaction);
  const canRedo = serverHistory ? serverHistory.can_redo : editor.future.length > 0;

  return (
    <section className="timeline-panel" data-testid="timeline-panel" aria-label="Editable local canonical timeline">
      <div className="timeline-toolbar">
        <div className="timeline-heading">
          <span className="timeline-glyph" aria-hidden="true">
            <i /><i /><i /><i />
          </span>
          <div>
            <div className="eyebrow">TIMELINE</div>
            <div className="sequence-name" title={timeline.sequence.name}>{timeline.sequence.name}</div>
          </div>
        </div>
        <div className="playhead-readout" aria-live="polite">
          <span className="readout-label">PLAYHEAD</span>
          <span className="readout-time">{formatFrameTimecode(editor.playheadFrame, timeline.fpsNum, timeline.fpsDen)}</span>
          <span className="frame-chip">frame {editor.playheadFrame}</span>
          {editor.selectedClipIds.length > 0 && (
            <span className="selection-chip" title={editor.selectedClipIds.join(" ")}>
              {editor.selectedClipIds.length === 1 ? `SELECTED ${editor.selectedClipIds[0]}` : `${editor.selectedClipIds.length} CLIPS SELECTED`}
            </span>
          )}
          {(moveBlocked || Boolean(editor.interaction?.blocked)) && (
            <span className="selection-chip selection-chip-blocked" data-testid="move-blocked" role="status" title="Strict group delta rejected: overlap, negative time, or locked track. No Clips were moved.">
              MOVE BLOCKED · no change committed
            </span>
          )}
        </div>
        <div className="history-group" aria-label="Edit history">
          <button type="button" className="history-button" disabled={pendingCommand || !canUndo || Boolean(editor.interaction)} onClick={() => onUndo ? onUndo() : dispatchEditor({ type: "undo" })} aria-label="Undo" title="Undo (Ctrl+Z)">↶ Undo <span>{undoDepth}</span></button>
          <button type="button" className="history-button" disabled={pendingCommand || !canRedo || !!editor.interaction} onClick={() => onRedo ? onRedo() : dispatchEditor({ type: "redo" })} aria-label="Redo" title="Redo (Ctrl+Shift+Z / Ctrl+Y)">Redo ↷ <span>{redoDepth}</span></button>
        </div>
        <div className="edit-actions" aria-label="Basic clip edit actions">
          <button type="button" className="edit-button" disabled={pendingCommand || !canSplit} onClick={emitSplit} aria-label="Split clip at playhead" title="Split selected clip at playhead (Ctrl+B)">SPLIT</button>
        <button type="button" className="edit-button" disabled={pendingCommand || !selectedClip || selectedTrackLocked} onClick={() => emitDelete("lift")} aria-label="Delete clip leaving gap" title={selectedTrackLocked ? "Track is locked; unlock it before editing" : "Delete selected clip, leave gap (Delete)"}>DELETE</button>
        <button type="button" className="edit-button" disabled={pendingCommand || !selectedClip || selectedTrackLocked} onClick={() => emitDelete("ripple")} aria-label="Ripple delete clip" title={selectedTrackLocked ? "Track is locked; unlock it before editing" : "Delete and close gap in this track (Shift+Delete)"}>RIPPLE</button>
        </div>
        <div className="zoom-controls" aria-label="Timeline view controls">
          <button type="button" className="icon-button" onClick={() => zoomBy(1 / ZOOM_FACTOR)} aria-label="Zoom out" title="Zoom out (−)">−</button>
          <input
            className="zoom-slider"
            aria-label="Zoom scale"
            type="range"
            min={MIN_PX_PER_FRAME}
            max={MAX_PX_PER_FRAME}
            step={0.05}
            value={clamp(zoomValue, MIN_PX_PER_FRAME, MAX_PX_PER_FRAME)}
            onChange={(event) => {
              const anchor = view ? HEADER_WIDTH + timelineBodyWidth(view.width) / 2 : 0;
              setZoom(Number(event.target.value), anchor);
            }}
          />
          <button type="button" className="icon-button" onClick={() => zoomBy(ZOOM_FACTOR)} aria-label="Zoom in" title="Zoom in (+)">+</button>
          <span className="zoom-value" aria-label="Current horizontal scale">{zoomValue.toFixed(2)} px/f</span>
          <button type="button" className={`fit-button ${fitMode ? "is-active" : ""}`} onClick={fitAll} title="Fit timeline (0)">FIT</button>
        </div>
      </div>

      <div
        ref={stageRef}
        className="timeline-stage"
        data-testid="timeline-stage"
        data-ready={view ? "true" : "false"}
        data-playhead-frame={editor.playheadFrame}
        data-total-frames={timeline.totalFrames}
        data-track-count={timeline.tracks.length}
        data-video-tracks={timeline.videoTracks.length}
        data-audio-tracks={timeline.audioTracks.length}
        data-clip-count={clipCount}
        data-px-per-frame={view ? view.pxPerFrame.toFixed(4) : "0"}
        data-scroll-frame={view ? view.scrollFrame.toFixed(3) : "0"}
        data-scroll-y={view ? view.scrollY.toFixed(2) : "0"}
        data-viewport-width={size.width}
        data-viewport-height={size.height}
        data-selected-clip={editor.selectedClipIds.join(" ")}
        data-selected-count={editor.selectedClipIds.length}
        data-move-blocked={(moveBlocked || Boolean(editor.interaction?.blocked)) ? "true" : "false"}
        data-interaction={editor.interaction ? "true" : "false"}
        data-dirty={editor.dirty ? "true" : "false"}
        data-history-past={undoDepth}
        data-history-future={redoDepth}
        data-pending={pendingCommand ? "true" : "false"}
        tabIndex={0}
        role="application"
        aria-label="Timeline canvas. Click a clip to select, drag its body to move, drag either edge to trim, click or drag the ruler to set playhead. Ctrl+Z undo, Ctrl+Shift+Z redo. Mouse wheel scrolls, Ctrl plus wheel zooms, 0 fits."
        style={{ cursor: canvasCursor }}
        onKeyDown={onKeyDown}
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={(event) => finishDrag(event)}
        onPointerCancel={(event) => finishDrag(event, true)}
        onDragOver={onAssetDragOver}
        onDragLeave={onAssetDragLeave}
        onDrop={onAssetDrop}
      >
        <canvas ref={canvasRef} className="timeline-canvas" aria-hidden="true" />
        {dropPreview && (
          <div
            className={`drop-ghost ${dropPreview.valid ? "is-valid" : "is-invalid"}`}
            data-testid="drop-ghost" data-valid={dropPreview.valid ? "true" : "false"}
            data-track-id={dropPreview.trackId} data-frame={dropPreview.frame} data-code={dropPreview.code ?? ""}
            style={{ left: dropPreview.x, top: dropPreview.y, width: Math.max(120, dropPreview.width), height: dropPreview.height }}
          >
            <span>{dropPreview.valid ? `＋ ${dropPreview.assetName} · ${dropPreview.trackName} · f${dropPreview.frame}` : `${dropPreview.code}: ${dropPreview.message}`}</span>
          </div>
        )}
        {!view && <div className="timeline-loading">Measuring timeline viewport…</div>}
      </div>

      <div className="timeline-bottom">
        <div className="timeline-foot-summary">
          <span><b>{timeline.totalFrames}</b> frames</span>
          <span className="separator-dot" />
          <span><b>{formatSeconds(timeline.totalFrames, timeline.fpsNum, timeline.fpsDen)} s</b></span>
          <span className="separator-dot" />
          <span>end exclusive <code>frame {timeline.totalFrames}</code></span>
          {timeline.reservedTransitions > 0 && (
            <><span className="separator-dot" /><span>{timeline.reservedTransitions} reserved transition (not rendered)</span></>
          )}
          <span className="separator-dot" />
          <span className={editor.dirty ? "draft-indicator dirty" : "draft-indicator"}>{editor.dirty ? "LOCAL DRAFT · not written to Python" : "clean · synced snapshot"}</span>
        </div>
        <div className="timeline-help">drag clip / edge handles · click ruler to seek · <kbd>Ctrl Z</kbd> undo · wheel/ctrl+wheel viewport</div>
      </div>
      <div className="horizontal-scroll-row">
        <span className="scroll-label">SCROLL</span>
        <input
          aria-label="Timeline horizontal scroll"
          type="range"
          min={0}
          max={Math.max(maxFrameScroll, 0.001)}
          step={0.05}
          value={view ? clamp(view.scrollFrame, 0, Math.max(maxFrameScroll, 0.001)) : 0}
          disabled={!view || maxFrameScroll <= 0}
          onChange={(event) => {
            setFitMode(false);
            setView((previous) => (previous ? clampScrollFrame({ ...previous, scrollFrame: Number(event.target.value) }) : previous));
          }}
        />
        <span className="scroll-foot">{maxFrameScroll > 0 ? `0 … ${Math.round(maxFrameScroll)} f` : "zoom in to pan"}</span>
      </div>
    </section>
  );
}
