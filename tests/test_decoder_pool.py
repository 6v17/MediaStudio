"""Decoder reuse across compiles: the pool keeps plain shared decoders open."""
from __future__ import annotations

import copy
from dataclasses import replace
import gc
import os
from pathlib import Path
import queue
import shutil
import threading
import time
import weakref

import pytest

from mediastudio.core.project import ClipTransform, Project
from mediastudio.engines.mlt.compiler import DecoderPool, MltProjectCompiler
from mediastudio.engines.mlt.project_engine import MltProjectEngine


def _project_with_copy(phase12_project: Project, tmp_path: Path) -> Project:
    """The demo with its first asset replaced by a private copy in tmp_path."""
    project = copy.deepcopy(phase12_project)
    asset = project.media_assets[0]
    copy_path = tmp_path / "private_copy.mp4"
    shutil.copyfile(asset.path, copy_path)
    project.media_assets[0] = replace(asset, path=str(copy_path))
    return project


def test_pool_reuses_shared_decoders_across_compiles(phase12_project: Project) -> None:
    pool = DecoderPool()
    compiler = MltProjectCompiler(preview_width=320, decoder_pool=pool)
    first = compiler.compile(phase12_project)
    try:
        opened_once = pool.opens
        assert opened_once == len(pool) == 5        # five track x asset pairs in the demo
        reference = first.render(60, 320, 180).rgba
    finally:
        first.close()
    second = compiler.compile(phase12_project)
    try:
        assert pool.opens == opened_once            # nothing reopened
        assert second.render(60, 320, 180).rgba == reference   # reuse renders the same picture
    finally:
        second.close()
    pool.release_all()


def test_per_clip_decoders_carrying_filters_are_not_pooled(phase12_project: Project) -> None:
    project = copy.deepcopy(phase12_project)
    track = project.sequences[0].tracks[1]          # track_v2
    track.clips[0] = replace(track.clips[0], transform=ClipTransform(x=0.5, y=0.0, width=0.5, height=0.5))
    pool = DecoderPool()
    compiler = MltProjectCompiler(preview_width=320, decoder_pool=pool)
    first = compiler.compile(project)
    try:
        reference = first.render(90, 320, 180).rgba
    finally:
        first.close()
    pooled_after_first = len(pool)
    second = compiler.compile(project)
    try:
        assert pool.opens == pooled_after_first     # shared decoders reused
        assert pooled_after_first == 4              # the transformed clip's own decoder is outside the pool
        assert second.render(90, 320, 180).rgba == reference
    finally:
        second.close()
    pool.release_all()


def test_pool_keys_include_the_sequence_profile(phase12_project: Project) -> None:
    pool = DecoderPool()
    compiler = MltProjectCompiler(preview_width=320, decoder_pool=pool)
    session = compiler.compile(phase12_project)
    session.close()
    narrowed = replace(
        phase12_project,
        settings=replace(phase12_project.settings, width=640, height=360),
        sequences=[replace(phase12_project.sequences[0], width=640, height=360)],
    )
    session = compiler.compile(narrowed)
    try:
        assert pool.opens == 10                     # every key missed once: the profile is part of it
    finally:
        session.close()
    pool.release_all()


@pytest.mark.skipif(os.name != "nt", reason="Windows keeps an open file from being moved")
def test_pooled_decoders_hold_files_until_the_pool_releases_them(phase12_project: Project, tmp_path: Path) -> None:
    project = _project_with_copy(phase12_project, tmp_path)
    copy_path = Path(project.media_assets[0].path)
    pool = DecoderPool()
    session = MltProjectCompiler(preview_width=320, decoder_pool=pool).compile(project)
    session.render(0)                               # a decoder holds its file from the first frame read
    session.close()
    with pytest.raises(PermissionError):            # still held: the decoder survived the close
        os.replace(copy_path, tmp_path / "moved.mp4")
    pool.release_all()
    os.replace(copy_path, tmp_path / "moved.mp4")   # released
    os.replace(tmp_path / "moved.mp4", copy_path)


@pytest.mark.skipif(os.name != "nt", reason="Windows keeps an open file from being moved")
def test_engine_releases_pooled_decoders_when_it_closes(phase12_project: Project, tmp_path: Path) -> None:
    project = _project_with_copy(phase12_project, tmp_path)
    copy_path = Path(project.media_assets[0].path)
    engine = MltProjectEngine(preview_width=320, sequence_id="seq_p12")
    try:
        engine.start(project)
        deadline = time.monotonic() + 15
        while not engine.worker_alive and time.monotonic() < deadline:
            time.sleep(0.05)
        assert engine.worker_alive
    finally:
        engine.close()
    assert not engine.worker_alive
    os.replace(copy_path, tmp_path / "moved.mp4")
    os.replace(tmp_path / "moved.mp4", copy_path)


def test_the_pool_lets_decoders_open_side_by_side() -> None:
    # The compiler opens several decoders at once through the pool, so the pool's
    # bookkeeping must not turn that back into one at a time.
    pool = DecoderPool()
    both_opening = threading.Barrier(2, timeout=10.0)
    handed_out: queue.Queue = queue.Queue()

    def opener():
        both_opening.wait()            # returns only once another thread is opening too
        return object()

    def ask(key: str) -> None:
        try:
            handed_out.put(pool.acquire((key,), opener, None))
        except BaseException as exc:   # tell the test, not the thread's stderr
            handed_out.put(exc)

    threads = [threading.Thread(target=ask, args=(key,)) for key in ("a", "b")]
    for thread in threads:
        thread.start()
    decoders = [handed_out.get(timeout=30.0) for _ in threads]
    for thread in threads:
        thread.join(timeout=30.0)
    assert not any(isinstance(item, BaseException) for item in decoders), decoders
    assert decoders[0] is not decoders[1] and len(pool) == pool.opens == 2


def test_two_threads_after_one_key_get_one_decoder_and_the_loser_is_dropped() -> None:
    # Same key asked for from both threads while neither is in the pool yet: one
    # decoder is kept, and the other never outlives the call that opened it.
    pool = DecoderPool()
    both_opening = threading.Barrier(2, timeout=10.0)
    made: list[weakref.ref] = []

    class Decoder:
        pass

    def opener():
        both_opening.wait()
        decoder = Decoder()
        made.append(weakref.ref(decoder))
        return decoder

    handed_out: queue.Queue = queue.Queue()
    threads = [threading.Thread(target=lambda: handed_out.put(pool.acquire(("same",), opener, None))) for _ in range(2)]
    gc.disable()                      # the loser has to go by reference count, not when the collector runs
    try:
        for thread in threads:
            thread.start()
        decoders = [handed_out.get(timeout=30.0) for _ in threads]
        for thread in threads:
            thread.join(timeout=30.0)
        assert decoders[0] is decoders[1]            # one decoder for one key
        assert len(made) == 2 and pool.opens == 1
        assert sum(ref() is not None for ref in made) == 1
    finally:
        gc.enable()
    pool.release_all()
    del decoders                        # the list above is the last reference to the winner
    assert not any(ref() is not None for ref in made)
