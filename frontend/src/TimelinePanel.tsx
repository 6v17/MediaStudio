import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { drawTimeline } from "./drawTimeline";
import type { DerivedTimeline, TimelineSnapshot } from "./model";
import {
  HEADER_WIDTH,
  MAX_PX_PER_FRAME,
  MIN_PX_PER_FRAME,
  RULER_HEIGHT,
  ZOOM_FACTOR,
  clamp,
  clampScrollFrame,
  formatFrameTimecode,
  formatSeconds,
  makeFittedView,
  maxScrollFrame,
  maxScrollY,
  scrollByPixels,
  timelineBodyWidth,
  zoomAt,
  type TimelineView,
} from "./timelineMath";

interface Props {
  timeline: DerivedTimeline;
  snapshot: TimelineSnapshot;
}

interface ViewportSize {
  width: number;
  height: number;
}

export function TimelinePanel({ timeline, snapshot }: Props) {
  const stageRef = useRef<HTMLDivElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const [size, setSize] = useState<ViewportSize>({ width: 0, height: 0 });
  const [view, setView] = useState<TimelineView | null>(null);
  const [fitMode, setFitMode] = useState(true);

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
    drawTimeline(context, timeline, view, snapshot.playhead_frame);
  }, [timeline, view, snapshot.playhead_frame]);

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

  const onKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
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

  return (
    <section className="timeline-panel" data-testid="timeline-panel" aria-label="Read-only canonical timeline">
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
          <span className="readout-time">{formatFrameTimecode(snapshot.playhead_frame, timeline.fpsNum, timeline.fpsDen)}</span>
          <span className="frame-chip">frame {snapshot.playhead_frame}</span>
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
        data-playhead-frame={snapshot.playhead_frame}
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
        tabIndex={0}
        role="application"
        aria-label="Timeline canvas. Read only. Mouse wheel scrolls, Ctrl plus wheel zooms, plus and minus zoom, 0 fits."
        onKeyDown={onKeyDown}
      >
        <canvas ref={canvasRef} className="timeline-canvas" aria-hidden="true" />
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
        </div>
        <div className="timeline-help">wheel scroll · shift+wheel horizontal · ctrl+wheel zoom · <kbd>0</kbd> fit</div>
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
