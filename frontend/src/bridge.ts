/** Qt WebChannel transport. The official qwebchannel.js is loaded by index.html
 * (vendored from Qt 6.8/qwebchannel with its original license header). */

export type BridgeStatus = "connecting" | "connected" | "fixture" | "error";

interface SignalLike {
  connect(callback: (payload: string) => void): void;
}

interface TimelineHostProxy {
  snapshotChanged: SignalLike;
  previewChanged: SignalLike;
  getSnapshot(callback: (json: string) => void): void;
  getPreview(callback: (json: string) => void): void;
}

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
}

export function hasQtTransport(): boolean {
  return Boolean(window.qt && window.qt.webChannelTransport && window.QWebChannel);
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
      host.snapshotChanged.connect((raw) => {
        if (active) handlers.onSnapshot(raw);
      });
      host.previewChanged.connect((raw) => {
        if (active) handlers.onPreview(raw);
      });
      handlers.onStatus("connected", "Qt WebChannel · live read-only snapshot");
      host.getSnapshot((raw) => {
        if (active) handlers.onSnapshot(raw);
      });
      host.getPreview((raw) => {
        if (active) handlers.onPreview(raw);
      });
    });
  } catch (error) {
    handlers.onStatus("error", error instanceof Error ? error.message : String(error));
  }
  return () => {
    active = false;
  };
}
