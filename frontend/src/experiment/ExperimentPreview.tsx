import { useEffect, useRef, useState } from "react";

interface Ticket {
  job_id: number; generation: number; sequence_id: string; revision: number; epoch: number; frame: number; requested_at: number;
}
interface Context { generation: number; sequence_id: string; revision: number; epoch: number; mode: string }
interface FrameMessage { ticket: Ticket; data_url?: string; binary_url?: string; raw_url?: string; width: number; height: number; verify_pixels?: boolean }
interface DisplayedDataUrl { ticket: Ticket; data_url: string; width: number; height: number }
interface DisplayedBitmap { ticket: Ticket; bitmap: ImageBitmap; width: number; height: number }
interface DisplayedRaw { ticket: Ticket; image_data: ImageData; width: number; height: number; verify: boolean }
type Displayed = DisplayedDataUrl | DisplayedBitmap | DisplayedRaw;

function validationReason(ticket: Ticket, context: Context, last: { epoch: number; frame: number } | null): string | null {
  if (ticket.generation !== context.generation) return "wrong_generation";
  if (ticket.sequence_id !== context.sequence_id) return "wrong_sequence";
  if (ticket.revision !== context.revision) return "wrong_revision";
  if (ticket.epoch !== context.epoch) return "wrong_epoch";
  if (last && last.epoch === ticket.epoch && ticket.frame <= last.frame) return "duplicate_or_older_frame";
  return null;
}

async function digestHex(buffer: ArrayBuffer): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", buffer);
  return Array.from(new Uint8Array(digest)).map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

function reportDecodedPixels(host: any, ticket: Ticket, source: CanvasImageSource, width: number, height: number, fetchedPngSha?: string) {
  try {
    const canvas = document.createElement("canvas"); canvas.width = width; canvas.height = height;
    const context = canvas.getContext("2d", { willReadFrequently: true });
    if (!context) return;
    context.drawImage(source, 0, 0, width, height);
    const pixels = context.getImageData(0, 0, width, height).data;
    void digestHex(pixels.buffer as ArrayBuffer).then((rgba_sha256) => {
      host.reportReactPixelHash(JSON.stringify({ ticket, rgba_sha256, ...(fetchedPngSha ? { fetched_png_sha256: fetchedPngSha } : {}) }));
    }).catch(() => undefined);
  } catch { /* pixel verification is diagnostic only and never blocks display */ }
}

export function ExperimentPreview() {
  const hostRef = useRef<any>(null);
  const contextRef = useRef<Context | null>(null);
  const lastRef = useRef<{ epoch: number; frame: number } | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const [connected, setConnected] = useState(false);
  const [context, setContext] = useState<Context | null>(null);
  const [displayed, setDisplayed] = useState<Displayed | null>(null);
  const [acceptedCount, setAcceptedCount] = useState(0);
  const [rejectedCount, setRejectedCount] = useState(0);
  const [lastReject, setLastReject] = useState("");
  const [lastTransport, setLastTransport] = useState("");
  const [transportError, setTransportError] = useState("");

  useEffect(() => {
    if (displayed && "bitmap" in displayed && canvasRef.current) {
      const canvas = canvasRef.current; const ctx = canvas.getContext("2d");
      if (ctx) { canvas.width = displayed.width; canvas.height = displayed.height; ctx.drawImage(displayed.bitmap, 0, 0, displayed.width, displayed.height); }
    }
    if (displayed && "image_data" in displayed && canvasRef.current) {
      const canvas = canvasRef.current; const ctx = canvas.getContext("2d", { willReadFrequently: displayed.verify });
      if (ctx) {
        canvas.width = displayed.width; canvas.height = displayed.height;
        ctx.putImageData(displayed.image_data, 0, 0);
        if (displayed.verify) {
          const pixels = ctx.getImageData(0, 0, displayed.width, displayed.height).data;
          void digestHex(pixels.buffer as ArrayBuffer).then((rgba_sha256) => {
            hostRef.current?.reportReactPixelHash(JSON.stringify({ ticket: displayed.ticket, rgba_sha256 }));
          }).catch(() => undefined);
        }
      }
    }
  }, [displayed]);

  useEffect(() => {
    const transport = (window as any).qt?.webChannelTransport;
    const QWebChannel = (window as any).QWebChannel;
    if (!transport || !QWebChannel) { setTransportError("Qt WebChannel transport unavailable"); return; }
    let active = true;
    new QWebChannel(transport, (channel: any) => {
      if (!active) return;
      const host = channel.objects.mediastudio;
      if (!host) { setTransportError("mediastudio WebChannel object unavailable"); return; }
      hostRef.current = host;
      const reject = (ticket: Ticket, reason: string) => {
        host.reportReactRejected(JSON.stringify({ ticket, reason }));
        setRejectedCount((count) => count + 1);
        setLastReject(reason);
      };
      const updateContext = (raw: string) => {
        const next = JSON.parse(raw) as Context;
        contextRef.current = next;
        setContext(next);
      };
      const accept = (ticket: Ticket, next: Displayed, transportName: string, jsReceived: number, jsDecoded: number, displayReporting: Record<string, unknown>, pixelSource: CanvasImageSource | null, fetchedPngSha?: string) => {
        lastRef.current = { epoch: ticket.epoch, frame: ticket.frame };
        setDisplayed(next);
        setAcceptedCount((count) => count + 1);
        setLastTransport(transportName);
        const jsDisplayed = performance.now();
        requestAnimationFrame(() => {
          if (!active) return;
          host.reportReactDisplayed(JSON.stringify({ ticket, js_received_ms: jsReceived, js_decoded_ms: jsDecoded, js_displayed_ms: jsDisplayed, transport: transportName, ...displayReporting }));
        });
        if (pixelSource) reportDecodedPixels(host, ticket, pixelSource, next.width, next.height, fetchedPngSha);
      };
      const onFrame = (raw: string) => {
        const jsReceived = performance.now();
        const message = JSON.parse(raw) as FrameMessage;
        const ticket = message.ticket;
        host.reportReactReceived(JSON.stringify({ ticket, js_received_ms: jsReceived }));
        const current = contextRef.current;
        if (!current) { reject(ticket, "no_context"); return; }
        const reason = validationReason(ticket, current, lastRef.current);
        if (reason) { reject(ticket, reason); return; }
        if (message.raw_url) {
          const fetchStart = performance.now();
          void fetch(message.raw_url, { cache: "no-store" }).then(async (response) => {
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            const buffer = await response.arrayBuffer();
            const bytesReceived = performance.now();
            if (message.verify_pixels) {
              const fetchedHash = await digestHex(buffer);
              host.reportReactPixelHash(JSON.stringify({ ticket, fetched_raw_sha256: fetchedHash }));
            }
            const decodeStart = performance.now();
            const imageData = new ImageData(new Uint8ClampedArray(buffer), message.width, message.height);
            const decodedAt = performance.now();
            if (!active) return;
            const latest = contextRef.current;
            const lateReason = latest ? validationReason(ticket, latest, lastRef.current) : "no_context";
            if (lateReason) { reject(ticket, lateReason); return; }
            accept(ticket, { ticket, image_data: imageData, width: message.width, height: message.height, verify: Boolean(message.verify_pixels) }, "raw_rgba", jsReceived, decodedAt,
              { js_fetch_start_ms: fetchStart, js_bytes_received_ms: bytesReceived, js_decode_start_ms: decodeStart }, null);
          }).catch(() => { if (active) reject(ticket, "raw_fetch_or_decode_failed"); });
          return;
        }
        if (message.binary_url) {
          const fetchStart = performance.now();
          void fetch(message.binary_url, { cache: "no-store" }).then(async (response) => {
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            const buffer = await response.arrayBuffer();
            const bytesReceived = performance.now();
            const fetchedHash = message.verify_pixels ? await digestHex(buffer) : undefined;
            const decodeStart = performance.now();
            const bitmap = await createImageBitmap(new Blob([buffer], { type: "image/png" }));
            const decodedAt = performance.now();
            if (!active) { bitmap.close(); return; }
            const latest = contextRef.current;
            const lateReason = latest ? validationReason(ticket, latest, lastRef.current) : "no_context";
            if (lateReason) { bitmap.close(); reject(ticket, lateReason); return; }
            accept(ticket, { ticket, bitmap, width: bitmap.width, height: bitmap.height }, "http_binary", jsReceived, decodedAt,
              { js_fetch_start_ms: fetchStart, js_bytes_received_ms: bytesReceived, js_decode_start_ms: decodeStart }, bitmap, fetchedHash);
          }).catch(() => { if (active) reject(ticket, "binary_fetch_or_decode_failed"); });
          return;
        }
        if (!message.data_url) { reject(ticket, "missing_frame_payload"); return; }
        // Data URL path: browser image load/base64 decode, then re-check token after async decode.
        const decodeStart = performance.now();
        const image = new Image();
        image.onload = () => {
          if (!active) return;
          const decodedAt = performance.now();
          const latest = contextRef.current;
          const lateReason = latest ? validationReason(ticket, latest, lastRef.current) : "no_context";
          if (lateReason) { reject(ticket, lateReason); return; }
          accept(ticket, { ticket, data_url: message.data_url as string, width: message.width, height: message.height }, "data_url", jsReceived, decodedAt,
            { js_decode_start_ms: decodeStart }, image);
        };
        image.onerror = () => reject(ticket, "image_decode_failed");
        image.src = message.data_url;
      };
      host.experimentContextChanged.connect(updateContext);
      host.experimentFrameChanged.connect(onFrame);
      host.getExperimentContext((raw: string) => {
        if (active) updateContext(raw);
        host.reportClientReady(JSON.stringify({ js_ready_ms: performance.now() }));
        setConnected(true);
      });
    });
    return () => { active = false; };
  }, []);

  return (
    <main className="experiment-root" data-ui-ready={connected ? "true" : "false"} data-connected={connected ? "true" : "false"}
      data-displayed-frame={displayed?.ticket.frame ?? -1} data-displayed-job={displayed?.ticket.job_id ?? -1}
      data-displayed-epoch={displayed?.ticket.epoch ?? -1} data-accepted-count={acceptedCount} data-rejected-count={rejectedCount}
      data-last-reject={lastReject} data-last-transport={lastTransport}>
      <header>
        <div><span className="kicker">PHASE 1.8.2 STEP 4 · ISOLATED EXPERIMENT</span><h1>Preview Transport / Cost Harness</h1></div>
        <div className={`connection ${connected ? "ok" : ""}`}>{connected ? "WebChannel connected" : transportError || "connecting…"}</div>
      </header>
      <section className="body">
        <div className="stage">
          {displayed ? ("data_url" in displayed ? <img src={displayed.data_url} alt={`Worker preview frame ${displayed.ticket.frame}`} draggable={false} /> : <canvas ref={canvasRef} width={displayed.width} height={displayed.height} data-testid="binary-preview-canvas" aria-label={`Worker preview frame ${displayed.ticket.frame}`} />) : <div className="waiting">Waiting for validated worker frame…</div>}
          <div className="badge">WORKER PIPELINE · {displayed ? `FRAME ${displayed.ticket.frame}` : "NO FRAME"}</div>
        </div>
        <aside>
          <h2>React token gate</h2>
          <dl>
            <dt>Context</dt><dd>{context ? `gen ${context.generation} · rev ${context.revision} · epoch ${context.epoch} · ${context.mode}` : "—"}</dd>
            <dt>Displayed token</dt><dd>{displayed ? `job ${displayed.ticket.job_id} · frame ${displayed.ticket.frame} · epoch ${displayed.ticket.epoch}` : "—"}</dd>
            <dt>Transport</dt><dd>{lastTransport || "—"}</dd>
            <dt>Accepted / rejected</dt><dd data-testid="counts">{acceptedCount} / {rejectedCount}</dd>
            <dt>Last rejection</dt><dd>{lastReject || "—"}</dd>
            <dt>Payload</dt><dd>{displayed ? `${displayed.width}×${displayed.height} ${lastTransport === "raw_rgba" ? "raw RGBA · local HTTP binary · Canvas ImageData" : `${lastTransport === "http_binary" ? "PNG · local HTTP binary" : "PNG · WebChannel data URL"}`}` : "—"}</dd>
          </dl>
          <p>Experimental page only. Frames arrive through real Qt WebChannel (data URL or binary/raw URL metadata); React validates generation, sequence, revision, epoch and monotonic frame before decode and again before display.</p>
        </aside>
      </section>
    </main>
  );
}
