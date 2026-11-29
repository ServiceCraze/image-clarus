"""Direct contract tests for the shared resumable stage driver."""

from types import SimpleNamespace

import pytest

from image_clarus.artifacts import ArtifactError, ArtifactService
from image_clarus.stage_protocol import (
    ProviderResult,
    PublicationResult,
    Publish,
    Request,
    StageDriver,
    Terminal,
    WorkRequired,
    drive,
    perform_publication,
)
from image_clarus.stages import description, structure, xmp


def _description_context(tmp_path, name, services):
    image = tmp_path / f"{name}.png"
    image.write_bytes(f"synthetic image {name}".encode())
    config = {
        "providers": {"local": {"base_url": "http://localhost/v1"}},
        "models": {"vision": {"provider": "local", "model_id": "synthetic-vision"}},
        "stages": {
            "desc": {
                "model": "vision",
                "prompt_file": None,
                "reasoning_effort": None,
                "regenerate": False,
            }
        },
        "pipeline": {"backup_retention": "remove"},
    }
    work = description.inspect(image, config, services)
    assert isinstance(work, WorkRequired)
    return image, work


def _json_context(tmp_path, name, services, retries=1):
    image = tmp_path / f"{name}.png"
    image.write_bytes(f"synthetic image {name}".encode())
    description_path = image.with_name(image.name + ".desc.txt")
    description_path.write_text(f"Description for {name}.", encoding="utf-8")
    prompt = tmp_path / f"{name}-prompt.txt"
    prompt.write_text("Synthetic prompt.", encoding="utf-8")
    schema = tmp_path / f"{name}-schema.json"
    schema.write_text(
        '{"type":"object","properties":{"caption":{"type":"string"}},'
        '"required":["caption"],"additionalProperties":false}',
        encoding="utf-8",
    )
    config = {
        "providers": {"local": {"base_url": "http://localhost/v1"}},
        "models": {"text": {"provider": "local", "model_id": "synthetic-text"}},
        "stages": {
            "json": {
                "model": "text",
                "prompt_file": prompt,
                "schema_file": schema,
                "reasoning_effort": None,
                "regenerate": False,
                "validation_retries": retries,
                "preferred_categories": [],
            }
        },
        "pipeline": {"missing_prerequisite": "fail"},
    }
    work = structure.inspect(image, config, services)
    assert isinstance(work, WorkRequired)
    return image, work, config, prompt, schema, description_path


def _services():
    writes = []

    class RecordingArtifacts:
        def recover(self, path, validator, retain_backup=False):
            return False

        def write(self, path, data, validator, *, validation_category):
            assert validator(data)
            path.write_bytes(data)
            writes.append((path, data, validator, validation_category))

    services = SimpleNamespace(artifacts=RecordingArtifacts())
    return services, writes


def _publish(driver, request, content, services):
    driver.request_started(request)
    step = driver.advance(ProviderResult(request.request_id, content=content))
    assert isinstance(step, Publish)
    acknowledgement = perform_publication(step, services)
    return driver.advance(acknowledgement)


def test_construction_and_deferred_work_do_not_execute_stage(tmp_path):
    services, _ = _services()
    _, work = _description_context(tmp_path, "deferred", services)
    calls = []

    def start(context, result):
        calls.append((context, result))
        return Terminal("finished")

    driver = StageDriver(description, work, services, start_or_resume=start)
    assert driver.current is work
    assert calls == []
    assert driver.advance(defer_transformation=True) is work
    assert driver.current is work
    assert calls == []


def test_pending_request_polling_is_identity_preserving_and_idempotent(tmp_path):
    services, _ = _services()
    _, work = _description_context(tmp_path, "poll", services)
    driver = StageDriver(description, work, services)
    request = driver.advance()
    assert isinstance(request, Request)
    assert driver.current is request
    assert driver.advance() is request
    assert driver.current is request


def test_invalid_stage_output_retires_driver_without_replaying_work():
    calls = []
    work = WorkRequired("synthetic", "image", object())

    def invalid(context, result):
        calls.append((context, result))
        return object()

    driver = StageDriver(None, work, SimpleNamespace(), start_or_resume=invalid)
    with pytest.raises(TypeError, match="invalid stage continuation"):
        driver.advance()
    with pytest.raises(ValueError, match="consumed"):
        driver.advance()
    assert calls == [(work.context, None)]


def test_duplicate_provider_result_cannot_reenter_stage():
    calls = []
    work = WorkRequired("synthetic", "image", object())
    request = Request(("image", "stage", 0, "nonce"), "op", {}, object())
    publication = Publish("id", b"data", lambda _: True, object())

    def advance(context, result):
        calls.append((context, result))
        return request if result is None else publication

    driver = StageDriver(None, work, SimpleNamespace(), start_or_resume=advance)
    driver.advance()
    driver.request_started(request)
    result = ProviderResult(request.request_id, content="synthetic")
    assert driver.advance(result) is publication
    with pytest.raises(TypeError):
        driver.advance(result)
    assert driver.current is publication
    assert len(calls) == 2


def test_two_real_description_contexts_interleave_without_cross_wiring(tmp_path):
    services, writes = _services()
    callbacks = {"a": [], "b": []}
    image_a, work_a = _description_context(tmp_path, "a", services)
    image_b, work_b = _description_context(tmp_path, "b", services)
    driver_a = StageDriver(
        description,
        work_a,
        services,
        on_transform_started=lambda: callbacks["a"].append(1),
    )
    driver_b = StageDriver(
        description,
        work_b,
        services,
        on_transform_started=lambda: callbacks["b"].append(1),
    )

    request_a = driver_a.advance()
    request_b = driver_b.advance()
    assert isinstance(request_a, Request) and isinstance(request_b, Request)
    # Complete B first while A remains suspended at its own request.
    result_b = _publish(driver_b, request_b, "Synthetic description B.", services)
    assert isinstance(result_b, Terminal) and result_b.result.status == "completed"
    assert driver_a.current is request_a
    result_a = _publish(driver_a, request_a, "Synthetic description A.", services)
    assert isinstance(result_a, Terminal) and result_a.result.status == "completed"

    assert (
        image_a.with_name(image_a.name + ".desc.txt").read_bytes()
        == b"Synthetic description A."
    )
    assert (
        image_b.with_name(image_b.name + ".desc.txt").read_bytes()
        == b"Synthetic description B."
    )
    assert [item[0] for item in writes] == [
        image_b.with_name(image_b.name + ".desc.txt"),
        image_a.with_name(image_a.name + ".desc.txt"),
    ]
    assert callbacks == {"a": [1], "b": [1]}


def test_wrong_identity_does_not_consume_valid_description_continuation(tmp_path):
    services, writes = _services()
    _, work = _description_context(tmp_path, "identity", services)
    requests_seen = []
    results_seen = []
    driver = StageDriver(
        description,
        work,
        services,
        on_provider_request=requests_seen.append,
        on_provider_result=lambda request, result: results_seen.append(
            (request, result)
        ),
    )
    request = driver.advance()
    driver.request_started(request)
    with pytest.raises((TypeError, ValueError)):
        driver.advance(
            ProviderResult(("other.png", "desc", 0, "foreign"), content="wrong")
        )
    assert driver.current is request
    assert requests_seen == [request]
    assert results_seen == []
    terminal = driver.advance(
        ProviderResult(request.request_id, content="Right image.")
    )
    assert isinstance(terminal, Publish)
    published = perform_publication(terminal, services)
    result = driver.advance(published)
    assert isinstance(result, Terminal) and result.result.status == "completed"
    assert writes[0][1] == b"Right image."
    with pytest.raises((TypeError, ValueError)):
        driver.advance(PublicationResult("wrong-publication"))
    assert len(writes) == 1


def test_wrong_and_duplicate_publication_acknowledgements_are_rejected(tmp_path):
    services, _ = _services()
    _, work = _description_context(tmp_path, "publication-identity", services)
    driver = StageDriver(description, work, services)
    request = driver.advance()
    driver.request_started(request)
    publish = driver.advance(
        ProviderResult(request.request_id, content="Publication identity check.")
    )
    assert isinstance(publish, Publish)
    wrong = PublicationResult("not-the-current-publication")
    with pytest.raises((TypeError, ValueError)):
        driver.advance(wrong)
    assert driver.current is publish
    acknowledgement = perform_publication(publish, services)
    terminal = driver.advance(acknowledgement)
    assert isinstance(terminal, Terminal)
    with pytest.raises((TypeError, ValueError)):
        driver.advance(acknowledgement)


def test_request_callbacks_are_once_per_started_attempt_in_order(tmp_path):
    services, _ = _services()
    _, work = _description_context(tmp_path, "callbacks", services)
    events = []
    driver = StageDriver(
        description,
        work,
        services,
        on_provider_request=lambda request: events.append(
            ("request", request.request_id)
        ),
        on_provider_result=lambda request, result: events.append(
            ("result", result.request_id)
        ),
    )
    request = driver.advance()
    assert events == []  # merely preparing/polling a request is not a dispatch
    driver.request_started(request)
    with pytest.raises((TypeError, ValueError)):
        driver.request_started(request)
    assert events == [("request", request.request_id)]
    step = driver.advance(ProviderResult(request.request_id, content="Callback test."))
    assert isinstance(step, Publish)
    assert events == [
        ("request", request.request_id),
        ("result", request.request_id),
    ]


def test_json_retry_is_new_attempt_with_immutable_context_snapshot(tmp_path):
    services, writes = _services()
    image, work, config, prompt, schema, description_path = _json_context(
        tmp_path, "retry", services, retries=1
    )
    transforms = []
    driver = StageDriver(
        structure,
        work,
        services,
        on_transform_started=lambda: transforms.append("started"),
    )
    first = driver.advance()
    assert isinstance(first, Request)
    # These edits occur after JSON preparation captured all request inputs.
    prompt.write_text("Changed after request preparation.", encoding="utf-8")
    schema.write_text('{"type":"null"}', encoding="utf-8")
    description_path.write_text("Changed description.", encoding="utf-8")
    config["stages"]["json"]["validation_retries"] = 0

    driver.request_started(first)
    second = driver.advance(ProviderResult(first.request_id, content='{"caption":12}'))
    assert isinstance(second, Request)
    assert second.request_id != first.request_id
    assert second.request_id[:3] == (str(image), "json", 1)
    assert first.private_payload["arguments"]["description"] == "Description for retry."
    assert (
        second.private_payload["arguments"]["description"] == "Description for retry."
    )
    assert second.private_payload["arguments"]["prompt"] == "Synthetic prompt."
    assert (
        second.private_payload["arguments"]["schema"]["properties"]["caption"]["type"]
        == "string"
    )
    assert len(second.private_payload["arguments"]["history"]) == 1

    driver.request_started(second)
    publish = driver.advance(
        ProviderResult(second.request_id, content='{"caption":"valid"}')
    )
    assert isinstance(publish, Publish)
    assert transforms == ["started"]  # valid JSON announces at publication readiness
    terminal = driver.advance(perform_publication(publish, services))
    assert isinstance(terminal, Terminal) and terminal.result.status == "completed"
    assert len(writes) == 1


def test_independent_json_drivers_keep_attempts_and_histories_separate(tmp_path):
    services, _ = _services()
    _, work_a, *_ = _json_context(tmp_path, "json-a", services, retries=1)
    _, work_b, *_ = _json_context(tmp_path, "json-b", services, retries=0)
    driver_a = StageDriver(structure, work_a, services)
    driver_b = StageDriver(structure, work_b, services)
    request_a = driver_a.advance()
    request_b = driver_b.advance()
    driver_a.request_started(request_a)
    retry_a = driver_a.advance(
        ProviderResult(request_a.request_id, content='{"caption":3}')
    )
    assert isinstance(retry_a, Request)
    assert retry_a.request_id != request_a.request_id
    assert retry_a.private_payload["arguments"]["history"]
    assert request_b.private_payload["arguments"]["history"] == []
    assert driver_b.current is request_b
    assert (
        retry_a.private_payload["arguments"]["description"] == "Description for json-a."
    )
    assert (
        request_b.private_payload["arguments"]["description"]
        == "Description for json-b."
    )


def test_transform_callback_is_temporarily_bound_and_previous_value_restored(tmp_path):
    prior_calls = []
    previous_callback = lambda: prior_calls.append("prior")
    services = SimpleNamespace(
        artifacts=ArtifactService(), on_transform_started=previous_callback
    )
    _, work = _description_context(tmp_path, "restore", services)
    driver = StageDriver(
        description,
        work,
        services,
        on_transform_started=lambda: prior_calls.append("image"),
    )
    request = driver.advance()
    assert prior_calls == ["image"]
    assert services.on_transform_started is previous_callback
    services.on_transform_started()
    assert prior_calls == ["image", "prior"]
    assert isinstance(request, Request)


def test_transform_callback_absence_restored_after_exception(tmp_path):
    services, _ = _services()
    _, work = _description_context(tmp_path, "exception", services)
    assert not hasattr(services, "on_transform_started")

    def explode(_context, _result):
        raise RuntimeError("synthetic stage failure")

    driver = StageDriver(
        description,
        work,
        services,
        start_or_resume=explode,
        on_transform_started=lambda: None,
    )
    with pytest.raises(RuntimeError, match="synthetic stage failure"):
        driver.advance()
    assert not hasattr(services, "on_transform_started")


def test_json_transform_timing_waits_for_valid_output_and_is_not_repeated(tmp_path):
    services, _ = _services()
    _, work, *_ = _json_context(tmp_path, "timing", services, retries=1)
    transforms = []
    driver = StageDriver(
        structure, work, services, on_transform_started=lambda: transforms.append(1)
    )
    request = driver.advance()
    assert transforms == []
    driver.request_started(request)
    retry = driver.advance(ProviderResult(request.request_id, content='{"caption":0}'))
    assert isinstance(retry, Request)
    assert transforms == []
    driver.request_started(retry)
    publish = driver.advance(
        ProviderResult(retry.request_id, content='{"caption":"valid"}')
    )
    assert isinstance(publish, Publish)
    assert transforms == [1]


def test_xmp_transform_callback_occurs_at_backend_transform_boundary(
    tmp_path, monkeypatch
):
    image = tmp_path / "synthetic.png"
    image.write_bytes(b"synthetic image")
    source = image.with_name(image.name + ".desc.json")
    source.write_bytes(b"synthetic persisted envelope")
    output = image.with_name(image.name + ".xmp")
    events = []

    class FakeArtifacts:
        def recover(self, path, _validator, retain_backup=False):
            return path == source

        def write(self, path, data, validator, *, validation_category=None):
            events.append(("write", path, data))
            path.write_bytes(data)

    class FakeBackend:
        def __init__(self, _directory):
            pass

        def validate(self, _data):
            return True

        def transform(self, snapshot, updates, *, on_start):
            events.append(("transform", snapshot, updates))
            on_start()
            return b"synthetic xmp"

    monkeypatch.setattr(xmp, "ExifToolBackend", FakeBackend)
    monkeypatch.setattr(
        xmp,
        "prepare_updates",
        lambda *_args, **_kwargs: xmp.XmpPlan({"caption": "synthetic"}, "add"),
    )
    previous = lambda: events.append(("previous callback",))
    services = SimpleNamespace(artifacts=FakeArtifacts(), on_transform_started=previous)
    config = {
        "pipeline": {"missing_prerequisite": "fail"},
        "stages": {"xmp": {"tag_root": "Synthetic", "tag_policy": "add"}},
    }
    work = xmp.inspect(image, config, services)
    transformed = []
    driver = StageDriver(
        xmp, work, services, on_transform_started=lambda: transformed.append("started")
    )
    assert transformed == []
    terminal = driver.advance()
    assert isinstance(terminal, Terminal) and terminal.result.status == "completed"
    assert transformed == ["started"]
    assert services.on_transform_started is previous
    assert events[0] == ("transform", None, {"caption": "synthetic"})
    assert events[1] == ("write", output, b"synthetic xmp")


def test_publication_helper_passes_exact_adapter_arguments_and_wraps_artifact_error():
    calls = []
    failure = ArtifactError("invalid_artifact")

    class Artifacts:
        def write(self, path, data, validator, *, validation_category):
            calls.append((path, data, validator, validation_category))
            raise failure

    continuation = SimpleNamespace(
        output="synthetic.json", validation_category="schema_validation"
    )
    validator = lambda data: data == b"synthetic bytes"
    step = Publish("pub-1", b"synthetic bytes", validator, continuation)
    result = perform_publication(step, SimpleNamespace(artifacts=Artifacts()))
    assert calls == [
        ("synthetic.json", b"synthetic bytes", validator, "schema_validation")
    ]
    assert isinstance(result, PublicationResult)
    assert result.publication_id == "pub-1"
    assert result.error is failure


def test_publication_helper_propagates_non_artifact_failures():
    class Artifacts:
        def write(self, *args, **kwargs):
            raise RuntimeError("synthetic gate refusal")

    step = Publish(
        "pub-2",
        b"bytes",
        lambda _data: True,
        SimpleNamespace(output="synthetic.json", validation_category="configuration"),
    )
    with pytest.raises(RuntimeError, match="synthetic gate refusal"):
        perform_publication(step, SimpleNamespace(artifacts=Artifacts()))


def test_drive_preserves_resume_and_deferred_work_boundaries():
    services = SimpleNamespace(
        provider_factory=lambda *_args: pytest.fail("unexpected provider")
    )
    work = WorkRequired("synthetic", "image", object())
    seen = []

    class Stage:
        def start_or_resume(self, context, result):
            seen.append((context, result))
            return WorkRequired("synthetic", "image", context)

    deferred = drive(Stage(), work, services, resume=work, defer_transformation=True)
    assert deferred is work
    assert seen == []

    terminal = drive(Stage(), work, services, resume=Terminal("done"))
    assert terminal == "done"
    assert seen == []

    resumed = Request(("image", "synthetic", 0, "resume"), "op", {}, SimpleNamespace())

    class ResumedStage:
        def start_or_resume(self, context, result):
            seen.append((context, result))
            return Terminal(result.content)

    assert (
        drive(
            ResumedStage(),
            work,
            services,
            resume=resumed,
            call_provider=lambda request: ProviderResult(
                request.request_id, content="resumed"
            ),
        )
        == "resumed"
    )
    assert seen == [
        (resumed.continuation, ProviderResult(resumed.request_id, content="resumed"))
    ]


def test_drive_adapter_precedence_complete_pairs_then_partial_fallback():
    work = WorkRequired("synthetic", "image", object())
    request = Request(
        ("image", "synthetic", 0, "id"),
        "op",
        {"provider": "local", "model": "text", "arguments": {"value": "factory"}},
        object(),
    )
    events = []

    class Stage:
        def start_or_resume(self, context, result):
            if result is None:
                return request
            return Terminal(result.content)

    services = SimpleNamespace(
        provider_factory=lambda *_args: pytest.fail("factory selected")
    )
    result = ProviderResult(request.request_id, content="provider result")
    actual = drive(
        Stage(),
        work,
        services,
        submit_provider=lambda req: events.append(("submit", req)) or "pending",
        await_provider=lambda pending: events.append(("await", pending)) or result,
        on_provider_request=lambda req: events.append(("started", req)),
        call_provider=lambda _req: pytest.fail("call_provider selected"),
    )
    assert actual == "provider result"
    assert events == [
        ("submit", request),
        ("started", request),
        ("await", "pending"),
    ]

    events.clear()
    actual = drive(
        Stage(),
        work,
        services,
        submit_provider=lambda _req: pytest.fail("partial pair must not submit"),
        await_provider=None,
        call_provider=lambda req: events.append(("call", req)) or result,
    )
    assert actual == "provider result"
    assert events == [("call", request)]

    events.clear()
    actual = drive(
        Stage(),
        work,
        SimpleNamespace(
            provider_factory=lambda provider, model: SimpleNamespace(
                op=lambda **kwargs: kwargs["value"]
            )
        ),
        submit_provider=lambda _req: pytest.fail("partial pair must not submit"),
        await_provider=None,
    )
    assert actual == "factory"
    assert events == []

    actual = drive(
        Stage(),
        work,
        services,
        await_provider=lambda _pending: pytest.fail("partial pair must not await"),
        call_provider=lambda _request: result,
    )
    assert actual == "provider result"
