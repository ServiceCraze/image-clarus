"""B4 actor contract tests using real coordination and resumable protocol steps."""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from image_clarus import batch_execution
from image_clarus.artifacts import ArtifactService
from image_clarus.batch_execution import run_concurrent
from image_clarus.batch_plan import PlanningInput, build_plan
from image_clarus.results import StageResult
from image_clarus.stage_protocol import (
    ProviderResult,
    PublicationResult,
    Publish,
    Request,
    Terminal,
    WorkRequired,
)
from image_clarus.stage_registry import STAGES

WAIT = 4.0


def _config(*, limit=1, policy="continue"):
    return {
        "state": {"directory": None, "accumulate_categories": False},
        "pipeline": {"missing_prerequisite": "fail", "on_stage_failure": policy},
        "stages": {
            "desc": {"regenerate": False, "max_concurrent_requests": limit},
            "json": {"regenerate": False, "max_concurrent_requests": limit},
            "xmp": {"regenerate": False, "max_concurrent_requests": limit},
        },
    }


def _images(root, names):
    images = []
    for name in names:
        image = root / name
        image.write_bytes(b"synthetic-image")
        images.append(image)
    return images


def _stage(name, inspect, resume, *, uses_llm=True, real_index=0):
    real = STAGES[real_index]
    return SimpleNamespace(
        name=name,
        uses_llm=uses_llm,
        skip_if_valid_output_exists=real.skip_if_valid_output_exists,
        predicted_output_exists=real.predicted_output_exists,
        inspect=inspect,
        start_or_resume=resume,
    )


def _plan(images, config, stages, selected=None):
    selected = tuple(stage.name for stage in stages) if selected is None else selected
    return build_plan(
        [
            PlanningInput(str(image), (str(image), str(image.parent.resolve()), "file"))
            for image in images
        ],
        config,
        selected=selected,
        stages=stages,
    )


def _services(artifacts=None):
    return SimpleNamespace(
        artifacts=artifacts or ArtifactService(),
        provider_factory=lambda *_args: pytest.fail("unexpected synchronous provider"),
    )


class _ControlledChild:
    """Synthetic transport child; protocol continuations and coordinator are real."""

    def __init__(self, stop=None, **_kwargs):
        self.stop = stop
        self.cleanup_complete = True

    def call(self, request):
        return self.respond(request)

    def respond(self, request):  # overridden by scenario
        return ProviderResult(request.request_id, content="ok")

    def terminate(self):
        return None


def _resumable(name, publication_log, *, request_entered=None):
    """Create a genuine WorkRequired -> Request -> Publish -> Terminal stage."""

    def inspect(image, _config, _services, **_kwargs):
        return WorkRequired(name, image, SimpleNamespace(image=image))

    def resume(context, result):
        image = context.image
        if result is None:
            request_id = (str(image), name, 0, f"{image.name}-{name}")
            if request_entered is not None:
                request_entered.setdefault(image.name, threading.Event()).set()
            return Request(
                request_id,
                "synthetic",
                {
                    "provider": {
                        "base_url": "http://127.0.0.1:9/v1",
                        "timeout_seconds": 5,
                    },
                    "model": {"provider": "local", "model_id": "synthetic"},
                    "arguments": {"prompt": "synthetic", "image_bytes": b"x"},
                },
                context,
            )
        if isinstance(result, ProviderResult):
            if result.error_category:
                return Terminal(
                    StageResult(name, "failed", error_category=result.error_category)
                )
            output = Path(f"{image}.{name}.txt")
            context.output = output
            context.validation_category = "invalid_artifact"
            return Publish(
                f"{image.name}:{name}",
                f"{image.name}:{name}:{result.content}".encode(),
                lambda _data: True,
                context,
            )
        assert isinstance(result, PublicationResult)
        publication_log.append((name, image.name, threading.current_thread().name))
        return Terminal(StageResult(name, "completed"))

    return inspect, resume


def _run_bounded(plan, config, services, cwd, *, timeout=WAIT):
    outcome = {}
    worker = threading.Thread(
        target=lambda: outcome.setdefault(
            "result", run_concurrent(plan, config, services, cwd=cwd)
        ),
        name="test-coordinator-caller",
        daemon=True,
    )
    worker.start()
    return worker, outcome


@pytest.mark.parametrize("limit", [2, 3])
def test_same_stage_requests_overlap_at_configured_limit_and_stage_code_stays_serial(
    tmp_path, monkeypatch, limit
):
    images = _images(tmp_path, [f"image-{n}.jpg" for n in range(limit)])
    entered = {image.name: threading.Event() for image in images}
    release = threading.Event()
    lock = threading.Lock()
    active = 0
    peak = 0
    stage_active = 0
    stage_peak = 0
    publications = []
    inspect_threads = set()

    class Transport(_ControlledChild):
        def call(self, request):
            nonlocal active, peak
            name = Path(request.request_id[0]).name
            with lock:
                active += 1
                peak = max(peak, active)
                entered[name].set()
            try:
                release.wait(WAIT)
                return ProviderResult(request.request_id, content=name)
            finally:
                with lock:
                    active -= 1

    def inspect(image, config, services, **kwargs):
        nonlocal stage_active, stage_peak
        with lock:
            stage_active += 1
            stage_peak = max(stage_peak, stage_active)
            inspect_threads.add(threading.current_thread().name)
        try:
            return base_inspect(image, config, services, **kwargs)
        finally:
            with lock:
                stage_active -= 1

    base_inspect, resume = _resumable("desc", publications)
    stage = _stage("desc", inspect, resume)
    config = _config(limit=limit)
    plan = _plan(images, config, (stage,))
    monkeypatch.setattr(batch_execution, "ChildProvider", Transport)
    worker, result = _run_bounded(plan, config, _services(), tmp_path / "cwd")
    try:
        rendezvous = all(event.wait(WAIT) for event in entered.values())
        assert rendezvous, (
            f"only {sum(e.is_set() for e in entered.values())}/{limit} requests entered"
        )
        assert peak == limit
    finally:
        release.set()
        worker.join(WAIT + 2)
    assert not worker.is_alive(), (
        "coordinator did not cleanly finish after releasing transports"
    )
    assert result["result"].exit_code == 0
    assert stage_peak == 1
    assert inspect_threads == {"image-clarus-stage-desc"}
    assert len(publications) == len(images)
    assert all(
        thread_name == "image-clarus-stage-desc" for _, _, thread_name in publications
    )
    assert len({(name, image) for name, image, _ in publications}) == limit


def test_completed_b_is_published_before_held_a_and_identity_is_preserved(
    tmp_path, monkeypatch
):
    a, b = _images(tmp_path, ["A.jpg", "B.jpg"])
    a_entered, b_entered = threading.Event(), threading.Event()
    release_a = threading.Event()
    b_published = threading.Event()
    publications = []

    class OrderedTransport(_ControlledChild):
        def call(self, request):
            name = Path(request.request_id[0]).name
            (a_entered if name == a.name else b_entered).set()
            if name == a.name:
                release_a.wait(WAIT)
            return ProviderResult(request.request_id, content=name)

    class RecordingArtifacts(ArtifactService):
        def write(self, destination, data, validator, **kwargs):
            result = super().write(destination, data, validator, **kwargs)
            if b.name in data.decode():
                b_published.set()
            return result

    publications = []
    inspect, resume = _resumable("desc", publications)
    stage = _stage("desc", inspect, resume)
    config = _config(limit=2)
    plan = _plan([a, b], config, (stage,))
    monkeypatch.setattr(batch_execution, "ChildProvider", OrderedTransport)
    worker, result = _run_bounded(
        plan, config, _services(RecordingArtifacts()), tmp_path / "cwd"
    )
    try:
        assert a_entered.wait(WAIT)
        assert b_entered.wait(WAIT), (
            "B was not dispatched while A's real continuation was pending"
        )
        assert b_published.wait(WAIT), (
            "B's response was not accepted/published before A"
        )
        assert not release_a.is_set()
        assert not Path(f"{a}.desc.txt").exists()
        assert Path(f"{b}.desc.txt").read_bytes() == b"B.jpg:desc:B.jpg"
    finally:
        release_a.set()
        worker.join(WAIT + 2)
    assert not worker.is_alive()
    assert result["result"].exit_code == 0
    assert [image for _, image, _ in publications] == ["B.jpg", "A.jpg"]
    assert Path(f"{a}.desc.txt").read_bytes() == b"A.jpg:desc:A.jpg"


def test_default_one_holds_second_request_until_first_transport_is_clean(
    tmp_path, monkeypatch
):
    a, b = _images(tmp_path, ["first.jpg", "second.jpg"])
    first_entered, second_entered, release_first = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    publications = []

    class SingleSlotTransport(_ControlledChild):
        def call(self, request):
            name = Path(request.request_id[0]).name
            if name == a.name:
                first_entered.set()
                release_first.wait(WAIT)
            else:
                second_entered.set()
            return ProviderResult(request.request_id, content=name)

    inspect, resume = _resumable("desc", publications)
    stage = _stage("desc", inspect, resume)
    config = _config()  # omitted leaf is the A1/B1 default
    config["stages"]["desc"].pop("max_concurrent_requests")
    plan = _plan([a, b], config, (stage,))
    monkeypatch.setattr(batch_execution, "ChildProvider", SingleSlotTransport)
    worker, result = _run_bounded(plan, config, _services(), tmp_path / "cwd")
    try:
        assert first_entered.wait(WAIT)
        assert not second_entered.wait(0.25), (
            "default-one dispatched a second outstanding request"
        )
    finally:
        release_first.set()
        worker.join(WAIT + 2)
    assert not worker.is_alive()
    assert result["result"].exit_code == 0
    assert second_entered.is_set()
    assert len(publications) == 2


def test_independent_stages_use_independent_capacity_and_non_llm_ignores_limit(
    tmp_path, monkeypatch
):
    first, second = _images(tmp_path, ["desc.jpg", "json.jpg"])
    desc_entered, json_entered = threading.Event(), threading.Event()
    release = threading.Event()
    publications = []
    stage_threads = {"desc": set(), "json": set(), "xmp": set()}
    lock = threading.Lock()

    class IndependentTransport(_ControlledChild):
        def call(self, request):
            event = desc_entered if request.request_id[1] == "desc" else json_entered
            event.set()
            release.wait(WAIT)
            return ProviderResult(
                request.request_id, content=Path(request.request_id[0]).name
            )

    def make_stage(name, real_index, target_image):
        def inspect(image, *_args, **_kwargs):
            with lock:
                stage_threads[name].add(threading.current_thread().name)
            if Path(image).name == target_image:
                return WorkRequired(name, image, SimpleNamespace(image=image))
            return Terminal(StageResult(name, "completed", reason_code="unneeded"))

        _inspect_base, resume = _resumable(name, publications)
        # This continuation is used for the selected target only.
        return _stage(name, inspect, resume, real_index=real_index)

    desc = make_stage("desc", 0, first.name)
    json_stage = make_stage("json", 1, second.name)

    def xmp_inspect(image, *_args, **_kwargs):
        with lock:
            stage_threads["xmp"].add(threading.current_thread().name)
        return Terminal(StageResult("xmp", "completed"))

    xmp = _stage("xmp", xmp_inspect, lambda *_args: None, uses_llm=False, real_index=2)
    config = _config(limit=1)
    config["stages"]["desc"]["max_concurrent_requests"] = 1
    config["stages"]["json"]["max_concurrent_requests"] = 1
    config["stages"]["xmp"]["max_concurrent_requests"] = 99
    stages = (desc, json_stage, xmp)
    plan = _plan([first, second], config, stages, selected=("desc", "json", "xmp"))
    monkeypatch.setattr(batch_execution, "ChildProvider", IndependentTransport)
    worker, result = _run_bounded(plan, config, _services(), tmp_path / "cwd")
    try:
        assert desc_entered.wait(WAIT)
        assert json_entered.wait(WAIT), (
            "one pending stage blocked independent-stage admission"
        )
    finally:
        release.set()
        worker.join(WAIT + 2)
    assert not worker.is_alive()
    assert result["result"].exit_code == 0
    assert stage_threads["desc"] == {"image-clarus-stage-desc"}
    assert stage_threads["json"] == {"image-clarus-stage-json"}
    assert stage_threads["xmp"] == {"image-clarus-stage-xmp"}
    assert all(
        outcome.disposition == "completed"
        for image in result["result"].images
        for outcome in image.stages
    )


def test_confirmation_is_serviced_while_capacity_is_full_and_not_reinspected(
    tmp_path, monkeypatch
):
    held, bypass = _images(tmp_path, ["held.jpg", "confirmed.jpg"])
    Path(f"{bypass}.desc.txt").write_text("existing description", encoding="utf-8")
    request_entered, confirmed, release = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    inspected = []
    publications = []

    class HeldTransport(_ControlledChild):
        def call(self, request):
            request_entered.set()
            release.wait(WAIT)
            return ProviderResult(request.request_id, content="held")

    base_inspect, resume = _resumable("desc", publications)

    def inspect(image, config, services, **kwargs):
        inspected.append(Path(image).name)
        if Path(image).name == bypass.name:
            confirmed.set()
            return Terminal(
                StageResult("desc", "completed", reason_code="output_exists")
            )
        return base_inspect(image, config, services, **kwargs)

    stage = _stage("desc", inspect, resume)
    config = _config(limit=1)
    plan = _plan([held, bypass], config, (stage,))
    assert plan.rows[1][3] & 1, "fixture must be planner-predicted as a bypass"
    monkeypatch.setattr(batch_execution, "ChildProvider", HeldTransport)
    worker, result = _run_bounded(plan, config, _services(), tmp_path / "cwd")
    try:
        assert request_entered.wait(WAIT)
        assert confirmed.wait(WAIT), (
            "confirmation did not run while the request slot was full"
        )
        assert not release.is_set()
        assert inspected.count(bypass.name) == 1
        assert Path(f"{bypass}.desc.txt").read_bytes() == b"existing description"
    finally:
        release.set()
        worker.join(WAIT + 2)
    assert not worker.is_alive()
    assert result["result"].exit_code == 0
    assert inspected.count(bypass.name) == 1


def test_actor_failure_with_multiple_pending_closes_admission_and_finalizes_services_once(
    tmp_path, monkeypatch
):
    images = _images(tmp_path, ["pending-a.jpg", "pending-b.jpg", "crash.jpg"])
    entered = {image.name: threading.Event() for image in images[:2]}
    release = threading.Event()

    class HeldTransport(_ControlledChild):
        def call(self, request):
            name = Path(request.request_id[0]).name
            if name in entered:
                entered[name].set()
                release.wait(WAIT)
                return ProviderResult(request.request_id, content=name)
            return ProviderResult(request.request_id, content="ok")

    def inspect(image, *_args, **_kwargs):
        if Path(image).name == "crash.jpg":
            raise RuntimeError("synthetic actor failure")
        return WorkRequired("desc", image, SimpleNamespace(image=image))

    def resume(context, result):
        if result is None:
            return Request(
                (str(context.image), "desc", 0, context.image.name),
                "synthetic",
                {
                    "provider": {
                        "base_url": "http://127.0.0.1:9/v1",
                        "timeout_seconds": 5,
                    },
                    "model": {"provider": "local", "model_id": "synthetic"},
                    "arguments": {},
                },
                context,
            )
        return Terminal(StageResult("desc", "completed"))

    stage = _stage("desc", inspect, resume)
    config = _config(limit=2)
    plan = _plan(images, config, (stage,))
    monkeypatch.setattr(batch_execution, "ChildProvider", HeldTransport)
    events = []
    results = []
    services = _services()
    worker = threading.Thread(
        target=lambda: results.append(
            run_concurrent(
                plan, config, services, cwd=tmp_path / "cwd", on_event=events.append
            )
        ),
        name="test-abort",
        daemon=True,
    )
    worker.start()
    try:
        assert all(event.wait(WAIT) for event in entered.values()), (
            "did not own two pending requests before actor failure"
        )
    finally:
        release.set()
        worker.join(WAIT + 3)
    assert not worker.is_alive(), "fatal actor failure stranded pending requests"
    result = results[0]
    assert result.aborted and result.exit_code != 0
    assert len(result.images) == len(images)
    assert {image.image_path for image in result.images} == {
        str(image) for image in images
    }
    assert sum(
        event.kind == "image_finalized" for event in events if hasattr(event, "kind")
    ) == len(images)
    assert all(not Path(f"{image}.desc.txt").exists() for image in images)


def test_non_llm_stage_does_not_create_provider_transport_even_with_large_limit(
    tmp_path, monkeypatch
):
    image = _images(tmp_path, ["only.jpg"])[0]
    called = []

    def inspect(path, *_args, **_kwargs):
        called.append(threading.current_thread().name)
        return Terminal(StageResult("xmp", "completed"))

    stage = _stage("xmp", inspect, lambda *_args: None, uses_llm=False, real_index=2)
    config = _config(limit=17)
    plan = _plan([image], config, (stage,))

    def forbidden(*_args, **_kwargs):
        pytest.fail("non-LLM stage attempted to create a provider transport")

    monkeypatch.setattr(batch_execution, "ChildProvider", forbidden)
    result = run_concurrent(plan, config, _services(), cwd=tmp_path / "cwd")
    assert result.exit_code == 0
    assert called == ["image-clarus-stage-xmp"]


def test_known_excluded_predicted_work_skips_without_inspection_or_events(
    tmp_path, monkeypatch
):
    admitted, excluded = _images(tmp_path, ["admitted.jpg", "excluded.jpg"])
    inspected = []
    publications = []
    base_inspect, resume = _resumable("desc", publications)

    def inspect(image, config, services, *, inference_allowed):
        inspected.append((Path(image).name, inference_allowed))
        return base_inspect(
            image, config, services, inference_allowed=inference_allowed
        )

    stage = _stage("desc", inspect, resume)
    config = _config(limit=1)
    plan = build_plan(
        [
            PlanningInput(str(image), (str(image), str(tmp_path.resolve()), "file"))
            for image in (admitted, excluded)
        ],
        config,
        limit=1,
        selected=("desc",),
        stages=(stage,),
    )
    assert plan.rows[1][4].value == "KNOWN_EXCLUDED"

    transport_requests = []
    events = []

    class AdmittedTransport(_ControlledChild):
        def call(self, request):
            transport_requests.append(request.request_id)
            return super().call(request)

    monkeypatch.setattr(batch_execution, "ChildProvider", AdmittedTransport)
    result = run_concurrent(
        plan, config, _services(), cwd=tmp_path / "cwd", on_event=events.append
    )
    assert result.exit_code == 0
    assert inspected == [("admitted.jpg", True)]
    assert [
        event.image_id
        for event in events
        if event.kind == "stage_evaluated" and event.stage == "desc"
    ] == [0]
    assert len(transport_requests) == 1
    assert Path(transport_requests[0][0]).name == "admitted.jpg"
    assert result.images[1].stages[0].disposition == "skipped"
    assert result.images[1].stages[0].reason_code == "budget_excluded"


def test_known_excluded_predicted_existing_is_inspected_without_inference(
    tmp_path, monkeypatch
):
    admitted, excluded = _images(tmp_path, ["admitted.jpg", "excluded.jpg"])
    existing_output = Path(f"{excluded}.desc.txt")
    existing_output.write_text("persisted description", encoding="utf-8")
    inspected = []
    publications = []
    base_desc_inspect, desc_resume = _resumable("desc", publications)

    def desc_inspect(image, config, services, *, inference_allowed):
        inspected.append(("desc", Path(image).name, inference_allowed))
        if Path(image) == excluded:
            return Terminal(StageResult("desc", "skipped", reason_code="output_exists"))
        return base_desc_inspect(
            image, config, services, inference_allowed=inference_allowed
        )

    def json_inspect(image, _config, _services, *, inference_allowed):
        inspected.append(("json", Path(image).name, inference_allowed))
        if not inference_allowed:
            pytest.fail("known-excluded predicted work reached inspection")
        return Terminal(StageResult("json", "completed"))

    desc = _stage("desc", desc_inspect, desc_resume, real_index=0)
    json_stage = _stage("json", json_inspect, lambda *_args: None, real_index=1)
    config = _config(limit=1)
    stages = (desc, json_stage)
    plan = build_plan(
        [
            PlanningInput(str(image), (str(image), str(tmp_path.resolve()), "file"))
            for image in (admitted, excluded)
        ],
        config,
        limit=1,
        selected=("desc", "json"),
        stages=stages,
    )
    assert plan.rows[1][4].value == "KNOWN_EXCLUDED"
    assert plan.rows[1][3] & 1, "existing description must be predicted"
    assert plan.rows[1][2] & 2, "missing JSON output must be predicted work"

    events = []
    monkeypatch.setattr(batch_execution, "ChildProvider", _ControlledChild)
    result = run_concurrent(
        plan, config, _services(), cwd=tmp_path / "cwd", on_event=events.append
    )
    assert result.exit_code == 0
    assert ("desc", "excluded.jpg", False) in inspected
    assert not any(
        stage_name == "json" and image_name == excluded.name
        for stage_name, image_name, _ in inspected
    )
    assert [
        (event.image_id, event.stage)
        for event in events
        if event.kind == "stage_evaluated"
    ].count((1, "desc")) == 1
    assert (1, "json") not in [
        (event.image_id, event.stage)
        for event in events
        if event.kind == "stage_evaluated"
    ]
    excluded_results = {outcome.stage: outcome for outcome in result.images[1].stages}
    assert excluded_results["desc"].disposition == "skipped"
    assert excluded_results["desc"].reason_code == "output_exists"
    assert excluded_results["json"].disposition == "skipped"
    assert excluded_results["json"].reason_code == "budget_excluded"
    assert existing_output.read_text(encoding="utf-8") == "persisted description"


def test_admitted_protected_write_drains_after_another_actor_aborts(
    tmp_path, monkeypatch
):
    held, failing = _images(tmp_path, ["held.jpg", "failure.jpg"])
    write_entered, release_write = threading.Event(), threading.Event()
    publication_events = []
    published_paths = []
    base_inspect, resume = _resumable("desc", publication_events)

    def desc_inspect(image, *_args, **_kwargs):
        if Path(image) == held:
            return base_inspect(image, *_args, **_kwargs)
        return Terminal(StageResult("desc", "completed"))

    desc = _stage("desc", desc_inspect, resume)

    def json_inspect(image, *_args, **_kwargs):
        if Path(image) == failing:
            assert write_entered.wait(WAIT), "failure stage ran before protected write"
            return Terminal(
                StageResult("json", "failed", error_category="invalid_artifact")
            )
        return Terminal(StageResult("json", "completed"))

    json_stage = _stage("json", json_inspect, lambda *_args: None, real_index=1)

    class HeldWriteArtifacts(ArtifactService):
        def write(self, destination, data, validator, **kwargs):
            if held.name in data.decode():
                write_entered.set()
                assert release_write.wait(WAIT)
            result = super().write(destination, data, validator, **kwargs)
            published_paths.append(Path(destination))
            return result

    config = _config(limit=1, policy="abort")
    plan = _plan((held, failing), config, (desc, json_stage))
    monkeypatch.setattr(batch_execution, "ChildProvider", _ControlledChild)
    services = _services(HeldWriteArtifacts())
    worker, result = _run_bounded(plan, config, services, tmp_path / "cwd")
    try:
        assert write_entered.wait(WAIT), "protected write was not admitted"
        assert worker.is_alive(), "coordinator returned before admitted write drained"
        assert not (tmp_path / "held.jpg.desc.txt").exists()
    finally:
        release_write.set()
        worker.join(WAIT + 2)
    assert not worker.is_alive()
    assert result["result"].aborted
    assert result["result"].exit_code != 0
    assert Path(f"{held}.desc.txt").exists()
    assert published_paths == [Path(f"{held}.desc.txt")]
    assert publication_events == [("desc", "held.jpg", "image-clarus-stage-desc")]


def test_handled_stop_signal_settles_multiple_real_pending_requests(
    tmp_path, monkeypatch
):
    images = _images(tmp_path, ["signal-a.jpg", "signal-b.jpg", "queued.jpg"])
    entered = {image.name: threading.Event() for image in images[:2]}
    release = threading.Event()
    stop = SimpleNamespace(signum=None)
    publications = []
    events = []
    results = []

    class HeldTransport(_ControlledChild):
        def call(self, request):
            entered[Path(request.request_id[0]).name].set()
            release.wait(WAIT)
            return ProviderResult(request.request_id, content="late-success")

    inspect, resume = _resumable("desc", publications)
    stage = _stage("desc", inspect, resume)
    config = _config(limit=2)
    plan = _plan(images, config, (stage,))
    monkeypatch.setattr(batch_execution, "ChildProvider", HeldTransport)
    worker = threading.Thread(
        target=lambda: results.append(
            run_concurrent(
                plan,
                config,
                _services(),
                cwd=tmp_path / "cwd",
                stop=stop,
                on_event=events.append,
            )
        ),
        name="test-handled-stop",
        daemon=True,
    )
    worker.start()
    try:
        assert all(event.wait(WAIT) for event in entered.values()), (
            "the coordinator did not own two outstanding requests before stop"
        )
        stop.signum = 15  # handled stop token; no OS signal is sent to the test
    finally:
        release.set()
        worker.join(WAIT + 3)
    assert not worker.is_alive(), "handled stop stranded pending provider work"
    result = results[0]
    assert result.interrupted_by == 15
    assert len(result.images) == len(images)
    assert sum(event.kind == "stop" for event in events if hasattr(event, "kind")) == 1
    by_name = {Path(image.image_path).name: image for image in result.images}
    assert all(
        outcome.disposition == "interrupted"
        for name in entered
        for outcome in by_name[name].stages
    )
    assert by_name[images[2].name].stages[0].disposition == "interrupted"
    assert publications == []
    assert all(not Path(f"{image}.desc.txt").exists() for image in images)


@pytest.mark.parametrize(
    ("policy", "expect_later_for_failure", "expect_third", "aborted"),
    [
        ("continue", True, True, False),
        ("stop", False, True, False),
        ("abort", False, False, True),
    ],
)
def test_provider_failure_is_request_local_under_each_pipeline_policy(
    tmp_path, monkeypatch, policy, expect_later_for_failure, expect_third, aborted
):
    failed, peer, third = _images(
        tmp_path, ["request-fails.jpg", "request-peer.jpg", "queued-after.jpg"]
    )
    entered = {failed.name: threading.Event(), peer.name: threading.Event()}
    allow_failure = threading.Event()
    failure_terminal = threading.Event()
    release_peer = threading.Event()
    desc_calls = []
    json_calls = []
    publications = []

    class MixedTransport(_ControlledChild):
        def call(self, request):
            name = Path(request.request_id[0]).name
            if name in entered:
                entered[name].set()
            if name == peer.name:
                release_peer.wait(WAIT)
                return ProviderResult(request.request_id, content="peer-ok")
            if name == failed.name:
                assert allow_failure.wait(WAIT)
                return ProviderResult(
                    request.request_id, error_category="provider_unavailable"
                )
            return ProviderResult(request.request_id, content="third-ok")

    desc_inspect_base, desc_resume = _resumable("desc", publications)

    def desc_inspect(image, config, services, **kwargs):
        desc_calls.append(Path(image).name)
        return desc_inspect_base(image, config, services, **kwargs)

    def json_inspect(image, *_args, **_kwargs):
        json_calls.append(Path(image).name)
        return Terminal(StageResult("json", "completed"))

    desc = _stage("desc", desc_inspect, desc_resume)
    json_stage = _stage("json", json_inspect, lambda *_args: None, real_index=1)
    config = _config(limit=2, policy=policy)
    plan = _plan((failed, peer, third), config, (desc, json_stage))
    monkeypatch.setattr(batch_execution, "ChildProvider", MixedTransport)

    def on_event(event):
        if (
            getattr(event, "kind", None) == "stage_terminal"
            and event.image_id == 0
            and event.disposition == "failed"
        ):
            failure_terminal.set()

    results = []
    worker = threading.Thread(
        target=lambda: results.append(
            run_concurrent(
                plan, config, _services(), cwd=tmp_path / "cwd", on_event=on_event
            )
        ),
        daemon=True,
    )
    worker.start()
    try:
        assert all(event.wait(WAIT) for event in entered.values()), (
            "failure and independent peer did not become simultaneously pending"
        )
        allow_failure.set()
        assert failure_terminal.wait(WAIT), "failed request was not handled locally"
    finally:
        allow_failure.set()
        release_peer.set()
        worker.join(WAIT + 3)
    assert not worker.is_alive(), "policy handling stranded an outstanding request"
    result = results[0]
    assert result.aborted is aborted
    by_name = {Path(image.image_path).name: image for image in result.images}
    failed_outcomes = {
        outcome.stage: outcome for outcome in by_name[failed.name].stages
    }
    assert failed_outcomes["desc"].disposition == "failed"
    if expect_later_for_failure:
        assert failed_outcomes["json"].disposition == "completed"
    else:
        assert failed_outcomes["json"].disposition == "not_attempted"
        assert failed_outcomes["json"].reason_code == "stage_not_run_after_failure"
    peer_disposition = by_name[peer.name].stages[0].disposition
    if policy == "abort":
        # This peer has already entered provider I/O (see `entered` above), so
        # it is active rather than queued when abort closes dispatch. The actor
        # settles its own in-flight stage as interrupted; only queued work is
        # coordinator-settled as not_attempted/batch_aborted.
        assert peer_disposition == "interrupted"
        assert by_name[peer.name].stages[0].reason_code == "interrupted"
        assert by_name[peer.name].stages[1].disposition == "not_attempted"
        assert by_name[peer.name].stages[1].reason_code == "batch_aborted"
    else:
        assert peer_disposition == "completed"
    if expect_third:
        assert by_name[third.name].stages[0].disposition == "completed"
        assert third.name in desc_calls
    else:
        # Abort can race with the next FIFO dequeue: if the actor has already
        # taken this image, its active stage is actor-settled as interrupted.
        # The queued case remains covered by the peer's later-stage assertion.
        assert by_name[third.name].stages[0].disposition == "interrupted"
        assert by_name[third.name].stages[0].reason_code == "interrupted"
        assert third.name in desc_calls


def test_retry_is_admitted_into_freed_slot_while_another_request_stays_pending(
    tmp_path, monkeypatch
):
    retrying, held = _images(tmp_path, ["retrying.jpg", "still-held.jpg"])
    first_attempt_returned = threading.Event()
    retry_entered = threading.Event()
    held_entered = threading.Event()
    release_held = threading.Event()
    attempts = []
    publications = []

    class RetryTransport(_ControlledChild):
        def call(self, request):
            image_name = Path(request.request_id[0]).name
            attempt = request.request_id[2]
            attempts.append((image_name, attempt))
            if image_name == retrying.name and attempt == 0:
                first_attempt_returned.set()
                return ProviderResult(request.request_id, content="retry-me")
            if image_name == retrying.name:
                retry_entered.set()
                return ProviderResult(request.request_id, content="retry-ok")
            held_entered.set()
            release_held.wait(WAIT)
            return ProviderResult(request.request_id, content="held-ok")

    def inspect(image, _config, _services, **_kwargs):
        return WorkRequired("desc", image, SimpleNamespace(image=image))

    def resume(context, result):
        image = Path(context.image)
        if result is None:
            attempt = 0
        else:
            attempt = 1 if image == retrying and result.content == "retry-me" else 2
        if attempt < 2:
            request_id = (str(image), "desc", attempt, f"{image.name}-{attempt}")
            return Request(
                request_id,
                "synthetic",
                {
                    "provider": {
                        "base_url": "http://127.0.0.1:9/v1",
                        "timeout_seconds": 5,
                    },
                    "model": {"provider": "local", "model_id": "synthetic"},
                    "arguments": {},
                },
                context,
            )
        publications.append(image.name)
        return Terminal(StageResult("desc", "completed"))

    stage = _stage("desc", inspect, resume)
    config = _config(limit=2)
    plan = _plan((retrying, held), config, (stage,))
    monkeypatch.setattr(batch_execution, "ChildProvider", RetryTransport)
    worker, holder = _run_bounded(plan, config, _services(), tmp_path / "cwd")
    try:
        assert held_entered.wait(WAIT), "second slot was not occupied by held request"
        assert first_attempt_returned.wait(WAIT), "initial attempt did not return"
        assert retry_entered.wait(WAIT), (
            "validation retry failed to use the slot freed by its cleaned attempt"
        )
        assert not release_held.is_set()
    finally:
        release_held.set()
        worker.join(WAIT + 3)
    assert not worker.is_alive()
    assert holder["result"].exit_code == 0
    assert (retrying.name, 0) in attempts and (retrying.name, 1) in attempts
    assert (held.name, 0) in attempts
    assert publications.count(retrying.name) == 1
    assert publications.count(held.name) == 1


def test_late_mismatched_provider_result_is_rejected_without_publication(
    tmp_path, monkeypatch
):
    image = _images(tmp_path, ["stale-result.jpg"])[0]
    publications = []
    inspect, resume = _resumable("desc", publications)
    stage = _stage("desc", inspect, resume)

    class StaleTransport(_ControlledChild):
        def call(self, request):
            stale_request_id = (*request.request_id[:-1], "previous-attempt")
            return ProviderResult(stale_request_id, content="must-not-publish")

    config = _config(limit=1)
    plan = _plan((image,), config, (stage,))
    monkeypatch.setattr(batch_execution, "ChildProvider", StaleTransport)
    events = []
    result = run_concurrent(
        plan, config, _services(), cwd=tmp_path / "cwd", on_event=events.append
    )
    assert result.exit_code != 0
    assert len(result.images) == 1
    # A mismatched response faults this active driver; actor-owned cleanup marks
    # its stage interrupted, rather than treating the image as never attempted.
    assert result.images[0].stages[0].disposition == "interrupted"
    assert result.images[0].stages[0].reason_code == "interrupted"
    assert result.images[0].stages[0].result is None
    assert publications == []
    assert not Path(f"{image}.desc.txt").exists()
    assert sum(event.kind == "image_finalized" for event in events) == 1
    request_results = [
        event for event in events if event.kind == "provider_request_result"
    ]
    assert len(request_results) == 1
    assert request_results[0].request_id == "stale-result.jpg-desc"
