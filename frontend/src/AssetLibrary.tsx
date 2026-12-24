import type { MediaAsset } from "./model";
import type { ThumbnailResponse } from "./bridge";
import type { AssetPlacement } from "./editor";

interface Props {
  assets: MediaAsset[];
  thumbnails: Record<string, ThumbnailResponse>;
  usage: Record<string, number>;
  selectedId: string | null;
  view: "grid" | "list";
  busy: boolean;
  error: string;
  onSelect: (id: string) => void;
  onView: (view: "grid" | "list") => void;
  onClose: () => void;
  onReveal: (id: string) => void;
  onRemove: (id: string) => void;
  onDragStart: (id: string) => void;
  onDragEnd: () => void;
  missingIds: Set<string>;
  onRelink: (id: string) => void;
  atPlayheadPlacement: AssetPlacement | null;
  appendPlacement: AssetPlacement | null;
  onAddAtPlayhead: (id: string) => void;
  onAppend: (id: string) => void;
}

function duration(asset: MediaAsset): string {
  return (asset.duration_frames * asset.frame_rate.den / asset.frame_rate.num).toFixed(2);
}

function Thumb({ asset, state }: { asset: MediaAsset; state?: ThumbnailResponse }) {
  if (asset.kind === "audio") {
    return <div className="asset-thumb-placeholder"><span>♪</span><small>audio only</small></div>;
  }
  if (state?.status === "ready" && state.data_url) {
    return <img src={state.data_url} alt={`Thumbnail of ${asset.name}`} draggable={false} />;
  }
  return <div className="asset-thumb-placeholder"><span>{state?.status === "failed" ? "!" : "▶"}</span><small>{state?.status === "failed" ? "no thumbnail" : "generating…"}</small></div>;
}

export function AssetLibrary({ assets, thumbnails, usage, selectedId, view, busy, error, onSelect, onView, onClose, onReveal, onRemove, onDragStart, onDragEnd, missingIds, onRelink, atPlayheadPlacement, appendPlacement, onAddAtPlayhead, onAppend }: Props) {
  const selected = assets.find((asset) => asset.id === selectedId) ?? null;
  const selectedMissing = selected ? missingIds.has(selected.id) : false;
  const beginDrag = (event: React.DragEvent<HTMLButtonElement>, asset: MediaAsset) => {
    event.dataTransfer.setData("application/x-mediastudio-asset", asset.id);
    event.dataTransfer.setData("text/plain", asset.id);
    event.dataTransfer.effectAllowed = "copy";
    onSelect(asset.id);
    onDragStart(asset.id);
  };
  return (
    <aside className="library-drawer" data-testid="asset-library" aria-label="Media library">
      <div className="library-head">
        <div>
          <div className="eyebrow">MEDIA LIBRARY</div>
          <h2>Assets <span>{assets.length}</span></h2>
        </div>
        <div className="library-head-actions">
          <button type="button" className={`view-toggle ${view === "grid" ? "is-active" : ""}`} onClick={() => onView("grid")} aria-label="Thumbnail view" title="Thumbnail view">▦</button>
          <button type="button" className={`view-toggle ${view === "list" ? "is-active" : ""}`} onClick={() => onView("list")} aria-label="List view" title="List view">☰</button>
          <button type="button" className="library-close" onClick={onClose} aria-label="Close media library">×</button>
        </div>
      </div>

      <div className="library-scroll">
        {assets.length === 0 && <div className="library-empty"><b>No media yet</b><span>Import video files to start building your material library.</span></div>}
        {view === "grid" ? (
          <div className="asset-grid" data-view="grid">
            {assets.map((asset) => (
              <button type="button" key={asset.id} draggable onDragStart={(event) => beginDrag(event, asset)} onDragEnd={onDragEnd} className={`asset-card ${asset.id === selectedId ? "is-selected" : ""}`} onClick={() => onSelect(asset.id)} aria-label={`Select asset ${asset.name}`}>
                <div className="asset-card-thumb"><Thumb asset={asset} state={thumbnails[asset.id]} /><span className="asset-duration">{duration(asset)}s</span>{asset.has_audio ? <span className="asset-audio-badge">AUDIO</span> : null}{missingIds.has(asset.id) && <span className="asset-missing-badge">MISSING</span>}</div>
                <div className="asset-card-info"><strong title={asset.name}>{asset.name}</strong><small>{asset.kind === "audio" ? `audio only · ${asset.frame_rate.num}/${asset.frame_rate.den} fps grid` : `${asset.width}×${asset.height} · ${asset.frame_rate.num}/${asset.frame_rate.den} fps`}</small></div>
              </button>
            ))}
          </div>
        ) : (
          <div className="asset-list" data-view="list">
            {assets.map((asset) => (
              <button type="button" key={asset.id} draggable onDragStart={(event) => beginDrag(event, asset)} onDragEnd={onDragEnd} className={`asset-row ${asset.id === selectedId ? "is-selected" : ""}`} onClick={() => onSelect(asset.id)} aria-label={`Select asset ${asset.name}`}>
                <div className="asset-row-thumb"><Thumb asset={asset} state={thumbnails[asset.id]} /></div>
                <div className="asset-row-info"><strong>{asset.name}</strong><small>{missingIds.has(asset.id) ? "MISSING SOURCE · relink required" : asset.kind === "audio" ? `audio only · ${duration(asset)} s · ${asset.frame_rate.num}/${asset.frame_rate.den} grid` : `${duration(asset)} s · ${asset.width}×${asset.height} · ${asset.frame_rate.num}/${asset.frame_rate.den}`}</small></div>
                <span className={`asset-use-dot ${usage[asset.id] ? "is-used" : ""}`}>{usage[asset.id] ?? 0}</span>
              </button>
            ))}
          </div>
        )}
      </div>

      {selected && (
        <div className="asset-detail" data-testid="asset-detail">
          <div className="asset-detail-title"><strong>{selected.name}</strong><span className={`asset-use-badge ${selectedMissing ? "is-missing" : usage[selected.id] ? "is-used" : ""}`}>{selectedMissing ? "MISSING FILE" : usage[selected.id] ? `IN USE · ${usage[selected.id]} clip(s)` : "UNUSED"}</span></div>
          <div className="asset-detail-path" title={selected.path}>{selected.path}</div>
          <div className="asset-detail-grid">
            <div><span>DURATION</span><b>{duration(selected)} s</b><small>{selected.duration_frames} frames</small></div>
            <div><span>{selected.kind === "audio" ? "MEDIA" : "CANVAS"}</span><b>{selected.kind === "audio" ? "Audio only" : `${selected.width}×${selected.height}`}</b><small>{selected.frame_rate.num}/{selected.frame_rate.den} fps grid</small></div>
            <div><span>AUDIO</span><b>{selected.has_audio ? "Yes" : "No"}</b><small>{selected.has_audio ? "embedded stream" : "video only"}</small></div>
          </div>
          {selectedMissing ? <div className="asset-protection-note">Source file is missing on disk. Relink a compatible file to restore preview and export; the project remains open with its media references intact.</div> : usage[selected.id] ? <div className="asset-protection-note">Referenced by {usage[selected.id]} timeline clip(s). Remove or reassign those clips before removing from the library.</div> : <div className="asset-protection-note ok">Not referenced by any Clip. Removing affects project library only — disk file is never deleted.</div>}
          {error && <div className="asset-error" role="alert">{error}</div>}
          {atPlayheadPlacement && appendPlacement && (
            <div className="asset-placement-note" data-testid="asset-placement-note">
              {atPlayheadPlacement.ok
                ? `Playhead -> ${atPlayheadPlacement.trackName} @ f${atPlayheadPlacement.timelineStart}`
                : atPlayheadPlacement.message}
              {" · "}
              {appendPlacement.ok
                ? `Append -> ${appendPlacement.trackName} @ f${appendPlacement.timelineStart}`
                : appendPlacement.message}
            </div>
          )}
          <div className="asset-detail-actions">
            {atPlayheadPlacement && appendPlacement && (
              <>
                <button type="button" className="asset-add" data-testid="asset-add-at-playhead"
                  disabled={busy || selectedMissing || !atPlayheadPlacement.ok}
                  title={selectedMissing ? "Relink the missing source before adding clips"
                    : atPlayheadPlacement.ok ? `Add full asset at frame ${atPlayheadPlacement.timelineStart} on ${atPlayheadPlacement.trackName}`
                    : atPlayheadPlacement.message}
                  aria-label="Add selected asset at playhead"
                  onClick={() => onAddAtPlayhead(selected.id)}>+ ADD AT PLAYHEAD</button>
                <button type="button" className="asset-add" data-testid="asset-append"
                  disabled={busy || selectedMissing || !appendPlacement.ok}
                  title={selectedMissing ? "Relink the missing source before adding clips"
                    : appendPlacement.ok ? `Append full asset at end frame ${appendPlacement.timelineStart} on ${appendPlacement.trackName}`
                    : appendPlacement.message}
                  aria-label="Append selected asset to timeline end"
                  onClick={() => onAppend(selected.id)}>APPEND</button>
              </>
            )}
            {selectedMissing && <button type="button" className="relink" onClick={() => onRelink(selected.id)} disabled={busy} aria-label="Relink missing asset">Relink file…</button>}
            <button type="button" onClick={() => onReveal(selected.id)} disabled={busy || selectedMissing} aria-label="Reveal asset in file manager">Reveal file</button>
            <button type="button" className="danger" onClick={() => onRemove(selected.id)} disabled={busy || Boolean(usage[selected.id])} aria-label="Remove asset from project" title={usage[selected.id] ? "Asset is in use by timeline clips" : "Remove from project library only; disk file stays untouched"}>Remove from project</button>
          </div>
        </div>
      )}
    </aside>
  );
}
