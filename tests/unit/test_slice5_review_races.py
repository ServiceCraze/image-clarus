"""Deterministic B4 regressions for queue-close and finalizer races."""

from __future__ import annotations

import threading
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pytest

from image_clarus import batch_execution
from image_clarus.artifacts import ArtifactService
from image_clarus.batch_execution import run_concurrent
from image_clarus.batch_plan import PlanningInput, build_plan
from image_clarus.results import StageResult
from image_clarus.stage_protocol import Terminal
from image_clarus.stage_registry import STAGES

WAIT = 3.0


def _fixture(tmp_path, names, stage):
    images = []
    for name in names:
        image = tmp_path / name
        image.write_bytes(b"synthetic")
        images.append(image)
    config = {
        "state": {"directory": None, "accumulate_categories": True},
        "pipeline": {"missing_prerequisite": "fail", "on_stage_failure": "abort"},
        "stages": {"desc": {"regenerate": False}},
    }
    plan = build_plan(
        [
            PlanningInput(str(image), (str(image), str(tmp_path.resolve()), "file"))
            for image in images
        ],
        config,
        selected=(stage.name,),
        stages=(stage,),
    )
    services = SimpleNamespace(artifacts=ArtifactService(), provider_factory=None)
    return images, config, plan, services


def _stage(inspect):
    real = STAGES[0]
    return SimpleNamespace(
        name="desc",
        uses_llm=False,
        skip_if_valid_output_exists=real.skip_if_valid_output_exists,
        predicted_output_exists=real.predicted_output_exists,
        inspect=inspect,
        start_or_resume=lambda *_args, **_kwargs: None,
    )


def test_close_winning_unlocked_queue_check_does_not_fatal_actor(tmp_path, monkeypatch):
    """Closing after availability was observed must not dequeue a drained queue."""
    ready_to_close = threading.Event()
    closed = threading.Event()
    captured = {}
    events = []

    class CloseBetweenCheckAndLock:
        def __init__(self, condition):
            self.condition = condition

        def __enter__(self):
            coordinator = captured.get("coordinator")
            if (
                coordinator is not None
                and threading.current_thread().name == "image-clarus-stage-desc"
                and ready_to_close.is_set()
                and not closed.is_set()
            ):
                closer = threading.Thread(
                    target=lambda: (
                        coordinator._close_dispatch("signal"),
                        closed.set(),
                    ),
                    name="deterministic-dispatch-close",
                )
                closer.start()
                assert closed.wait(WAIT), "dispatch close did not win the interleaving"
                closer.join(WAIT)
            self.condition.__enter__()
            return self

        def __exit__(self, *args):
            return self.condition.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self.condition, name)

    class ArmedQueue(deque):
        def __bool__(self):
            result = len(self) > 0
            if result:
                ready_to_close.set()
            return result

    original = batch_execution._ConcurrentCoordinator

    class CapturingCoordinator(original):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            captured["coordinator"] = self
            self._condition = CloseBetweenCheckAndLock(self._condition)
            self._queues["desc"] = ArmedQueue()

    monkeypatch.setattr(batch_execution, "_ConcurrentCoordinator", CapturingCoordinator)
    stage = _stage(lambda *_args, **_kwargs: Terminal(StageResult("desc", "completed")))
    _images, config, plan, services = _fixture(tmp_path, ["one.jpg"], stage)
    result = run_concurrent(
        plan, config, services, cwd=tmp_path / "cwd", on_event=events.append
    )

    coordinator = captured["coordinator"]
    assert closed.is_set(), "the close did not land in the check/dequeue window"
    assert not coordinator._actor_error, (
        "queue close was misclassified as fatal actor failure"
    )
    assert len(result.images) == 1
    assert sum(event.kind == "image_finalized" for event in events) == 1
    assert result.images[0].stages[0].disposition == "interrupted"


def test_finalizer_deadline_retains_run_and_pool_until_release(tmp_path, monkeypatch):
    """A drain timeout is not permission to outlive finalization or close its pool."""
    finalizer_entered = threading.Event()
    release_finalizer = threading.Event()
    pool_closed = threading.Event()
    calls = []
    events = []

    def held_accumulation(*_args, **_kwargs):
        finalizer_entered.set()
        assert release_finalizer.wait(WAIT), "test did not release held finalizer"
        calls.append("state")

    class TrackedPool:
        def __init__(self, **_kwargs):
            self.closed = False

        def close(self):
            self.closed = True
            pool_closed.set()

    monkeypatch.setattr(batch_execution, "accumulate_categories", held_accumulation)
    monkeypatch.setattr(batch_execution, "MemoryStoragePool", TrackedPool)

    def inspect(image, *_args, **_kwargs):
        if Path(image).name == "fail.jpg":
            return Terminal(StageResult("desc", "failed", error_category="internal"))
        return Terminal(StageResult("desc", "completed"))

    stage = _stage(inspect)
    _images, config, plan, services = _fixture(
        tmp_path, ["finalize.jpg", "fail.jpg"], stage
    )
    outcome = {}
    worker = threading.Thread(
        target=lambda: outcome.setdefault(
            "result",
            run_concurrent(
                plan,
                config,
                services,
                cwd=tmp_path / "cwd",
                drain_timeout=0.05,
                on_event=events.append,
            ),
        ),
        name="bounded-finalizer-run",
        daemon=True,
    )
    worker.start()
    try:
        assert finalizer_entered.wait(WAIT), "finalizer did not reach controlled hold"
        worker.join(0.2)
        assert worker.is_alive(), "run returned while its claimed finalizer was held"
        assert not pool_closed.is_set(), (
            "shared storage pool closed under active finalizer"
        )
        assert not any(event.kind == "image_finalized" for event in events), (
            "a late/incomplete finalizer result was emitted before finalization returned"
        )
    finally:
        release_finalizer.set()
        worker.join(WAIT + 2)
    assert not worker.is_alive(), "run did not finish after finalizer release"
    assert pool_closed.is_set()
    result = outcome["result"]
    assert result.aborted and result.exit_code != 0
    finalized = [event for event in events if event.kind == "image_finalized"]
    assert len(finalized) == len(plan.rows) == 2
    assert sorted(event.image_id for event in finalized) == [0, 1]
    assert calls == ["state", "state"]
    assert len(result.images) == 2
    assert all(Path(image.image_path).exists() for image in result.images)
    snapshot = (tuple(events), tuple(calls))
    time.sleep(0.05)
    assert (tuple(events), tuple(calls)) == snapshot, (
        "late finalizer state/event after run return"
    )


class _FatalStartFailure(BaseException):
    """A fatal exception from Thread.start must still enter shutdown fallback."""


@pytest.mark.parametrize(
    "start_error", [RuntimeError("thread start failed"), _FatalStartFailure()]
)
def test_finalizer_start_failure_falls_back_once_with_state_diagnostic(
    tmp_path, monkeypatch, start_error
):
    """The real coordinator finalizes and closes state after either start failure."""
    events = []
    closes = []
    captured = {}
    original_start = threading.Thread.start
    original_coordinator = batch_execution._ConcurrentCoordinator

    class TrackedState:
        def __init__(self):
            self.diagnostics = []

        def close(self):
            closes.append("closed")

    def select_state(*_args, **_kwargs):
        return TrackedState()

    def fail_finalizer_start(thread):
        if thread.name.startswith("image-clarus-finalize-"):
            raise start_error
        return original_start(thread)

    class CapturingCoordinator(original_coordinator):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            captured["coordinator"] = self

    monkeypatch.setattr(threading.Thread, "start", fail_finalizer_start)
    monkeypatch.setattr(batch_execution, "_ConcurrentCoordinator", CapturingCoordinator)
    monkeypatch.setattr(batch_execution.StateService, "select", select_state)

    def fail_accumulation(*_args, **_kwargs):
        raise RuntimeError("optional state accumulation failed")

    monkeypatch.setattr(batch_execution, "accumulate_categories", fail_accumulation)
    stage = _stage(lambda *_args, **_kwargs: Terminal(StageResult("desc", "completed")))
    _images, config, plan, services = _fixture(tmp_path, ["one.jpg"], stage)

    result = run_concurrent(
        plan, config, services, cwd=tmp_path / "cwd", on_event=events.append
    )

    coordinator = captured["coordinator"]
    finalization_events = [event for event in events if event.kind == "image_finalized"]
    diagnostics = [event for event in events if event.kind == "state_diagnostic"]
    assert len(result.images) == len(plan.rows) == 1
    assert result.images[0].stages[0].disposition == "completed"
    assert result.images[0].state_outcome == "diagnostic"
    assert result.images[0].state_diagnostics == ("finalization",)
    assert len(finalization_events) == 1
    assert finalization_events[0].image_id == 0
    assert len(diagnostics) == 1
    assert diagnostics[0].error_category == diagnostics[0].reason_code == "finalization"
    assert len({event.sequence for event in events}) == len(events)
    assert closes == ["closed"]
    assert coordinator._finalized.keys() == {0}
    assert not coordinator._finalizing
    assert not coordinator._finalization_fallback
    assert not coordinator._finalizer_threads
    assert coordinator._actor_error and result.aborted
