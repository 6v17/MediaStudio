import { useEffect, useMemo, useReducer, useRef, useState } from "react";
import { addTrackCommand, cancelExport, chooseMediaFiles, connectWebChannel, createSequence, exportMp4Dialog, getAssetThumbnail, hasQtTransport, newProjectDialog, openProjectDialog, relinkMediaAssetDialog, removeMediaAsset, removeTrackCommand, reportPreviewDisplayed, revealMediaAsset, saveProjectAsDialog, selectSequence, sendClipEdit, sendDiscardRecovery, sendPlayback, sendRecoverAutosave, sendRedo, sendSaveProject, sendUndo, setTrackEnabledCommand, setTrackLockedCommand, type AudioMonitorStatus, type BridgeStatus, type CommandResponse, type ExportStatus, type MediaImportStatus, type PlaybackStateInfo, type ThumbnailResponse } from "./bridge";
import { AssetLibrary } from "./AssetLibrary";
import demoRaw from "./fixtures/demoSnapshot.json";
import {
  IDENTITY_CLIP_TRANSFORM,
  deriveTimeline,
  parsePreview,
  parseTimelineSnapshot,
  previewTicketReason,
  type ClipView,
  type PreviewContext,
  type PreviewPayload,
  type TimelineSnapshot,
} from "./model";
import { TimelinePanel } from "./TimelinePanel";
import { formatFrameTimecode, formatSeconds } from "./timelineMath";
import {
  createEditorState, editorReducer, editorSnapshot, numericClipEdit, planAssetPlacement,
  type AssetPlacementMode, type ClipEdit, type NumericClipField,
} from "./editor";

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

type ClipInspectorDraft = Record<NumericClipField, string>;

const EMPTY_INSPECTOR_DRAFT: ClipInspectorDraft = {
  timelineStart: "", sourceIn: "", sourceOut: "", x: "", y: "", width: "", height: "",
};

type InspectorFieldDef = {
  field: NumericClipField;
  label: string;
  testId: string;
  hint: string;
  ariaLabel: string;
  mode: "frames" | "normalized";
};

const INSPECTOR_FRAME_FIELDS: InspectorFieldDef[] = [
  { field: "timelineStart", label: "TIMELINE START", testId: "clip-property-timeline-start", hint: "Move the clip on the timeline without changing source in/out.", ariaLabel: "Clip timeline start (frames)", mode: "frames" },
  { field: "sourceIn", label: "SOURCE IN", testId: "clip-property-source-in", hint: "Trim the left edge: timeline start moves with source in; timeline end stays fixed.", ariaLabel: "Clip source in (frames)", mode: "frames" },
  { field: "sourceOut", label: "SOURCE OUT", testId: "clip-property-source-out", hint: "Trim the right edge: timeline end moves; timeline start stays fixed.", ariaLabel: "Clip source out (frames)", mode: "frames" },
];

const INSPECTOR_TRANSFORM_FIELDS: InspectorFieldDef[] = [
  { field: "x", label: "X", testId: "clip-property-transform-x", hint: "Normalized left position on the Sequence canvas (0 to 1 top-left origin); shrink WIDTH before moving X from full frame.", ariaLabel: "Clip transform x position (normalized 0 to 1)", mode: "normalized" },
  { field: "y", label: "Y", testId: "clip-property-transform-y", hint: "Normalized top position on the Sequence canvas (0 to 1 top-left origin); shrink HEIGHT before moving Y from full frame.", ariaLabel: "Clip transform y position (normalized 0 to 1)", mode: "normalized" },
  { field: "width", label: "WIDTH", testId: "clip-property-transform-width", hint: "Normalized width on the Sequence canvas; X + width must be at most 1.", ariaLabel: "Clip transform width (normalized 0 to 1)", mode: "normalized" },
  { field: "height", label: "HEIGHT", testId: "clip-property-transform-height", hint: "Normalized height on the Sequence canvas; Y + height must be at most 1.", ariaLabel: "Clip transform height (normalized 0 to 1)", mode: "normalized" },
];

function inspectorFieldValue(clip: ClipView, field: NumericClipField): number {
  if (field === "timelineStart") return clip.timeline_start;
  if (field === "sourceIn") return clip.source_in;
  if (field === "sourceOut") return clip.source_out;
  return (clip.transform ?? IDENTITY_CLIP_TRANSFORM)[field];
}

function inspectorDraftFor(clip: ClipView | null): ClipInspectorDraft {
  if (!clip) return { ...EMPTY_INSPECTOR_DRAFT };
  const transform = clip.transform ?? IDENTITY_CLIP_TRANSFORM;
  return {
    timelineStart: String(clip.timeline_start),
    sourceIn: String(clip.source_in),
    sourceOut: String(clip.source_out),
    x: String(transform.x),
    y: String(transform.y),
    width: String(transform.width),
    height: String(transform.height),
  };
}

function ClipInspector({ clip, assetDurationFrames, fpsNum, fpsDen, disabled, locked, onCommit }: {
  clip: ClipView | null;
  assetDurationFrames: number;
  fpsNum: number;
  fpsDen: number;
  disabled: boolean;
  locked: boolean;
  onCommit: (edit: ClipEdit) => void;
}) {
  const [draft, setDraft] = useState<ClipInspectorDraft>({ ...EMPTY_INSPECTOR_DRAFT });
  const [error, setError] = useState("");
  useEffect(() => {
    setDraft(inspectorDraftFor(clip));
    setError("");
  }, [clip?.id, clip?.timeline_start, clip?.source_in, clip?.source_out, clip?.transform?.x, clip?.transform?.y, clip?.transform?.width, clip?.transform?.height]);
  if (!clip) return null;
  const currentTransform = clip.transform ?? IDENTITY_CLIP_TRANSFORM;
  const isIdentityTransform = currentTransform.x === 0 && currentTransform.y === 0
    && currentTransform.width === 1 && currentTransform.height === 1;
  const syncDraft = (field: NumericClipField) => {
    setDraft((current) => ({ ...current, [field]: String(inspectorFieldValue(clip, field)) }));
  };
  const apply = (field: NumericClipField) => {
    if (disabled || locked) return;
    const raw = draft[field].trim();
    const value = raw === "" ? Number.NaN : Number(raw);
    const result = numericClipEdit(clip, field, value, assetDurationFrames);
    if (!result.ok) { setError(result.message); return; }
    setError("");
    if (!result.edit) { syncDraft(field); return; }
    onCommit(result.edit);
  };
  const resetTransform = () => {
    if (disabled || locked || isIdentityTransform) return;
    setError("");
    onCommit({ type: "setClipTransform", clipId: clip.id, transform: { ...IDENTITY_CLIP_TRANSFORM } });
  };
  const renderField = ({ field, label, testId, hint, ariaLabel, mode }: InspectorFieldDef) => (
    <label key={field} className="clip-inspector-field">
      <span>{label}</span>
      <input
        type="number"
        inputMode={mode === "frames" ? "numeric" : "decimal"}
        step={mode === "frames" ? 1 : "any"}
        min={0}
        max={mode === "normalized" ? 1 : undefined}
        value={draft[field]}
        disabled={disabled || locked}
        aria-label={ariaLabel}
        title={hint}
        aria-invalid={error ? true : undefined}
        data-testid={testId}
        onChange={(event) => { setDraft((current) => ({ ...current, [field]: event.target.value })); setError(""); }}
        onBlur={() => apply(field)}
        onKeyDown={(event) => {
          if (event.key === "Enter") { event.preventDefault(); event.currentTarget.blur(); }
          else if (event.key === "Escape") { event.preventDefault(); syncDraft(field); setError(""); }
        }}
      />
    </label>
  );
  return (
    <section className={`clip-inspector ${locked ? "is-locked" : ""}`} data-testid="clip-inspector" aria-label="Selected clip numeric properties">
      <div className="clip-inspector-head">
        <span className="eyebrow">CLIP INSPECTOR</span>
        <span className="clip-inspector-name" title={clip.name || clip.assetName || clip.id}>{clip.name || clip.assetName || clip.id}</span>
      </div>
      <div className="clip-inspector-fields">
        {INSPECTOR_FRAME_FIELDS.map(renderField)}
      </div>
      <div className="clip-inspector-transform-head">
        <span className="eyebrow clip-inspector-group-label">TRANSFORM · NORMALIZED 0–1</span>
        <button
          type="button"
          className="clip-inspector-reset"
          data-testid="clip-transform-reset"
          aria-label="Reset transform to full frame"
          title="Reset transform to full frame: x 0, y 0, width 1, height 1"
          disabled={disabled || locked || isIdentityTransform}
          onClick={resetTransform}
        >RESET TRANSFORM</button>
      </div>
      <div className="clip-inspector-fields clip-inspector-transform-fields">
        {INSPECTOR_TRANSFORM_FIELDS.map(renderField)}
      </div>
      <div className="clip-inspector-transform-hint" data-testid="clip-inspector-transform-hint">
        Normalized 0–1 of sequence canvas: X/Y = top-left, W/H = size. Shrink W/H before moving X/Y.
      </div>
      <div className="clip-inspector-foot">
        {error
          ? <span className="clip-inspector-error" role="alert">{error}</span>
          : locked
            ? <span className="clip-inspector-lock">TRACK LOCKED · unlock the track to edit</span>
            : <span>end f{clip.timelineEnd} · {clip.durationFrames} frames · {fpsNum}/{fpsDen} fps</span>}
        <small>frames int · transform decimal · Enter / blur applies</small>
      </div>
    </section>
  );
}

export function App() {
  const [snapshot, setSnapshot] = useState<TimelineSnapshot | null>(HAS_QT ? null : FALLBACK_SNAPSHOT);
  const [preview, setPreview] = useState<PreviewPayload | null>(null);
  const [previewContext, setPreviewContext] = useState<PreviewContext | null>(null);
  const previewContextRef = useRef<PreviewContext | null>(null);
  const lastPreviewTicketRef = useRef<{ generation: number; epoch: number; frame: number } | null>(null);
  const displayedJobRef = useRef<number | null>(null);
  const [previewAcceptedCount, setPreviewAcceptedCount] = useState(0);
  const [previewRejectedCount, setPreviewRejectedCount] = useState(0);
  const [status, setStatus] = useState<BridgeStatus>(HAS_QT ? "connecting" : "fixture");
  const [statusDetail, setStatusDetail] = useState<string>("");
  const [bridgeError, setBridgeError] = useState<string>("");
  const [editor, dispatchEditor] = useReducer(editorReducer, FALLBACK_SNAPSHOT, createEditorState);
  const [pendingCommand, setPendingCommand] = useState<"edit" | "undo" | "redo" | "save" | "recovery" | "import" | "project" | null>(null);
  const [playback, setPlayback] = useState<PlaybackStateInfo>({ state: "paused", frame: 75, total_frames: 240, fps_num: 30, fps_den: 1, revision: 1 });
  const [importStatus, setImportStatus] = useState<MediaImportStatus | null>(null);
  const [libraryOpen, setLibraryOpen] = useState(false);
  const [libraryView, setLibraryView] = useState<"grid" | "list">("grid");
  const [selectedAssetId, setSelectedAssetId] = useState<string | null>(null);
  const [thumbnails, setThumbnails] = useState<Record<string, ThumbnailResponse>>({});
  const [libraryError, setLibraryError] = useState("");
  const [libraryBusy, setLibraryBusy] = useState(false);
  const [draggedAssetId, setDraggedAssetId] = useState<string | null>(null);
  const [projectMenuOpen, setProjectMenuOpen] = useState(false);
  const [managedTrackId, setManagedTrackId] = useState<string | null>(null);
  const [exportStatus, setExportStatus] = useState<ExportStatus | null>(null);
  const [audioMonitor, setAudioMonitor] = useState<AudioMonitorStatus>({ state: "idle" });
  const requestedThumbnails = useRef<Set<string>>(new Set());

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
        const decoded = parsePreview(JSON.parse(raw));
        if (!decoded) { setPreview(null); return; }
        if (!decoded.ticket) { setPreview(decoded); return; }
        const firstReason = previewTicketReason(decoded, previewContextRef.current, lastPreviewTicketRef.current);
        if (firstReason) { setPreviewRejectedCount((count) => count + 1); return; }
        // Decode before commit, then validate the same ticket again. This is the
        // formal React-side gate; a stale image is never allowed to replace a newer one.
        const image = new Image();
        image.onload = () => {
          const reason = previewTicketReason(decoded, previewContextRef.current, lastPreviewTicketRef.current);
          if (reason) { setPreviewRejectedCount((count) => count + 1); return; }
          const ticket = decoded.ticket!;
          lastPreviewTicketRef.current = { generation: ticket.generation, epoch: ticket.epoch, frame: ticket.frame };
          displayedJobRef.current = ticket.job_id;
          setPreview(decoded);
          setPreviewAcceptedCount((count) => count + 1);
          const jsDisplayed = performance.now();
          requestAnimationFrame(() => {
            if (displayedJobRef.current === ticket.job_id) reportPreviewDisplayed(JSON.stringify({ ticket, js_displayed_ms: jsDisplayed }));
          });
        };
        image.onerror = () => setPreviewRejectedCount((count) => count + 1);
        image.src = decoded.data_url;
      } catch (error) {
        setBridgeError(error instanceof Error ? error.message : String(error));
      }
    },
    onPreviewContext(raw) {
      try {
        const next = JSON.parse(raw) as PreviewContext;
        previewContextRef.current = next;
        setPreviewContext(next);
        setPreview((current) => {
          const ticket = current?.ticket;
          if (!ticket) return current;
          if (ticket.generation !== next.generation || ticket.revision !== next.revision || ticket.sequence_id !== next.sequence_id) return null;
          return current;
        });
      } catch { /* malformed preview context is ignored; Gate will reject formal tickets without context */ }
    },
    onCommandCompleted(result) {
      if (result.ok && result.snapshot) {
        try { setSnapshot(parseTimelineSnapshot(result.snapshot)); } catch { /* snapshotChanged is authoritative */ }
      }
    },
    onStatus(next, detail) {
      setStatus(next);
      setStatusDetail(detail ?? "");
      if (next !== "error") setBridgeError("");
    },
    onPlayback(raw) {
      try {
        const info = JSON.parse(raw) as PlaybackStateInfo;
        setPlayback(info);
        dispatchEditor({ type: "setPlayhead", frame: info.frame });
      } catch { /* malformed playback payload is ignored */ }
    },
    onMediaImport(raw) {
      try {
        const next = JSON.parse(raw) as MediaImportStatus;
        setImportStatus(next);
        if (next.state === "done" && (next.counts?.imported ?? 0) > 0) setLibraryOpen(true);
      } catch { /* ignore malformed import status */ }
    },
    onThumbnail(raw) {
      try {
        const thumb = JSON.parse(raw) as ThumbnailResponse;
        if (thumb.asset_id) setThumbnails((previous) => ({ ...previous, [thumb.asset_id as string]: thumb }));
      } catch { /* ignore malformed thumbnail signal */ }
    },
    onExport(raw) {
      try { setExportStatus(JSON.parse(raw) as ExportStatus); } catch { /* ignore malformed export status */ }
    },
    onAudioMonitor(raw) {
      try { setAudioMonitor(JSON.parse(raw) as AudioMonitorStatus); } catch { /* ignore malformed audio monitor status */ }
    },
  }), []);

  // Python is authoritative for the saved snapshot. A clean local draft accepts
  // live read-only playhead updates; dirty edits are not overwritten and are not
  // written back yet (Phase 1.3.3).
  useEffect(() => {
    if (snapshot && !editor.dirty && !editor.interaction) dispatchEditor({ type: "resetFromSnapshot", snapshot, preserveSelection: true });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [snapshot]);
  useEffect(() => {
    if (!snapshot) return;
    const sequence = snapshot.project.sequences.find((candidate) => candidate.id === snapshot.sequence_id);
    const tracks = sequence?.tracks ?? [];
    if (!tracks.some((track) => track.id === managedTrackId)) setManagedTrackId(tracks[0]?.id ?? null);
  }, [snapshot, managedTrackId]);

  const localSnapshot = useMemo(() => editorSnapshot(editor), [editor]);
  const timeline = useMemo(() => deriveTimeline(localSnapshot), [localSnapshot]);
  useEffect(() => {
    if (!snapshot || !HAS_QT) return;
    for (const asset of snapshot.project.media_assets) {
      if (asset.kind === "audio") continue;
      if (requestedThumbnails.current.has(asset.id)) continue;
      requestedThumbnails.current.add(asset.id);
      void getAssetThumbnail(asset.id).then((thumb) => {
        if (thumb.status === "failed" || thumb.status === "ready") setThumbnails((previous) => ({ ...previous, [asset.id]: thumb }));
      }).catch((error) => setThumbnails((previous) => ({ ...previous, [asset.id]: { asset_id: asset.id, status: "failed", error: String(error) } })));
    }
  }, [snapshot]);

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
  const previewTicket = preview?.ticket;
  const previewCatchingUp = Boolean(previewTicket && previewContext && (previewTicket.epoch !== previewContext.epoch || previewTicket.revision !== previewContext.revision || previewTicket.generation !== previewContext.generation));
  const previewStale = Boolean(editor.dirty || (preview && !previewTicket && preview.frame !== editor.playheadFrame) || (previewTicket && previewContext && (previewTicket.revision !== snapshot.revision || previewTicket.generation !== previewContext.generation || previewTicket.sequence_id !== snapshot.sequence_id)));
  const emptyPreview = timeline.totalFrames === 0 && !preview;
  const selectedClipEntries = editor.selectedClipIds.flatMap((clipId) => {
    const track = timeline.tracks.find((candidate) => candidate.clips.some((clip) => clip.id === clipId));
    const clip = track?.clips.find((candidate) => candidate.id === clipId);
    return track && clip ? [{ track, clip }] : [];
  });
  const selectedTrack = selectedClipEntries.length === 1 ? selectedClipEntries[0].track : undefined;
  const selectedClip = selectedClipEntries.length === 1 ? selectedClipEntries[0].clip : undefined;
  const multiSelected = editor.selectedClipIds.length > 1;
  const multiTrackCount = new Set(selectedClipEntries.map((entry) => entry.track.id)).size;
  const multiTotalFrames = selectedClipEntries.reduce((sum, entry) => sum + entry.clip.durationFrames, 0);
  const multiMinStart = selectedClipEntries.length ? Math.min(...selectedClipEntries.map((entry) => entry.clip.timeline_start)) : 0;
  const multiMaxEnd = selectedClipEntries.length ? Math.max(...selectedClipEntries.map((entry) => entry.clip.timelineEnd)) : 0;
  const assetPlacementId = "__asset_placement_preview__";
  const atPlayheadPlacement = selectedAssetId
    ? planAssetPlacement(editor.project, timeline.sequence.id, selectedAssetId, editor.playheadFrame, "playhead", assetPlacementId)
    : null;
  const appendPlacement = selectedAssetId
    ? planAssetPlacement(editor.project, timeline.sequence.id, selectedAssetId, editor.playheadFrame, "append", assetPlacementId)
    : null;
  const authoritative = HAS_QT && status === "connected" && Boolean(snapshot?.history);

  const executeAuthority = async (kind: "edit" | "undo" | "redo", promise: Promise<CommandResponse>) => {
    setPendingCommand(kind);
    setBridgeError("");
    try {
      const response = await promise;
      if (!response.ok) {
        dispatchEditor({ type: "cancelClipEdit" });
        if (snapshot) dispatchEditor({ type: "resetFromSnapshot", snapshot, preserveSelection: true });
        setBridgeError(`Python rejected command (${response.code ?? "error"}): ${response.message ?? "unknown error"}`);
        return;
      }
      if (response.snapshot) {
        const auth = parseTimelineSnapshot(response.snapshot);
        setSnapshot(auth);
        dispatchEditor({ type: "resetFromSnapshot", snapshot: auth, preserveSelection: true });
      }
    } catch (error) {
      dispatchEditor({ type: "cancelClipEdit" });
      setBridgeError(error instanceof Error ? error.message : String(error));
    } finally {
      setPendingCommand(null);
    }
  };
  const onCommitEdit = (edit: { type: string; [key: string]: unknown }) => {
    if (!authoritative || !snapshot) {
      dispatchEditor({ type: "commitClipEdit" });
      return;
    }
    void executeAuthority("edit", sendClipEdit(edit, snapshot.revision, editor.playheadFrame));
  };
  const onCommitInspectorEdit = (edit: ClipEdit) => {
    if (!authoritative || !snapshot) {
      dispatchEditor({ type: "applyClipEdit", edit });
      return;
    }
    void executeAuthority("edit", sendClipEdit(edit, snapshot.revision, editor.playheadFrame));
  };
  const nextClipId = () => `clip_${typeof crypto.randomUUID === "function" ? crypto.randomUUID() : `${Date.now()}-${Math.floor(Math.random() * 1e8)}`}`;
  const addSelectedAsset = (assetId: string, mode: AssetPlacementMode) => {
    if (!snapshot) return;
    const newClipId = nextClipId();
    const placement = planAssetPlacement(editor.project, timeline.sequence.id, assetId, editor.playheadFrame, mode, newClipId);
    if (!placement.ok) {
      setLibraryError(placement.message);
      return;
    }
    setLibraryError("");
    onCommitEdit({ type: "addClip", assetId, trackId: placement.trackId, timelineStart: placement.timelineStart, newClipId });
  };
  const onUndo = () => {
    if (!authoritative || !snapshot) { dispatchEditor({ type: "undo" }); return; }
    void executeAuthority("undo", sendUndo(snapshot.revision, editor.playheadFrame));
  };
  const onRedo = () => {
    if (!authoritative || !snapshot) { dispatchEditor({ type: "redo" }); return; }
    void executeAuthority("redo", sendRedo(snapshot.revision, editor.playheadFrame));
  };
  const onSave = async () => {
    if (!authoritative || pendingCommand) return;
    setPendingCommand("save"); setBridgeError("");
    try {
      const response = await sendSaveProject();
      if (!response.ok) { setBridgeError(`Save failed (${response.code ?? "error"}): ${response.message ?? "unknown error"}`); return; }
      if (response.snapshot) {
        const auth = parseTimelineSnapshot(response.snapshot);
        setSnapshot(auth); dispatchEditor({ type: "resetFromSnapshot", snapshot: auth, preserveSelection: true });
      }
    } catch (error) { setBridgeError(error instanceof Error ? error.message : String(error)); }
    finally { setPendingCommand(null); }
  };
  const onTogglePlayback = async () => {
    if (!authoritative) return;
    try {
      const response = await sendPlayback("toggle");
      if (response.ok && response.playback) {
        setPlayback(response.playback);
        dispatchEditor({ type: "setPlayhead", frame: response.playback.frame });
      } else if (!response.ok) setBridgeError(`Playback failed (${response.code}): ${response.message}`);
    } catch (error) { setBridgeError(error instanceof Error ? error.message : String(error)); }
  };
  const importing = importStatus?.state === "probing";
  const exporting = exportStatus?.state === "running" || exportStatus?.state === "cancelling";
  const onImportMedia = async () => {
    if (!authoritative || pendingCommand || importing) return;
    setPendingCommand("import"); setBridgeError("");
    try {
      const response = await chooseMediaFiles();
      const candidate = (response as { status?: MediaImportStatus } | null)?.status ?? (response as unknown as MediaImportStatus | null);
      if (candidate && Array.isArray(candidate.items)) setImportStatus(candidate);
    } catch (error) { setBridgeError(error instanceof Error ? error.message : String(error)); }
    finally { setPendingCommand(null); }
  };
  const onRevealAsset = async (assetId: string) => {
    setLibraryError("");
    try {
      const response = await revealMediaAsset(assetId);
      if (!response.ok) setLibraryError(`${response.code ?? "reveal_failed"}: ${response.message ?? "could not reveal file"}`);
    } catch (error) { setLibraryError(error instanceof Error ? error.message : String(error)); }
  };
  const onRelinkAsset = async (assetId: string) => {
    if (!authoritative || !snapshot || libraryBusy) return;
    setLibraryBusy(true); setLibraryError("");
    try {
      const response = await relinkMediaAssetDialog(assetId, snapshot.revision);
      if (!response.ok) {
        if (response.code !== "cancelled") setLibraryError(`${response.code ?? "relink_failed"}: ${response.message ?? "could not relink media"}`);
        return;
      }
      if (response.snapshot) {
        const auth = parseTimelineSnapshot(response.snapshot);
        setSnapshot(auth); dispatchEditor({ type: "resetFromSnapshot", snapshot: auth, preserveSelection: true });
        setSelectedAssetId(assetId); setLibraryOpen(true);
      }
    } catch (error) { setLibraryError(error instanceof Error ? error.message : String(error)); }
    finally { setLibraryBusy(false); }
  };
  const onExportMp4 = async () => {
    if (!authoritative || pendingCommand || importing || exporting) return;
    setBridgeError("");
    try {
      const response = await exportMp4Dialog();
      if (response.status) setExportStatus(response.status);
      else if (!response.ok && response.code !== "cancelled") setBridgeError(`${response.code ?? "export_failed"}: ${response.message ?? "export could not start"}`);
    } catch (error) { setBridgeError(error instanceof Error ? error.message : String(error)); }
  };
  const onCancelExport = async () => {
    try { await cancelExport(); } catch (error) { setBridgeError(error instanceof Error ? error.message : String(error)); }
  };
  const onRemoveAsset = async (assetId: string) => {
    if (!authoritative || !snapshot || libraryBusy) return;
    setLibraryBusy(true); setLibraryError("");
    try {
      const response = await removeMediaAsset(assetId, snapshot.revision);
      if (!response.ok) {
        setLibraryError(`${response.code ?? "remove_failed"}: ${response.message ?? "could not remove asset"}`);
        return;
      }
      if (response.snapshot) {
        const auth = parseTimelineSnapshot(response.snapshot);
        setSnapshot(auth); dispatchEditor({ type: "resetFromSnapshot", snapshot: auth, preserveSelection: true });
        setSelectedAssetId(null);
      }
    } catch (error) { setLibraryError(error instanceof Error ? error.message : String(error)); }
    finally { setLibraryBusy(false); }
  };
  const assetUsage: Record<string, number> = {};
  for (const sequence of snapshot.project.sequences) for (const track of sequence.tracks) for (const clip of track.clips) assetUsage[clip.asset_id] = (assetUsage[clip.asset_id] ?? 0) + 1;
  const currentSequence = snapshot.project.sequences.find((candidate) => candidate.id === snapshot.sequence_id)!;
  const missingAssets = snapshot.media_health?.missing_assets ?? [];
  const missingIds = new Set(missingAssets.map((asset) => asset.asset_id));
  const managedTrack = currentSequence.tracks.find((track) => track.id === managedTrackId) ?? null;
  const runProjectCommand = async (action: () => Promise<CommandResponse & { code?: string; message?: string }>) => {
    if (!authoritative || pendingCommand || importing) return;
    setPendingCommand("project"); setBridgeError("");
    try {
      const response = await action();
      if (response.ok && response.snapshot) {
        const auth = parseTimelineSnapshot(response.snapshot);
        setSnapshot(auth); dispatchEditor({ type: "resetFromSnapshot", snapshot: auth, preserveSelection: true });
        setProjectMenuOpen(false); setLibraryOpen(false); setSelectedAssetId(null); setImportStatus(null); setThumbnails({}); requestedThumbnails.current.clear();
      } else if (!response.ok && response.code !== "cancelled") {
        setBridgeError(`${response.code ?? "project_failed"}: ${response.message ?? "project command failed"}`);
      }
    } catch (error) { setBridgeError(error instanceof Error ? error.message : String(error)); }
    finally { setPendingCommand(null); }
  };
  const onSeekPlayback = (frame: number) => {
    dispatchEditor({ type: "setPlayhead", frame });
    if (!authoritative) return;
    void sendPlayback("seek", frame).then((response) => {
      if (response.ok && response.playback) setPlayback(response.playback);
    }).catch(() => undefined);
  };
  const onRecover = async () => {
    if (!authoritative || !snapshot || pendingCommand) return;
    setPendingCommand("recovery");
    try {
      const response = await sendRecoverAutosave(snapshot.revision);
      if (!response.ok || !response.snapshot) { setBridgeError(`Recovery failed (${response.code}): ${response.message}`); return; }
      const auth = parseTimelineSnapshot(response.snapshot);
      setSnapshot(auth); dispatchEditor({ type: "resetFromSnapshot", snapshot: auth, preserveSelection: true });
    } finally { setPendingCommand(null); }
  };
  const onDiscardRecovery = async () => {
    if (!authoritative || pendingCommand) return;
    setPendingCommand("recovery");
    try {
      const response = await sendDiscardRecovery();
      if (!response.ok || !response.snapshot) { setBridgeError(response.message ?? "Could not discard autosave"); return; }
      const auth = parseTimelineSnapshot(response.snapshot);
      setSnapshot(auth); dispatchEditor({ type: "resetFromSnapshot", snapshot: auth, preserveSelection: true });
    } finally { setPendingCommand(null); }
  };
  const persistence = snapshot.persistence;
  const unsaved = Boolean(persistence?.dirty);

  return (
    <div
      className="app-shell"
      data-ui-ready="true"
      data-connection={status}
      data-revision={snapshot.revision}
      data-playhead-frame={editor.playheadFrame}
      data-total-frames={timeline.totalFrames}
      data-track-count={timeline.tracks.length}
      data-video-tracks={timeline.videoTracks.length}
      data-audio-tracks={timeline.audioTracks.length}
      data-clip-count={clipCount}
      data-project-id={project.id}
      data-sequence-id={sequence.id}
      data-dirty={editor.dirty ? "true" : "false"}
      data-history-past={editor.past.length}
      data-history-future={editor.future.length}
      data-selected-clip={editor.selectedClipIds.join(" ")}
      data-dragged-asset={draggedAssetId ?? ""}
      data-interaction={editor.interaction ? "true" : "false"}
      data-preview-generation={previewTicket?.generation ?? ""}
      data-preview-epoch={previewTicket?.epoch ?? ""}
      data-preview-frame={previewTicket?.frame ?? preview?.frame ?? ""}
      data-preview-accepted={previewAcceptedCount}
      data-preview-rejected={previewRejectedCount}
      data-preview-catching-up={previewCatchingUp ? "true" : "false"}
      data-playback-state={playback.state}
      data-playback-frame={playback.frame}
      data-audio-monitor={audioMonitor.state}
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
            <span>PHASE 1.7.9 · LIVE AUDIO MONITOR</span>
            <b>{editor.dirty ? "LOCAL DRAG" : unsaved ? "UNSAVED CHANGES" : "SAVED TO DISK"}</b>
          </div>
          {authoritative && (
            <div className="project-menu-wrap">
              <button type="button" className="project-menu-button" disabled={pendingCommand !== null || importing || editor.dirty} onClick={() => setProjectMenuOpen((open) => !open)} aria-label="Project menu">PROJECT ▾</button>
              {projectMenuOpen && (
                <div className="project-menu" role="menu">
                  <button type="button" role="menuitem" disabled={unsaved || editor.dirty} title={unsaved ? "Save the current project before starting another" : undefined} onClick={() => void runProjectCommand(newProjectDialog)}>New project…</button>
                  <button type="button" role="menuitem" disabled={unsaved || editor.dirty} title={unsaved ? "Save the current project before opening another" : undefined} onClick={() => void runProjectCommand(openProjectDialog)}>Open project…</button>
                  <button type="button" role="menuitem" onClick={() => void runProjectCommand(saveProjectAsDialog)}>Save project as…</button>
                </div>
              )}
            </div>
          )}
          {authoritative && (
            <button type="button" className={`library-button ${libraryOpen ? "is-open" : ""}`} onClick={() => setLibraryOpen((open) => !open)} aria-label="Toggle media library" title="Show/hide media library">
              MEDIA <span>{snapshot.project.media_assets.length}</span>
            </button>
          )}
          {authoritative && (
            <button type="button" className="import-button" disabled={pendingCommand !== null || importing} onClick={() => void onImportMedia()} aria-label="Import media files" title="Choose one or more video files to probe and import">
              {importing ? "IMPORTING…" : "＋ Import media"}
            </button>
          )}
          {authoritative && (
            <button type="button" className={`play-button ${playback.state === "playing" ? "is-playing" : ""}`} disabled={importing} onClick={() => void onTogglePlayback()} aria-label={playback.state === "playing" ? "Pause playback" : "Play timeline"} title={playback.state === "playing" ? "Pause (Space on timeline)" : "Play from current playhead"}>
              {playback.state === "playing" ? "⏸ Pause" : "▶ Play"}
            </button>
          )}
          {authoritative && (
            <button type="button" className="export-button" disabled={pendingCommand !== null || importing || exporting} onClick={() => void onExportMp4()} aria-label="Export MP4" title="Export the current canonical timeline as H.264/AAC MP4">⇩ Export MP4</button>
          )}
          {authoritative && persistence?.save_available && (
            <button type="button" className={`save-button ${unsaved ? "is-dirty" : ""} ${persistence.error ? "is-error" : ""}`} disabled={pendingCommand !== null || editor.dirty || importing} onClick={() => void onSave()} aria-label="Save project" title={persistence.error ?? `Atomic save to ${persistence.file_name} (Ctrl+S)`}>
              {persistence.error ? "SAVE !" : unsaved ? "SAVE ●" : "SAVED ✓"}
            </button>
          )}
        </div>
      </header>

      <main className="workspace">
      <section className="upper-deck">
        {authoritative && persistence?.recovery_available && (
          <div className="recovery-banner">
            <span><b>Autosave backup found</b> for {persistence.file_name}. Recover it into the authoritative in-memory project?</span>
            <button type="button" onClick={() => void onRecover()} disabled={pendingCommand !== null}>Recover autosave</button>
            <button type="button" onClick={() => void onDiscardRecovery()} disabled={pendingCommand !== null}>Discard backup</button>
          </div>
        )}
          <div className="preview-card">
            <div className="preview-viewport">
              {preview ? (
                <img src={preview.data_url} alt={`Canonical MLT preview at sequence frame ${preview.frame}`} draggable={false} />
              ) : (
                <div className="preview-placeholder">
                  <div className="preview-placeholder-mark">MS</div>
                  <div>{emptyPreview ? "Timeline is empty · undo or add clips to render a frame" : status === "connected" ? "Waiting for canonical MLT preview…" : "MLT preview is supplied by the Python host."}</div>
                </div>
              )}
              <div className="preview-topline"><span>PROGRAM</span><span className="monitor-badge">{emptyPreview ? "EMPTY TIMELINE" : previewStale ? "SAVED SNAPSHOT" : "CANONICAL"}</span></div>
              {authoritative && audioMonitor.state !== "idle" && (
                <span className={`audio-monitor-badge is-${audioMonitor.state}`} data-testid="audio-monitor-badge" data-state={audioMonitor.state} title={audioMonitor.message ?? (audioMonitor.state === "playing" ? `Real mixed audio monitor · offset ${audioMonitor.audio_offset_seconds ?? 0}s` : audioMonitor.state === "ready" ? `Mixed audio ready · ${audioMonitor.duration_seconds?.toFixed(2) ?? ""}s` : "")} aria-label="Audio monitor status">
                  {audioMonitor.state === "preparing" ? "AUDIO BUFFER…" : audioMonitor.state === "playing" ? "AUDIO ON" : audioMonitor.state === "ready" ? "AUDIO READY" : audioMonitor.state === "silent" ? "NO AUDIO" : "AUDIO OFF"}
                </span>
              )}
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
              <div className="preview-badge-small">{emptyPreview ? "no frame to render" : previewStale ? "preview not refreshed" : "MLT 7.42.0"}</div>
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
                {unsaved ? "UNSAVED · IN MEMORY" : editor.dirty ? "LOCAL DRAG" : "SAVED ON DISK"}
              </div>
            </div>
            <div className="spec-grid">
              <div className="spec-card"><span className="spec-label">PLAYHEAD</span><strong className="spec-time">{formatFrameTimecode(editor.playheadFrame, timeline.fpsNum, timeline.fpsDen)}</strong><small>frame {editor.playheadFrame} of {timeline.totalFrames}</small></div>
              <div className="spec-card"><span className="spec-label">DURATION</span><strong>{timeline.totalFrames}<em>f</em></strong><small>{formatSeconds(timeline.totalFrames, timeline.fpsNum, timeline.fpsDen)} seconds</small></div>
              <div className="spec-card"><span className="spec-label">TRACKS</span><strong>{timeline.videoTracks.length}<em>V</em> · {timeline.audioTracks.length}<em>A</em></strong><small>{clipCount} clips · {timeline.sequence.transitions.length} reserved transition</small></div>
              <div className="spec-card"><span className="spec-label">FRAME GRID</span><strong>{timeline.fpsNum}<em>/</em>{timeline.fpsDen}</strong><small>{fpsApprox.toFixed(fpsApprox % 1 === 0 ? 0 : 3)} fps · integer frames</small></div>
            </div>
            {multiSelected ? (
              <section className="clip-inspector clip-inspector-multi" data-testid="clip-inspector-multi" aria-label="Multiple clip selection summary">
                <div className="clip-inspector-head">
                  <span className="eyebrow">CLIP INSPECTOR</span>
                  <span className="clip-inspector-name">{selectedClipEntries.length} CLIPS SELECTED</span>
                </div>
                <div className="clip-inspector-multi-stats">
                  <div><span>TRACKS</span><strong>{multiTrackCount}</strong></div>
                  <div><span>TOTAL DURATION</span><strong>{multiTotalFrames}f</strong></div>
                  <div><span>TIME RANGE</span><strong>f{multiMinStart}-{multiMaxEnd}</strong></div>
                </div>
                <div className="clip-inspector-foot"><span>Multi-selection summary. Ctrl/Cmd-click toggles selection.</span></div>
              </section>
            ) : (
              <ClipInspector
                clip={selectedClip ?? null}
                assetDurationFrames={selectedClip ? timeline.assets.get(selectedClip.asset_id)?.duration_frames ?? selectedClip.source_out : 0}
                fpsNum={timeline.fpsNum}
                fpsDen={timeline.fpsDen}
                disabled={pendingCommand !== null || importing}
                locked={Boolean(selectedTrack?.locked)}
                onCommit={onCommitInspectorEdit}
              />
            )}
            <div className="contract-note">
              <span className="contract-note-mark">i</span>
              <span><b>{unsaved ? `Unsaved in memory · ${snapshot.history?.undo_depth ?? 0} undo / ${snapshot.history?.redo_depth ?? 0} redo` : `Saved to disk · snapshot rev ${snapshot.revision}`}</b> {persistence?.autosave_status === "written" ? "Autosave backup ready. " : persistence?.error ? persistence.error : ""}{selectedClip ? `Selected ${selectedClip.name || selectedClip.assetName}: f${selectedClip.timeline_start}–${selectedClip.timelineEnd}, src ${selectedClip.source_in}–${selectedClip.source_out}. ` : ""}Ctrl+S saves the authoritative Project atomically.</span>
            </div>
          </aside>
        </section>

        {authoritative && missingAssets.length > 0 && (
          <div className="missing-banner" role="alert" data-testid="missing-banner">
            <span><b>⚠ {missingAssets.length} missing media {missingAssets.length === 1 ? "file" : "files"}</b> · project timeline and clip references are still loaded; preview/export wait for relink.</span>
            <button type="button" onClick={() => { setLibraryOpen(true); setSelectedAssetId(missingAssets[0].asset_id); setLibraryError(""); }} aria-label="Open missing media in library">Relink media…</button>
          </div>
        )}

        {authoritative && (
          <section className="project-skeleton-bar" data-testid="project-skeleton" aria-label="Project structure">
            <div className="skeleton-group">
              <label htmlFor="sequence-select">SEQUENCE</label>
              <select id="sequence-select" value={currentSequence.id} disabled={pendingCommand !== null} onChange={(event) => void runProjectCommand(() => selectSequence(event.target.value, snapshot.revision))}>
                {snapshot.project.sequences.map((sequence) => <option key={sequence.id} value={sequence.id}>{sequence.name}</option>)}
              </select>
              <button type="button" onClick={() => void runProjectCommand(() => createSequence(snapshot.revision))} aria-label="Create blank sequence">＋ Sequence</button>
            </div>
            <div className="skeleton-divider" />
            <div className="skeleton-group">
              <label htmlFor="track-select">TRACK</label>
              <select id="track-select" value={managedTrack?.id ?? ""} disabled={!managedTrack || pendingCommand !== null} onChange={(event) => setManagedTrackId(event.target.value || null)}>
                {currentSequence.tracks.length === 0 && <option value="">No tracks yet</option>}
                {currentSequence.tracks.map((track) => <option key={track.id} value={track.id}>{track.name} · {track.kind} · {track.clips.length} clip(s){track.enabled ? "" : " · OFF"}{track.locked ? " · LOCKED" : ""}</option>)}
              </select>
              <button type="button" onClick={() => void runProjectCommand(() => addTrackCommand("video", snapshot.revision))} aria-label="Add video track">＋ Video track</button>
              <button type="button" onClick={() => void runProjectCommand(() => addTrackCommand("audio", snapshot.revision))} aria-label="Add audio track">＋ Audio track</button>
              <button type="button" className="danger" disabled={!managedTrack || managedTrack.clips.length > 0 || pendingCommand !== null} onClick={() => managedTrack && void runProjectCommand(() => removeTrackCommand(managedTrack.id, snapshot.revision))} aria-label="Remove selected track" title={managedTrack?.clips.length ? "Only empty tracks can be removed; delete its clips first" : "Remove selected empty track"}>Remove track</button>
              <button type="button" className={`lock-track-button ${managedTrack?.locked ? "is-locked" : ""}`} disabled={!managedTrack || pendingCommand !== null} onClick={() => managedTrack && void runProjectCommand(() => setTrackLockedCommand(managedTrack.id, !managedTrack.locked, snapshot.revision))} aria-label={managedTrack?.locked ? "Unlock selected track" : "Lock selected track"} aria-pressed={Boolean(managedTrack?.locked)} title={managedTrack?.locked ? "Unlock the selected track to allow clip edits" : "Lock the selected track against clip edits"}>{managedTrack?.locked ? "Unlock track" : "Lock track"}</button>
              <button type="button" className={`enable-track-button ${managedTrack?.enabled === false ? "is-off" : ""}`} disabled={!managedTrack || pendingCommand !== null} onClick={() => managedTrack && void runProjectCommand(() => setTrackEnabledCommand(managedTrack.id, !managedTrack.enabled, snapshot.revision))} aria-label={managedTrack?.enabled === false ? "Enable selected track" : "Disable selected track"} aria-pressed={managedTrack?.enabled === false} title={managedTrack?.enabled === false ? "Enable this track in preview, monitoring and export" : "Disable this track in preview, monitoring and export; clips remain editable"}>{managedTrack?.enabled === false ? "Enable track" : "Disable track"}</button>
            </div>
            <div className="skeleton-meta">{snapshot.project.sequences.length} sequence(s) · {currentSequence.width}×{currentSequence.height} · {currentSequence.frame_rate.num}/{currentSequence.frame_rate.den} fps</div>
          </section>
        )}

        <TimelinePanel
          key={`${project.id}:${snapshot.sequence_id}`}
          timeline={timeline}
          editor={editor}
          dispatchEditor={dispatchEditor}
          serverHistory={authoritative ? snapshot.history : undefined}
          pendingCommand={pendingCommand !== null || importing}
          onCommitEdit={onCommitEdit}
          onUndo={onUndo}
          onRedo={onRedo}
          onSave={() => void onSave()}
          onSeek={onSeekPlayback}
          isPlaying={playback.state === "playing"}
          onTogglePlayback={() => void onTogglePlayback()}
          draggedAssetId={draggedAssetId}
          onAssetDragEnd={() => setDraggedAssetId(null)}
        />
      </main>

      {authoritative && libraryOpen && (
        <AssetLibrary
          assets={snapshot.project.media_assets}
          thumbnails={thumbnails}
          usage={assetUsage}
          selectedId={selectedAssetId}
          view={libraryView}
          busy={libraryBusy}
          error={libraryError}
          onSelect={(id) => { setSelectedAssetId(id); setLibraryError(""); }}
          onView={setLibraryView}
          onClose={() => setLibraryOpen(false)}
          onReveal={(id) => void onRevealAsset(id)}
          onRemove={(id) => void onRemoveAsset(id)}
          onDragStart={setDraggedAssetId}
          onDragEnd={() => setDraggedAssetId(null)}
          missingIds={missingIds}
          onRelink={(id) => void onRelinkAsset(id)}
          atPlayheadPlacement={atPlayheadPlacement}
          appendPlacement={appendPlacement}
          onAddAtPlayhead={(id) => addSelectedAsset(id, "playhead")}
          onAppend={(id) => addSelectedAsset(id, "append")}
        />
      )}

      {exportStatus && exportStatus.state !== "idle" && (
        <aside className={`export-panel export-${exportStatus.state}`} data-testid="export-panel" aria-live="polite">
          <div className="export-panel-head">
            <div>
              <div className="eyebrow">EXPORT MP4</div>
              <strong>{exportStatus.state === "done" ? "Export complete" : exportStatus.state === "failed" ? "Export failed" : exportStatus.state === "cancelled" ? "Export cancelled" : exportStatus.state === "cancelling" ? "Cancelling…" : exportStatus.stage === "rendering" ? "Rendering H.264 / AAC…" : "Preparing export…"}</strong>
            </div>
            {!exporting && <button type="button" onClick={() => setExportStatus(null)} aria-label="Dismiss export report">×</button>}
          </div>
          {exportStatus.output_name && <div className="export-file">{exportStatus.output_name}</div>}
          {(exporting || exportStatus.state === "done") && <div className={`export-progress ${exporting ? "is-indeterminate" : ""}`}><i style={exportStatus.state === "done" ? { width: "100%" } : undefined} /></div>}
          {exporting && <div className="export-meta">frame {exportStatus.total_frames ?? "…"} · {exportStatus.has_audio ? "video + audio" : "video"} · elapsed {Number(exportStatus.elapsed_seconds ?? 0).toFixed(1)}s</div>}
          {exportStatus.state === "done" && <div className="export-done-meta">✓ MP4 saved · {((exportStatus.size_bytes ?? 0) / 1048576).toFixed(2)} MB · {exportStatus.total_frames} frames · {Number(exportStatus.elapsed_seconds).toFixed(1)}s</div>}
          {exportStatus.message && <div className="export-message" role="alert">{exportStatus.message}</div>}
          {exporting && <div className="export-actions"><span>Separate MLT process · editing stays available</span><button type="button" onClick={() => void onCancelExport()} disabled={exportStatus.state === "cancelling"} aria-label="Cancel export">{exportStatus.state === "cancelling" ? "Cancelling…" : "Cancel export"}</button></div>}
        </aside>
      )}
      {importStatus && importStatus.state !== "idle" && (
        <aside className={`import-panel import-${importStatus.state}`} data-testid="import-panel" aria-live="polite">
          <div className="import-panel-head">
            <div>
              <div className="eyebrow">MEDIA IMPORT</div>
              <strong>{importStatus.state === "probing" ? `Probing ${importStatus.completed}/${importStatus.total}…` : importStatus.state === "done" ? "Import complete" : "Import failed"}</strong>
            </div>
            {importStatus.state !== "probing" && <button type="button" onClick={() => setImportStatus(null)} aria-label="Dismiss import report">×</button>}
          </div>
          {importStatus.state === "probing" && <div className="import-progress"><i style={{ width: `${importStatus.total ? Math.max(4, importStatus.completed / importStatus.total * 100) : 4}%` }} /></div>}
          {importStatus.counts && <div className="import-counts"><span className="ok">{importStatus.counts.imported ?? 0} imported</span><span>{importStatus.counts.duplicate ?? 0} duplicate</span><span className="bad">{importStatus.counts.rejected ?? 0} rejected</span></div>}
          {importStatus.message && <div className="import-error">{importStatus.message}</div>}
          <div className="import-items">
            {importStatus.items.map((item, index) => (
              <div key={`${item.source_path}-${index}`} className={`import-item is-${item.status}`}>
                <span className="import-item-status">{item.status === "imported" ? "✓" : item.status === "duplicate" ? "=" : "!"}</span>
                <span className="import-item-name" title={item.source_path}>{item.source_path.split(/[\\/]/).pop()}</span>
                <span className="import-item-code">{item.status === "imported" ? item.asset_id : item.status === "duplicate" ? "already imported" : item.code}</span>
              </div>
            ))}
            {importStatus.state === "probing" && importStatus.items.length < importStatus.total && <div className="import-item pending"><span className="import-item-status">…</span><span className="import-item-name">Waiting for probe worker…</span></div>}
          </div>
        </aside>
      )}
      {bridgeError && <div className="error-toast">{bridgeError}</div>}
    </div>
  );
}
