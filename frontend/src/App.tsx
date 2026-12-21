import { useEffect, useMemo, useState } from "react";
import { connectWebChannel, hasQtTransport, type BridgeStatus } from "./bridge";
import demoRaw from "./fixtures/demoSnapshot.json";
import {
  deriveTimeline,
  parsePreview,
  parseTimelineSnapshot,
  type PreviewPayload,
  type TimelineSnapshot,
} from "./model";
import { TimelinePanel } from "./TimelinePanel";
import { formatFrameTimecode, formatSeconds } from "./timelineMath";

const FALLBACK_SNAPSHOT = parseTimelineSnapshot(demoRaw);
const HAS_QT = hasQtTransport();

function statusCopy(status: BridgeStatus): { title: string; subtitle: string; tone: string } {
  switch (status) {
    case "connected":
      return { title: "Python connected", subtitle: "Qt WebChannel · live read-only snapshot", tone: "live" };
    case "connecting":
      return { title: "Connecting to Python", subtitle: "Qt WebChannel handshake…", tone: "pending" };
    case "error":
      return { title: "Bridge error", subtitle: "See application log", tone: "error" };
    default:
      return { title: "Browser fixture", subtitle: "Checked-in canonical demo snapshot", tone: "fixture" };
  }
}

export function App() {
  const [snapshot, setSnapshot] = useState<TimelineSnapshot | null>(HAS_QT ? null : FALLBACK_SNAPSHOT);
  const [preview, setPreview] = useState<PreviewPayload | null>(null);
  const [status, setStatus] = useState<BridgeStatus>(HAS_QT ? "connecting" : "fixture");
  const [statusDetail, setStatusDetail] = useState<string>("");
  const [bridgeError, setBridgeError] = useState<string>("");

  useEffect(() => connectWebChannel({
    onSnapshot(raw) {
      try {
        setSnapshot(parseTimelineSnapshot(JSON.parse(raw)));
        setBridgeError("");
      } catch (error) {
        setStatus("error");
        setBridgeError(error instanceof Error ? error.message : String(error));
      }
    },
    onPreview(raw) {
      try {
        setPreview(parsePreview(JSON.parse(raw)));
      } catch (error) {
        setBridgeError(error instanceof Error ? error.message : String(error));
      }
    },
    onStatus(next, detail) {
      setStatus(next);
      setStatusDetail(detail ?? "");
      if (next !== "error") setBridgeError("");
    },
  }), []);

  const timeline = useMemo(() => (snapshot ? deriveTimeline(snapshot) : null), [snapshot]);

  if (!snapshot || !timeline) {
    return (
      <div className="app-shell loading-shell" data-ui-ready="false" data-connection={status}>
        <div className="boot-card">
          <div className="brand-mark large"><span /><span /><span /></div>
          <div className="boot-title">MediaStudio</div>
          <div className="boot-message">{status === "error" ? bridgeError || "The Python snapshot contract could not be read." : "Waiting for the canonical project snapshot from Python…"}</div>
          <div className="boot-bar"><i /></div>
        </div>
      </div>
    );
  }

  const { project, sequence } = timeline;
  const copy = statusCopy(status);
  const clipCount = timeline.tracks.reduce((count, track) => count + track.clips.length, 0);
  const fpsApprox = timeline.fpsNum / timeline.fpsDen;
  const previewFrame = preview ? preview.frame : snapshot.playhead_frame;

  return (
    <div
      className="app-shell"
      data-ui-ready="true"
      data-connection={status}
      data-revision={snapshot.revision}
      data-playhead-frame={snapshot.playhead_frame}
      data-total-frames={timeline.totalFrames}
      data-track-count={timeline.tracks.length}
      data-video-tracks={timeline.videoTracks.length}
      data-audio-tracks={timeline.audioTracks.length}
      data-clip-count={clipCount}
      data-project-id={project.id}
      data-sequence-id={sequence.id}
    >
      <header className="topbar">
        <div className="brand-lockup">
          <div className="brand-mark" aria-hidden="true"><span /><span /><span /><span /></div>
          <div>
            <div className="brand-name">MediaStudio</div>
            <div className="brand-sub">EDITING WORKSPACE</div>
          </div>
        </div>
        <div className="topbar-divider" />
        <div className="project-heading">
          <div className="eyebrow">PROJECT <span className="path-slash">/</span> CANONICAL JSON</div>
          <h1>{project.name}</h1>
        </div>
        <div className="topbar-right">
          <div className="connection-status" data-testid="connection-status" title={statusDetail || bridgeError}>
            <span className={`connection-dot ${copy.tone}`} />
            <div>
              <div className="connection-title">{copy.title}</div>
              <div className="connection-sub">{copy.subtitle}</div>
            </div>
          </div>
          <div className="phase-badge">
            <span>PHASE 1.3.1</span>
            <b>READ ONLY</b>
          </div>
        </div>
      </header>

      <main className="workspace">
        <section className="upper-deck">
          <div className="preview-card">
            <div className="preview-viewport">
              {preview ? (
                <img src={preview.data_url} alt={`Canonical MLT preview at sequence frame ${preview.frame}`} draggable={false} />
              ) : (
                <div className="preview-placeholder">
                  <div className="preview-placeholder-mark">MS</div>
                  <div>{status === "connected" ? "Waiting for canonical MLT preview…" : "MLT preview is supplied by the Python host."}</div>
                </div>
              )}
              <div className="preview-topline"><span>PROGRAM</span><span className="monitor-badge">CANONICAL</span></div>
              <div className="preview-bottomline">
                <span className="preview-frame-tag">FRAME {String(previewFrame).padStart(3, "0")}</span>
                <span>{formatFrameTimecode(previewFrame, timeline.fpsNum, timeline.fpsDen)}</span>
              </div>
            </div>
            <div className="preview-caption">
              <div>
                <div className="eyebrow">COMPILED PREVIEW</div>
                <div className="preview-sequence">{sequence.width} × {sequence.height} <span>·</span> {timeline.fpsNum}/{timeline.fpsDen} fps</div>
              </div>
              <div className="preview-badge-small">MLT 7.42.0</div>
            </div>
          </div>

          <aside className="overview-card">
            <div className="overview-top">
              <div>
                <div className="eyebrow">SEQUENCE OVERVIEW</div>
                <h2>{sequence.name}</h2>
                <div className="sequence-id">{sequence.id}</div>
              </div>
              <div className="read-only-seal">
                <svg width="15" height="15" viewBox="0 0 24 24" fill="none" aria-hidden="true"><rect x="5" y="10" width="14" height="10" rx="2.5" stroke="currentColor" strokeWidth="1.8"/><path d="M8 10V7.5a4 4 0 0 1 8 0V10" stroke="currentColor" strokeWidth="1.8"/></svg>
                READ-ONLY VIEW
              </div>
            </div>
            <div className="spec-grid">
              <div className="spec-card"><span className="spec-label">PLAYHEAD</span><strong className="spec-time">{formatFrameTimecode(snapshot.playhead_frame, timeline.fpsNum, timeline.fpsDen)}</strong><small>frame {snapshot.playhead_frame} of {timeline.totalFrames}</small></div>
              <div className="spec-card"><span className="spec-label">DURATION</span><strong>{timeline.totalFrames}<em>f</em></strong><small>{formatSeconds(timeline.totalFrames, timeline.fpsNum, timeline.fpsDen)} seconds</small></div>
              <div className="spec-card"><span className="spec-label">TRACKS</span><strong>{timeline.videoTracks.length}<em>V</em> · {timeline.audioTracks.length}<em>A</em></strong><small>{clipCount} clips · {timeline.sequence.transitions.length} reserved transition</small></div>
              <div className="spec-card"><span className="spec-label">FRAME GRID</span><strong>{timeline.fpsNum}<em>/</em>{timeline.fpsDen}</strong><small>{fpsApprox.toFixed(fpsApprox % 1 === 0 ? 0 : 3)} fps · integer frames</small></div>
            </div>
            <div className="contract-note">
              <span className="contract-note-mark">i</span>
              <span><b>Snapshot rev {snapshot.revision}</b> embeds the canonical Project JSON unchanged. Zoom and scroll only change the viewport; no clips, frames, or tracks are modified.</span>
            </div>
          </aside>
        </section>

        <TimelinePanel key={`${project.id}:${snapshot.sequence_id}`} timeline={timeline} snapshot={snapshot} />
      </main>

      {bridgeError && status === "error" && <div className="error-toast">{bridgeError}</div>}
    </div>
  );
}
