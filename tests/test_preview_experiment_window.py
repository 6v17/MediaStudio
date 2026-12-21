from __future__ import annotations
from copy import deepcopy
import json
from pathlib import Path
import time
from PySide6.QtCore import QEventLoop, QTimer
from mediastudio.experiments.preview_window import PreviewExperimentWindow


def _pump(ms: int) -> None:
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()


def test_real_experiment_window_worker_to_react_token_gate_and_lifecycle(qapp, phase12_project) -> None:
    root = Path(__file__).resolve().parents[1]
    w = PreviewExperimentWindow(phase12_project, base_dir=root / "samples/phase12", preview_width=320, width=1100, height=760)
    host = w.host
    w.show()
    def dom() -> dict:
        loop = QEventLoop(); out = {}
        def done(value): out["v"] = value; loop.quit()
        w.view.page().runJavaScript("JSON.stringify(document.querySelector('.experiment-root')?.dataset||{})", done)
        QTimer.singleShot(2000, loop.quit); loop.exec()
        return json.loads(out.get("v") or "{}")
    def wait(pred, label: str, timeout: float = 15.0) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if host._worker_error: raise AssertionError(host._worker_error)
            if pred(dom()): return
            _pump(25)
        raise AssertionError(f"timeout {label}: dom={dom()} scheduler={host.scheduler.snapshot()}")
    try:
        wait(lambda d: host._client_ready and host._worker_ready and d.get("uiReady") == "true", "real window & React ready", 60)
        host.seek(75)
        wait(lambda d: d.get("displayedFrame") == "75" and d.get("acceptedCount") == "1", "React displayed worker frame75")
        host.play(); _pump(520); host.pause()
        def pause_frame_displayed(d: dict) -> bool:
            if not host.scheduler.pause_settled:
                return False
            settled_records = [r for r in host._records.values() if r.get("frame") == host._frame and r.get("ticket", {}).get("epoch") == host.scheduler.epoch and "accepted_at" in r and "react_displayed_at" in r]
            return bool(settled_records) and d.get("displayedJob") == str(max(r["ticket"]["job_id"] for r in settled_records))
        wait(pause_frame_displayed, "pause settled after React display", 10)
        shown = host._last_emitted_payload
        assert shown is not None and shown["ticket"]["frame"] == host._frame and shown["ticket"]["epoch"] == host.scheduler.epoch
        displayed_records = [r for r in host._records.values() if "react_displayed_at" in r]
        assert len(displayed_records) >= 2 and host.scheduler.snapshot()["max_in_flight_observed"] == 1 and host.scheduler.snapshot()["max_pending_latest_observed"] == 1
        for record in displayed_records:
            assert record["requested_at"] <= record["dispatched_at"] <= record["accepted_at"] <= record["emitted_at"] <= record["react_received_at"] <= record["react_displayed_at"]
            assert record["react_displayed_on_main_thread"] is True and record["worker_thread_id"] == host._worker_info["owner_thread_id"] != host.main_thread_id
        before = dom(); accepted_before = int(before["acceptedCount"]); displayed_frame = before["displayedFrame"]
        # Bypass main-thread scheduler and inject a stale old-epoch frame: React must reject it.
        stale = deepcopy(shown); stale["ticket"].update({"job_id": 910001, "epoch": shown["ticket"]["epoch"] - 1, "frame": 239})
        host.inject_experiment_frame(stale)
        wait(lambda d: d.get("rejectedCount") == "1" and d.get("lastReject") == "wrong_epoch", "React rejects old epoch")
        assert dom()["displayedFrame"] == displayed_frame and dom()["acceptedCount"] == str(accepted_before)
        # Same epoch but wrong revision is also rejected by the React-side token gate.
        wrong_rev = deepcopy(shown); wrong_rev["ticket"].update({"job_id": 910002, "revision": shown["ticket"]["revision"] + 1, "frame": 239})
        host.inject_experiment_frame(wrong_rev)
        wait(lambda d: d.get("rejectedCount") == "2" and d.get("lastReject") == "wrong_revision", "React rejects wrong revision")
        assert dom()["displayedFrame"] == displayed_frame and dom()["acceptedCount"] == str(accepted_before)
        assert [entry["reason"] for entry in host._react_rejected[-2:]] == ["wrong_epoch", "wrong_revision"]
    finally:
        w.close(); _pump(250)
        assert host._closed and host.worker._thread.isFinished()
        closed = host.worker._worker.closed_info or {}
        assert closed.get("session_closed") and closed.get("same_thread_as_create") and host.worker._thread.isFinished()


def test_real_experiment_window_http_binary_transport_pixels_match_worker(qapp, phase12_project) -> None:
    root = Path(__file__).resolve().parents[1]
    w = PreviewExperimentWindow(phase12_project, base_dir=root / "samples/phase12", preview_width=320, transport_mode="http_binary", width=1100, height=760)
    host = w.host; w.show()
    def dom() -> dict:
        loop = QEventLoop(); out = {}
        def done(value): out["v"] = value; loop.quit()
        w.view.page().runJavaScript("JSON.stringify(document.querySelector('.experiment-root')?.dataset||{})", done)
        QTimer.singleShot(2500, loop.quit); loop.exec()
        return json.loads(out.get("v") or "{}")
    def wait(pred, label: str, timeout: float = 30.0) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if host._worker_error: raise AssertionError(host._worker_error)
            if pred(dom()): return
            _pump(40)
        raise AssertionError(f"timeout {label}: dom={dom()} error={host._worker_error}")
    try:
        wait(lambda d: host._client_ready and host._worker_ready and d.get("uiReady") == "true", "binary experiment ready", 60)
        host.seek(120)  # one of the deterministic pixel-verification frames
        wait(lambda d: d.get("displayedFrame") == "120" and d.get("lastTransport") == "http_binary", "React displayed binary-fetched frame120")
        verified = None
        end = time.monotonic() + 10
        while time.monotonic() < end:
            _pump(50)
            verified = next((r for r in host._records.values() if r.get("frame") == 120), None)
            if verified and verified.get("react_decoded_rgba_matches_worker") is True and verified.get("http_binary_matches_worker_png") is True: break
        assert verified is not None and verified["react_fetched_png_sha256"] == verified["png_sha256_expected"]
        assert verified["react_decoded_rgba_sha256"] == verified["rgba_sha256"] and verified["react_decoded_rgba_matches_worker"] is True
        assert verified["transport"] == "http_binary" and "data_url" not in verified and "data_url_chars" not in verified
        assert verified["http_png_bytes"] > 0 and verified["png_encode_ms"] > 0 and verified["base64_ms"] < 1.0
        assert dom()["acceptedCount"] == "1"
    finally:
        w.close(); _pump(250)
        closed = host.worker._worker.closed_info or {}
        assert closed.get("session_closed") and closed.get("same_thread_as_create") and host.worker._thread.isFinished()


def _run_single_frame_mode(qapp, phase12_project, *, transport_mode: str, png_encoder: str) -> tuple[dict, dict]:
    root = Path(__file__).resolve().parents[1]
    w = PreviewExperimentWindow(phase12_project, base_dir=root / "samples/phase12", preview_width=320, transport_mode=transport_mode, png_encoder=png_encoder, width=1100, height=760)
    host = w.host; w.show()
    def dom() -> dict:
        loop = QEventLoop(); out = {}
        def done(value): out["v"] = value; loop.quit()
        w.view.page().runJavaScript("JSON.stringify(document.querySelector('.experiment-root')?.dataset||{})", done)
        QTimer.singleShot(2500, loop.quit); loop.exec()
        return json.loads(out.get("v") or "{}")
    try:
        end = time.monotonic() + 30
        while time.monotonic() < end and not (host._client_ready and host._worker_ready and dom().get("uiReady") == "true"):
            _pump(40)
        assert host._client_ready and host._worker_ready and not host._worker_error
        host.seek(120)
        end = time.monotonic() + 15
        verified = None
        while time.monotonic() < end:
            _pump(40)
            shown = dom()
            if shown.get("displayedFrame") == "120" and shown.get("lastTransport") == transport_mode:
                verified = next((r for r in host._records.values() if r.get("frame") == 120), None)
                if verified and verified.get("react_decoded_rgba_matches_worker") is True:
                    break
        assert verified is not None and verified.get("react_decoded_rgba_matches_worker") is True, verified
        assert dom()["displayedFrame"] == "120" and dom()["acceptedCount"] == "1"
        return dict(verified), dom()
    finally:
        w.close(); _pump(250)
        closed = host.worker._worker.closed_info or {}
        assert closed.get("session_closed") and closed.get("same_thread_as_create") and host.worker._thread.isFinished()


def test_real_experiment_window_fast_zlib_png_is_pixel_identical(qapp, phase12_project) -> None:
    record, _ = _run_single_frame_mode(qapp, phase12_project, transport_mode="data_url", png_encoder="fast_zlib")
    assert record["png_encode_ms"] > 0 and record["base64_ms"] > 0 and record["png_bytes"] > 0
    assert record["main_decoded_png_sha256"] == record["png_sha256_expected"] and record["data_url_matches_worker_png"] is True
    assert record["react_decoded_rgba_sha256"] == record["rgba_sha256"]
    assert record["transport"] == "data_url"


def test_real_experiment_window_raw_rgba_canvas_is_pixel_identical_without_png(qapp, phase12_project) -> None:
    record, _ = _run_single_frame_mode(qapp, phase12_project, transport_mode="raw_rgba", png_encoder="qt")
    assert record["transport"] == "raw_rgba" and record["http_raw_bytes"] == record["width"] * record["height"] * 4
    assert record["png_encode_ms"] == 0 and record["base64_ms"] == 0 and record["png_bytes"] is None
    assert record["react_fetched_raw_sha256"] == record["rgba_sha256"] and record["http_raw_matches_worker_rgba"] is True
    assert record["react_decoded_rgba_sha256"] == record["rgba_sha256"]


def test_raw_rgba_play_seek_pause_settles_and_injected_old_epoch_cannot_rollback(qapp, phase12_project) -> None:
    root = Path(__file__).resolve().parents[1]
    w = PreviewExperimentWindow(phase12_project, base_dir=root / "samples/phase12", preview_width=320, transport_mode="raw_rgba", width=1100, height=760)
    host = w.host; w.show()
    def dom() -> dict:
        loop = QEventLoop(); out = {}
        def done(value): out["v"] = value; loop.quit()
        w.view.page().runJavaScript("JSON.stringify(document.querySelector('.experiment-root')?.dataset||{})", done)
        QTimer.singleShot(2500, loop.quit); loop.exec()
        return json.loads(out.get("v") or "{}")
    try:
        end = time.monotonic() + 30
        while time.monotonic() < end and not (host._client_ready and host._worker_ready and dom().get("uiReady") == "true"):
            _pump(40)
        assert host._client_ready and host._worker_ready and not host._worker_error
        host.seek(75)
        end = time.monotonic() + 10
        while time.monotonic() < end and dom().get("displayedFrame") != "75": _pump(40)
        assert dom()["displayedFrame"] == "75"
        host.play(); _pump(180); host.seek(160); _pump(100); host.seek(40); _pump(160); host.pause()
        settled_frame = host._frame
        end = time.monotonic() + 12
        final_record = None
        while time.monotonic() < end:
            _pump(40)
            settle_candidates = [r for r in host._records.values() if r.get("frame") == settled_frame and r.get("ticket", {}).get("epoch") == host.scheduler.epoch and "accepted_at" in r]
            final_record = max(settle_candidates, key=lambda r: r["ticket"]["job_id"], default=None)
            if host.scheduler.pause_settled and final_record and "react_displayed_at" in final_record and dom().get("displayedFrame") == str(settled_frame): break
        assert host.scheduler.pause_settled and final_record and "react_displayed_at" in final_record
        assert dom()["displayedFrame"] == str(settled_frame) and dom()["lastTransport"] == "raw_rgba"
        # Normal raw playback may asynchronously complete an older HTTP fetch after a newer one;
        # React's second token gate must reject it and keep the displayed frame monotonic.
        for epoch in sorted({r["ticket"]["epoch"] for r in host._records.values() if "react_displayed_at" in r and "ticket" in r}):
            frames = [r["frame"] for r in sorted(host._records.values(), key=lambda x: x.get("react_displayed_at", 0)) if "react_displayed_at" in r and r["ticket"]["epoch"] == epoch]
            assert frames == sorted(frames) and len(frames) == len(set(frames))
        before = dom(); last = deepcopy(host._last_emitted_payload); assert last is not None
        stale = deepcopy(last); stale["ticket"].update({"job_id": 920001, "epoch": last["ticket"]["epoch"] - 1, "frame": 239})
        host.inject_experiment_frame(stale)
        end = time.monotonic() + 5
        while time.monotonic() < end and not any(r.get("reason") == "wrong_epoch" for r in host._react_rejected): _pump(40)
        assert any(r.get("reason") == "wrong_epoch" for r in host._react_rejected)
        assert dom()["displayedFrame"] == before["displayedFrame"] and dom()["lastTransport"] == "raw_rgba"
        assert dom()["acceptedCount"] == before["acceptedCount"]
    finally:
        w.close(); _pump(250)
        closed = host.worker._worker.closed_info or {}
        assert closed.get("session_closed") and closed.get("same_thread_as_create") and host.worker._thread.isFinished()
