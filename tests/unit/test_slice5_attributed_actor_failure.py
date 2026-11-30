"""Actor accounting for stage-owned continuation failures."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from image_clarus.batch_execution import run_concurrent
from image_clarus.batch_plan import PlanningInput, build_plan
from image_clarus.results import StageResult
from image_clarus.stage_protocol import ProviderResult, Request, Terminal, WorkRequired
from image_clarus.stage_registry import STAGES


class _ImmediateChild:
    """A controlled transport at the real actor request/response boundary."""

    def __init__(self, *_args, **_kwargs):
        self.cleanup_complete = True

    def call(self, request):
        return ProviderResult(request.request_id, content="accepted response")

    def terminate(self):
        return None


@pytest.mark.parametrize("policy", ["continue", "stop", "abort"])
@pytest.mark.parametrize("failure", [KeyboardInterrupt, SystemExit])
def test_stage_continuation_exception_is_attributed_failed_internal(
    tmp_path, monkeypatch, policy, failure
):
    image = tmp_path / "image.jpg"
    image.write_bytes(b"synthetic image")
    returned = threading.Event()

    def inspect(path, _config, _services, **_kwargs):
        return WorkRequired("desc", path, SimpleNamespace(path=path))

    def resume(context, result):
        if result is None:
            return Request(
                (str(context.path), "desc", 0, "request-1"),
                "synthetic",
                {
                    "provider": {
                        "base_url": "http://127.0.0.1:9/v1",
                        "timeout_seconds": 1,
                    },
                    "model": {"provider": "local", "model_id": "fictional"},
                    "arguments": {"prompt": "synthetic", "image_bytes": b"x"},
                },
                context,
            )
        assert isinstance(result, ProviderResult)
        returned.set()
        raise failure("synthetic stage continuation failure")

    real_desc = STAGES[0]
    stage = SimpleNamespace(
        name="desc",
        uses_llm=True,
        skip_if_valid_output_exists=real_desc.skip_if_valid_output_exists,
        predicted_output_exists=real_desc.predicted_output_exists,
        inspect=inspect,
        start_or_resume=resume,
    )
    config = {
        "state": {"directory": None, "accumulate_categories": False},
        "pipeline": {"on_stage_failure": policy},
        "stages": {"desc": {"max_concurrent_requests": 1, "regenerate": False}},
    }
    plan = build_plan(
        [PlanningInput(str(image), (str(image), str(tmp_path), "file"))],
        config,
        selected=("desc",),
        stages=(stage,),
    )
    monkeypatch.setattr("image_clarus.batch_execution.ChildProvider", _ImmediateChild)
    events = []

    result = run_concurrent(
        plan,
        config,
        SimpleNamespace(artifacts=SimpleNamespace()),
        cwd=tmp_path,
        on_event=events.append,
    )

    assert returned.is_set()
    assert len(result.images) == 1
    image_result = result.images[0]
    assert len(image_result.stages) == 1
    outcome = image_result.stages[0]
    assert outcome.disposition == "failed"
    assert outcome.result == StageResult(
        "desc",
        "failed",
        error_category="internal",
        message="Stage execution failed",
    )
    terminals = [event for event in events if event.kind == "stage_terminal"]
    assert len(terminals) == 1
    assert (terminals[0].disposition, terminals[0].error_category) == (
        "failed",
        "internal",
    )
    aborts = [event for event in events if event.kind == "abort"]
    assert len(aborts) == 1
    assert aborts[0].cause == "internal_error"
    assert [event.kind for event in events].count("provider_request_started") == 1
    request_results = [
        event for event in events if event.kind == "provider_request_result"
    ]
    assert len(request_results) == 1
    assert request_results[0].disposition == "completed"
    assert result.aborted is True


@pytest.mark.parametrize(
    ("policy", "later_disposition", "aborted"),
    [
        ("continue", "completed", False),
        ("stop", "not_attempted", False),
        ("abort", "not_attempted", True),
    ],
)
def test_provider_error_category_is_preserved_and_uses_policy(
    tmp_path, monkeypatch, policy, later_disposition, aborted
):
    image = tmp_path / "provider-error.jpg"
    image.write_bytes(b"synthetic image")

    def inspect(path, _config, _services, **_kwargs):
        return WorkRequired("desc", path, SimpleNamespace(path=path))

    def resume(context, result):
        if result is None:
            return Request(
                (str(context.path), "desc", 0, "provider-error-request"),
                "synthetic",
                {
                    "provider": {
                        "base_url": "http://127.0.0.1:9/v1",
                        "timeout_seconds": 1,
                    },
                    "model": {"provider": "local", "model_id": "fictional"},
                    "arguments": {},
                },
                context,
            )
        if result.error_category:
            return Terminal(
                StageResult("desc", "failed", error_category=result.error_category)
            )
        return None

    desc = SimpleNamespace(
        name="desc",
        uses_llm=True,
        skip_if_valid_output_exists=STAGES[0].skip_if_valid_output_exists,
        predicted_output_exists=STAGES[0].predicted_output_exists,
        inspect=inspect,
        start_or_resume=resume,
    )
    json_stage = SimpleNamespace(
        name="json",
        uses_llm=False,
        skip_if_valid_output_exists=STAGES[1].skip_if_valid_output_exists,
        predicted_output_exists=STAGES[1].predicted_output_exists,
        inspect=lambda *_args, **_kwargs: Terminal(StageResult("json", "completed")),
        start_or_resume=lambda *_args: None,
    )
    config = {
        "state": {"directory": None, "accumulate_categories": False},
        "pipeline": {"on_stage_failure": policy},
        "stages": {
            "desc": {"max_concurrent_requests": 1, "regenerate": False},
            "json": {"max_concurrent_requests": 1, "regenerate": False},
        },
    }
    plan = build_plan(
        [PlanningInput(str(image), (str(image), str(tmp_path), "file"))],
        config,
        selected=("desc", "json"),
        stages=(desc, json_stage),
    )
    monkeypatch.setattr(
        "image_clarus.batch_execution.ChildProvider",
        lambda *_args, **_kwargs: type(
            "ErrorChild",
            (),
            {
                "cleanup_complete": True,
                "call": lambda self, request: ProviderResult(
                    request.request_id, error_category="provider_unavailable"
                ),
                "terminate": lambda self: None,
            },
        )(),
    )
    events = []

    result = run_concurrent(
        plan,
        config,
        SimpleNamespace(artifacts=SimpleNamespace()),
        cwd=tmp_path,
        on_event=events.append,
    )

    outcomes = result.images[0].stages
    assert outcomes[0].disposition == "failed"
    assert outcomes[0].result.error_category == "provider_unavailable"
    assert outcomes[1].disposition == later_disposition
    assert result.aborted is aborted
    starts = [event for event in events if event.kind == "provider_request_started"]
    request_results = [
        event for event in events if event.kind == "provider_request_result"
    ]
    assert len(starts) == len(request_results) == 1
    assert request_results[0].error_category == "provider_unavailable"
