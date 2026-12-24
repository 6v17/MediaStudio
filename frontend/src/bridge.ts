/** Qt WebChannel transport. The official qwebchannel.js is loaded by index.html
 * (vendored from Qt 6.8/qwebchannel with its original license header). */

export type BridgeStatus = "connecting" | "connected" | "fixture" | "error";

interface SignalLike {
  connect(callback: (payload: string) => void): void;
}

interface TimelineHostProxy {
  snapshotChanged: SignalLike;
  previewChanged: SignalLike;
  previewContextChanged?: SignalLike;
  projectCommandCompleted?: SignalLike;
  getSnapshot(callback: (json: string) => void): void;
  getPreview(callback: (json: string) => void): void;
  getPreviewContext?(callback: (json: string) => void): void;
  getPreviewPipelineState?(callback: (json: string) => void): void;
  reportPreviewDisplayed?(raw: string): void;
  applyClipEdit(raw: string, callback: (json: string) => void): void;
  undo(raw: string, callback: (json: string) => void): void;
  redo(raw: string, callback: (json: string) => void): void;
  saveProject(raw: string, callback: (json: string) => void): void;
  recoverAutosave(raw: string, callback: (json: string) => void): void;
  discardRecovery(raw: string, callback: (json: string) => void): void;
  playbackChanged: SignalLike;
  getPlayback(callback: (json: string) => void): void;
  playbackCommand(raw: string, callback: (json: string) => void): void;
  mediaImportChanged: SignalLike;
  chooseMediaFiles(callback: (json: string) => void): void;
  importFiles(raw: string, callback: (json: string) => void): void;
  getMediaImportStatus(callback: (json: string) => void): void;
  thumbnailChanged: SignalLike;
  getAssetThumbnail(raw: string, callback: (json: string) => void): void;
  removeMediaAsset(raw: string, callback: (json: string) => void): void;
  revealMediaAsset(raw: string, callback: (json: string) => void): void;
  newProjectDialog(callback: (json: string) => void): void;
  openProjectDialog(callback: (json: string) => void): void;
  saveProjectAsDialog(callback: (json: string) => void): void;
  createSequence(raw: string, callback: (json: string) => void): void;
  selectSequence(raw: string, callback: (json: string) => void): void;
  addTrack(raw: string, callback: (json: string) => void): void;
  removeTrack(raw: string, callback: (json: string) => void): void;
  setTrackLocked(raw: string, callback: (json: string) => void): void;
  setTrackEnabled(raw: string, callback: (json: string) => void): void;
  exportChanged: SignalLike;
  getExportStatus(callback: (json: string) => void): void;
  exportMp4Dialog(callback: (json: string) => void): void;
  cancelExport(callback: (json: string) => void): void;
  relinkMediaAssetDialog(raw: string, callback: (json: string) => void): void;
  audioMonitorChanged: SignalLike;
  getAudioMonitorStatus(callback: (json: string) => void): void;
}

let activeHost: TimelineHostProxy | null = null;
const earlyOperations = new Map<number, CommandResponse>();
const pendingOperations = new Map<number, { resolve: (value: CommandResponse) => void; reject: (error: unknown) => void }>();
const earlyDeferred: CommandResponse[] = [];
const pendingDeferred: { kind: string; resolve: (value: CommandResponse) => void }[] = [];

export interface CommandResponse {
  ok: boolean;
  changed?: boolean;
  revision?: number;
  code?: string;
  message?: string;
  snapshot?: unknown;
  accepted?: boolean;
  pending?: boolean;
  deferred?: boolean;
  operation_id?: number | null;
  kind?: string;
}

function deferredKind(method: string): string {
  if (method === "saveProject") return "save";
  if (method === "saveProjectAsAt") return "save_as";
  return method;
}

/** Legacy replies resolve immediately. Formal replies are accepted/pending and
 * resolve only from projectCommandCompleted(operation_id); deferred saves resolve
 * from the final deferred completion of the matching committed state. */
function settleCommandResponse(method: string, raw: string, resolve: (value: CommandResponse) => void, reject: (error: unknown) => void): void {
  let immediate: CommandResponse;
  try { immediate = JSON.parse(raw) as CommandResponse; } catch (error) { reject(error); return; }
  if (immediate.accepted === true && immediate.operation_id !== undefined && immediate.operation_id !== null) {
    const op = immediate.operation_id;
    const early = earlyOperations.get(op);
    if (early) { earlyOperations.delete(op); resolve(early); }
    else pendingOperations.set(op, { resolve, reject });
    return;
  }
  if (immediate.deferred === true) {
    const kind = deferredKind(method);
    const index = earlyDeferred.findIndex((item) => item.kind === kind);
    if (index >= 0) { const [early] = earlyDeferred.splice(index, 1); resolve(early); }
    else pendingDeferred.push({ kind, resolve });
    return;
  }
  resolve(immediate);
}

function onProjectCommandCompleted(raw: string): void {
  let result: CommandResponse;
  try { result = JSON.parse(raw) as CommandResponse; } catch { return; }
  if (result.operation_id !== undefined && result.operation_id !== null) {
    const waiter = pendingOperations.get(result.operation_id);
    if (waiter) { pendingOperations.delete(result.operation_id); waiter.resolve(result); }
    else earlyOperations.set(result.operation_id, result);
  } else if (result.deferred === true) {
    const kind = deferredKind(result.kind ?? "");
    const waiterIndex = pendingDeferred.findIndex((item) => item.kind === kind);
    if (waiterIndex >= 0) { const [waiter] = pendingDeferred.splice(waiterIndex, 1); waiter.resolve(result); }
    else earlyDeferred.push(result);
  }
  onCommandCompletedHandler?.(result);
}
let onCommandCompletedHandler: ((result: CommandResponse) => void) | null = null;

function callHost(method: "applyClipEdit" | "undo" | "redo" | "saveProject" | "recoverAutosave" | "discardRecovery", payload: unknown): Promise<CommandResponse> {
  return new Promise((resolve, reject) => {
    const host = activeHost;
    if (!host) { reject(new Error("Qt WebChannel host is not connected")); return; }
    host[method](JSON.stringify(payload), (raw) => settleCommandResponse(method, raw, resolve, reject));
  });
}

export function sendClipEdit(edit: unknown, baseRevision: number, playheadFrame: number): Promise<CommandResponse> {
  return callHost("applyClipEdit", { ...(edit as object), base_revision: baseRevision, playhead_frame: playheadFrame });
}
export function sendUndo(baseRevision: number, playheadFrame: number): Promise<CommandResponse> {
  return callHost("undo", { base_revision: baseRevision, playhead_frame: playheadFrame });
}
export function sendRedo(baseRevision: number, playheadFrame: number): Promise<CommandResponse> {
  return callHost("redo", { base_revision: baseRevision, playhead_frame: playheadFrame });
}
export function sendSaveProject(): Promise<CommandResponse> { return callHost("saveProject", {}); }
export function sendRecoverAutosave(baseRevision: number): Promise<CommandResponse> {
  return callHost("recoverAutosave", { base_revision: baseRevision });
}
export function sendDiscardRecovery(): Promise<CommandResponse> { return callHost("discardRecovery", {}); }
export interface PlaybackStateInfo { state: "playing" | "paused"; frame: number; total_frames: number; fps_num: number; fps_den: number; revision: number }
export function sendPlayback(action: "toggle" | "pause" | "play" | "seek", frame?: number): Promise<{ ok: boolean; playback?: PlaybackStateInfo; code?: string; message?: string }> {
  return new Promise((resolve, reject) => {
    const host = activeHost;
    if (!host) { reject(new Error("Qt WebChannel host is not connected")); return; }
    host.playbackCommand(JSON.stringify({ action, ...(frame === undefined ? {} : { frame }) }), (raw) => {
      try { resolve(JSON.parse(raw)); } catch (error) { reject(error); }
    });
  });
}
export interface MediaImportItem { source_path: string; status: "imported" | "duplicate" | "rejected"; ok: boolean; code?: string | null; message?: string | null; asset_id?: string | null }
export interface MediaImportStatus { state: "idle" | "probing" | "done" | "failed"; completed: number; total: number; items: MediaImportItem[]; counts?: Record<string, number>; adopted?: boolean; revision?: number; code?: string; message?: string }
export function chooseMediaFiles(): Promise<MediaImportStatus & { ok?: boolean; code?: string }> {
  return new Promise((resolve, reject) => {
    const host = activeHost; if (!host) { reject(new Error("Qt WebChannel host is not connected")); return; }
    host.chooseMediaFiles((raw) => { try { resolve(JSON.parse(raw)); } catch (error) { reject(error); } });
  });
}
export interface ThumbnailResponse { asset_id: string | null; status: "ready" | "pending" | "failed" | "missing_asset"; data_url?: string; cached?: boolean; error?: string }
export function getAssetThumbnail(assetId: string): Promise<ThumbnailResponse> {
  return new Promise((resolve, reject) => {
    const host = activeHost; if (!host) { reject(new Error("Qt WebChannel host is not connected")); return; }
    host.getAssetThumbnail(JSON.stringify({ asset_id: assetId }), (raw) => { try { resolve(JSON.parse(raw)); } catch (error) { reject(error); } });
  });
}
export function removeMediaAsset(assetId: string, baseRevision: number): Promise<CommandResponse> {
  return new Promise((resolve, reject) => {
    const host = activeHost; if (!host) { reject(new Error("Qt WebChannel host is not connected")); return; }
    host.removeMediaAsset(JSON.stringify({ asset_id: assetId, base_revision: baseRevision }), (raw) => settleCommandResponse("removeMediaAsset", raw, resolve, reject));
  });
}
export function revealMediaAsset(assetId: string): Promise<{ ok: boolean; code?: string; message?: string; path?: string }> {
  return new Promise((resolve, reject) => {
    const host = activeHost; if (!host) { reject(new Error("Qt WebChannel host is not connected")); return; }
    host.revealMediaAsset(JSON.stringify({ asset_id: assetId }), (raw) => { try { resolve(JSON.parse(raw)); } catch (error) { reject(error); } });
  });
}
function lifecycleCall(method: "newProjectDialog" | "openProjectDialog" | "saveProjectAsDialog"): Promise<CommandResponse> {
  return new Promise((resolve, reject) => {
    const host = activeHost; if (!host) { reject(new Error("Qt WebChannel host is not connected")); return; }
    host[method]((raw) => { try { resolve(JSON.parse(raw)); } catch (error) { reject(error); } });
  });
}
export const newProjectDialog = () => lifecycleCall("newProjectDialog");
export const openProjectDialog = () => lifecycleCall("openProjectDialog");
export const saveProjectAsDialog = () => lifecycleCall("saveProjectAsDialog");
function structureCall(method: "createSequence" | "selectSequence" | "addTrack" | "removeTrack" | "setTrackLocked" | "setTrackEnabled", payload: object): Promise<CommandResponse> {
  return new Promise((resolve, reject) => {
    const host = activeHost; if (!host) { reject(new Error("Qt WebChannel host is not connected")); return; }
    host[method](JSON.stringify(payload), (raw) => settleCommandResponse(method, raw, resolve, reject));
  });
}
export const createSequence = (baseRevision: number) => structureCall("createSequence", { base_revision: baseRevision });
export const selectSequence = (sequenceId: string, baseRevision: number) => structureCall("selectSequence", { sequence_id: sequenceId, base_revision: baseRevision });
export const addTrackCommand = (kind: "video" | "audio", baseRevision: number) => structureCall("addTrack", { kind, base_revision: baseRevision });
export const removeTrackCommand = (trackId: string, baseRevision: number) => structureCall("removeTrack", { track_id: trackId, base_revision: baseRevision });
export const setTrackLockedCommand = (trackId: string, locked: boolean, baseRevision: number) => structureCall("setTrackLocked", { track_id: trackId, locked, base_revision: baseRevision });
export const setTrackEnabledCommand = (trackId: string, enabled: boolean, baseRevision: number) => structureCall("setTrackEnabled", { track_id: trackId, enabled, base_revision: baseRevision });
export interface ExportStatus { state: "idle" | "running" | "cancelling" | "done" | "failed" | "cancelled"; stage?: string; output_path?: string; output_name?: string; total_frames?: number; has_audio?: boolean; size_bytes?: number; elapsed_seconds: number; progress?: number | null; code?: string; message?: string }
export function exportMp4Dialog(): Promise<{ ok: boolean; code?: string; status?: ExportStatus; message?: string }> {
  return new Promise((resolve, reject) => {
    const host = activeHost; if (!host) { reject(new Error("Qt WebChannel host is not connected")); return; }
    host.exportMp4Dialog((raw) => { try { resolve(JSON.parse(raw)); } catch (error) { reject(error); } });
  });
}
export function cancelExport(): Promise<{ ok: boolean; code?: string }> {
  return new Promise((resolve, reject) => {
    const host = activeHost; if (!host) { reject(new Error("Qt WebChannel host is not connected")); return; }
    host.cancelExport((raw) => { try { resolve(JSON.parse(raw)); } catch (error) { reject(error); } });
  });
}
export function relinkMediaAssetDialog(assetId: string, baseRevision: number): Promise<CommandResponse & { message?: string }> {
  return new Promise((resolve, reject) => {
    const host = activeHost; if (!host) { reject(new Error("Qt WebChannel host is not connected")); return; }
    host.relinkMediaAssetDialog(JSON.stringify({ asset_id: assetId, base_revision: baseRevision }), (raw) => settleCommandResponse("relinkMediaAssetDialog", raw, resolve, reject));
  });
}
export interface AudioMonitorStatus { state: "idle" | "preparing" | "ready" | "playing" | "silent" | "unavailable" | "error"; backend?: string; message?: string | null; duration_seconds?: number; audio_offset_seconds?: number; stage?: string }

interface WebChannelInstance {
  objects: { mediastudio?: TimelineHostProxy };
}

declare global {
  interface Window {
    qt?: { webChannelTransport?: unknown };
    QWebChannel?: new (transport: unknown, callback: (channel: WebChannelInstance) => void) => void;
  }
}

export interface BridgeHandlers {
  onSnapshot(raw: string): void;
  onPreview(raw: string): void;
  onStatus(status: BridgeStatus, detail?: string): void;
  onPlayback?(raw: string): void;
  onMediaImport?(raw: string): void;
  onThumbnail?(raw: string): void;
  onExport?(raw: string): void;
  onAudioMonitor?(raw: string): void;
  onPreviewContext?(raw: string): void;
  onCommandCompleted?(result: CommandResponse): void;
}

export function hasQtTransport(): boolean {
  return Boolean(window.qt && window.qt.webChannelTransport && window.QWebChannel);
}

export function reportPreviewDisplayed(raw: string): void {
  activeHost?.reportPreviewDisplayed?.(raw);
}

export function connectWebChannel(handlers: BridgeHandlers): () => void {
  if (!hasQtTransport()) {
    handlers.onStatus("fixture", "No Qt transport: using the checked-in canonical demo snapshot.");
    return () => undefined;
  }
  let active = true;
  handlers.onStatus("connecting");
  try {
    new window.QWebChannel!(window.qt!.webChannelTransport, (channel) => {
      if (!active) return;
      const host = channel.objects.mediastudio;
      if (!host) {
        handlers.onStatus("error", "WebChannel connected but the mediastudio object is missing.");
        return;
      }
      activeHost = host;
      host.snapshotChanged.connect((raw) => {
        if (active) handlers.onSnapshot(raw);
      });
      host.previewChanged.connect((raw) => {
        if (active) handlers.onPreview(raw);
      });
      host.previewContextChanged?.connect((raw) => {
        if (active) handlers.onPreviewContext?.(raw);
      });
      host.projectCommandCompleted?.connect((raw) => {
        if (active) onProjectCommandCompleted(raw);
      });
      onCommandCompletedHandler = (result) => { if (active) handlers.onCommandCompleted?.(result); };
      host.playbackChanged.connect((raw) => {
        if (active) handlers.onPlayback?.(raw);
      });
      host.mediaImportChanged.connect((raw) => {
        if (active) handlers.onMediaImport?.(raw);
      });
      host.thumbnailChanged.connect((raw) => {
        if (active) handlers.onThumbnail?.(raw);
      });
      host.exportChanged.connect((raw) => {
        if (active) handlers.onExport?.(raw);
      });
      host.audioMonitorChanged.connect((raw) => {
        if (active) handlers.onAudioMonitor?.(raw);
      });
      handlers.onStatus("connected", "Qt WebChannel · authoritative project sync");
      host.getSnapshot((raw) => {
        if (active) handlers.onSnapshot(raw);
      });
      host.getPreviewContext?.((raw) => {
        if (active) handlers.onPreviewContext?.(raw);
      });
      // Query context before the current preview on connect: the formal React
      // gate must know the generation/epoch before it can accept that snapshot.
      host.getPreview((raw) => {
        if (active) handlers.onPreview(raw);
      });
      host.getPlayback((raw) => {
        if (active) handlers.onPlayback?.(raw);
      });
      host.getMediaImportStatus((raw) => {
        if (active) handlers.onMediaImport?.(raw);
      });
      host.getAudioMonitorStatus((raw) => {
        if (active) handlers.onAudioMonitor?.(raw);
      });
    });
  } catch (error) {
    handlers.onStatus("error", error instanceof Error ? error.message : String(error));
  }
  return () => {
    active = false;
    onCommandCompletedHandler = null;
    activeHost = null;
  };
}
