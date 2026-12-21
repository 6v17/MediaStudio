import { useEffect, useRef, useState } from "react";

interface Ticket {
  job_id: number; generation: number; sequence_id: string; revision: number; epoch: number; frame: number; requested_at: number;
}
interface Context { generation: number; sequence_id: string; revision: number; epoch: number; mode: string }
interface FrameMessage { ticket: Ticket; data_url: string; width: number; height: number }
interface Displayed { ticket: Ticket; data_url: string; width: number; height: number }

function validationReason(ticket: Ticket, context: Context, last: { epoch: number; frame: number } | null): string | null {
  if (ticket.generation !== context.generation) return "wrong_generation";
  if (ticket.sequence_id !== context.sequence_id) return "wrong_sequence";
  if (ticket.revision !== context.revision) return "wrong_revision";
  if (ticket.epoch !== context.epoch) return "wrong_epoch";
  if (last && last.epoch === ticket.epoch && ticket.frame <= last.frame) return "duplicate_or_older_frame";
  return null;
}

export function ExperimentPreview() {
  const hostRef = useRef<any>(null);
  const contextRef = useRef<Context | null>(null);
  const lastRef = useRef<{ epoch: number; frame: number } | null>(null);
  const [connected, setConnected] = useState(false);
  const [context, setContext] = useState<Context | null>(null);
  const [displayed, setDisplayed] = useState<Displayed | null>(null);
  const [acceptedCount, setAcceptedCount] = useState(0);
  const [rejectedCount, setRejectedCount] = useState(0);
  const [lastReject, setLastReject] = useState("");
  const [transportError, setTransportError] = useState("");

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
      const onFrame = (raw: string) => {
        const jsReceived = performance.now();
        const message = JSON.parse(raw) as FrameMessage;
        const ticket = message.ticket;
        host.reportReactReceived(JSON.stringify({ ticket, js_received_ms: jsReceived }));
        const current = contextRef.current;
        if (!current) { reject(ticket, "no_context"); return; }
        const reason = validationReason(ticket, current, lastRef.current);
        if (reason) { reject(ticket, reason); return; }
        // Secondary guard is re-checked after asynchronous image decode; a newer
        // context/frame may legitimately arrive while this bitmap is decoding.
        const image = new Image();
        image.onload = () => {
          if (!active) return;
          const latest = contextRef.current;
          const lateReason = latest ? validationReason(ticket, latest, lastRef.current) : "no_context";
          if (lateReason) { reject(ticket, lateReason); return; }
          lastRef.current = { epoch: ticket.epoch, frame: ticket.frame };
          setDisplayed({ ticket, data_url: message.data_url, width: message.width, height: message.height });
          setAcceptedCount((count) => count + 1);
          const jsDisplayed = performance.now();
          requestAnimationFrame(() => {
            if (active) host.reportReactDisplayed(JSON.stringify({ ticket, js_displayed_ms: jsDisplayed, js_received_ms: jsReceived }));
          });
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
      data-last-reject={lastReject}>
      <header>
        <div><span className="kicker">PHASE 1.8.2 STEP 3 · ISOLATED EXPERIMENT</span><h1>Preview Pipeline A/B Harness</h1></div>
        <div className={`connection ${connected ? "ok" : ""}`}>{connected ? "WebChannel connected" : transportError || "connecting…"}</div>
      </header>
      <section className="body">
        <div className="stage">
          {displayed ? <img src={displayed.data_url} alt={`Worker preview frame ${displayed.ticket.frame}`} draggable={false} /> : <div className="waiting">Waiting for validated worker frame…</div>}
          <div className="badge">WORKER PIPELINE · {displayed ? `FRAME ${displayed.ticket.frame}` : "NO FRAME"}</div>
        </div>
        <aside>
          <h2>React token gate</h2>
          <dl>
            <dt>Context</dt><dd>{context ? `gen ${context.generation} · rev ${context.revision} · epoch ${context.epoch} · ${context.mode}` : "—"}</dd>
            <dt>Displayed token</dt><dd>{displayed ? `job ${displayed.ticket.job_id} · frame ${displayed.ticket.frame} · epoch ${displayed.ticket.epoch}` : "—"}</dd>
            <dt>Accepted / rejected</dt><dd data-testid="counts">{acceptedCount} / {rejectedCount}</dd>
            <dt>Last rejection</dt><dd>{lastReject || "—"}</dd>
            <dt>Payload</dt><dd>{displayed ? `${displayed.width}×${displayed.height} PNG data URL` : "—"}</dd>
          </dl>
          <p>Experimental page only. Frames arrive through real Qt WebChannel; React validates generation, sequence, revision, epoch and monotonic frame before updating the image.</p>
        </aside>
      </section>
    </main>
  );
}
