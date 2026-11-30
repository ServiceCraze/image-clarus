"""Direct Slice 5 accounting contracts over the real event emitter/reducer."""

from dataclasses import replace
from pathlib import Path

from image_clarus.batch_execution import (
    BatchExecutionResult,
    ImageExecutionResult,
    StageOutcome,
    _Emitter,
)
from image_clarus.batch_plan import Admission, PlanningInput, build_plan
from image_clarus.batch_reporting import BatchReporter
from image_clarus.results import PipelineResult, StageResult
from image_clarus.stage_registry import StageDescriptor


def _plan(*names, limit=None):
    stages = tuple(
        StageDescriptor(name, name != "xmp", False, lambda _image: False)
        for name in names
    )
    return build_plan(
        [
            PlanningInput(f"synthetic-{i}.jpg", ("synthetic-selection", ".", "file"))
            for i in range(2)
        ],
        {},
        limit=limit,
        stages=stages,
    )


def _emit_facts(facts, plan, *, invocation="synthetic-invocation"):
    emitter = _Emitter(facts.append, invocation_id=invocation)

    def emit(kind, **values):
        image_id = values.get("image_id")
        if image_id is not None:
            values.setdefault("admission", plan.rows[image_id][4])
        emitter.emit(kind, **values)

    return emit


def _result(plan, stage_facts):
    """Build executor results from (image, stage, disposition, reason, category)."""
    images = []
    for image_id, row in enumerate(plan.rows):
        outcomes = []
        public_results = []
        for stage_name in (stage.name for stage in plan.stages):
            _disposition, _reason, _category = stage_facts[(image_id, stage_name)]
            result = None
            if _disposition == "completed":
                result = StageResult(stage_name, "completed")
            elif _disposition == "failed":
                result = StageResult(
                    stage_name,
                    "failed",
                    error_category=_category,
                    message="synthetic private provider details",
                )
            elif _disposition == "skipped":
                result = StageResult(stage_name, "skipped", reason_code=_reason)
            elif _disposition == "interrupted":
                result = StageResult(stage_name, "skipped", reason_code="interrupted")
            outcomes.append(StageOutcome(stage_name, _disposition, result, _reason))
            if result is not None:
                public_results.append(result)
        path = Path(row[0])
        images.append(
            ImageExecutionResult(
                path,
                row[4],
                tuple(outcomes),
                PipelineResult(path, tuple(public_results)),
                "not_required",
            )
        )
    return BatchExecutionResult(tuple(images))


def _terminal(emit, plan, image_id, stage, disposition, *, reason=None, category=None):
    emit(
        "stage_terminal",
        image_id=image_id,
        stage=stage,
        generation=plan.rows[image_id][5],
        admission=plan.rows[image_id][4],
        disposition=disposition,
        reason_code=reason,
        error_category=category,
        publication_confirmed=disposition == "completed",
    )


def test_shuffled_emitter_facts_count_out_of_order_retries_once_per_request():
    stage = StageDescriptor(
        "desc",
        True,
        False,
        lambda _image: False,
        predicted_prerequisites=lambda _image, _upstream: False,
    )
    plan = build_plan(
        [
            PlanningInput(f"synthetic-{i}.jpg", ("synthetic-selection", ".", "file"))
            for i in range(2)
        ],
        {},
        stages=(stage,),
    )
    facts = []
    emit = _emit_facts(facts, plan)
    emit("stage_evaluated", image_id=0, stage="desc", generation=0)
    emit("transform_started", image_id=0, stage="desc", generation=0)
    # Result-before-start is a valid cross-thread delivery order at the reducer.
    for kind, request_id, attempt, retry in (
        ("provider_request_result", "req-0", 0, False),
        ("provider_request_started", "req-0", 0, False),
        ("provider_request_started", "req-1", 1, True),
        ("provider_request_result", "req-1", 1, True),
    ):
        emit(
            kind,
            image_id=0,
            stage="desc",
            generation=0,
            request_id=request_id,
            attempt_number=attempt,
            is_validation_retry=retry,
            error_category=None,
            disposition="completed" if kind.endswith("result") else None,
        )
    _terminal(emit, plan, 0, "desc", "completed")
    result = _result(
        plan,
        {
            (0, "desc"): ("completed", None, None),
            (1, "desc"): ("not_attempted", None, None),
        },
    )
    # Consume a permutation unrelated to emitter sequence. The second image is
    # explicitly terminal as not-attempted, so the full plan denominator closes.
    _terminal(emit, plan, 1, "desc", "not_attempted")
    lines, errors = [], []
    reporter = BatchReporter(plan, emit=lines.append, emit_error=errors.append)
    for event in (
        facts[5],
        facts[1],
        facts[4],
        facts[3],
        facts[2],
        facts[0],
        facts[7],
        facts[6],
    ):
        reporter.consume(event)

    assert reporter.render_summary(result)
    assert errors == []
    assert (
        "work llm_images=1 corrective_images=1 requests=2 first_requests=1 retries=1"
        in lines
    )
    assert (
        "actual stage=desc evaluated=1 transformed=1 completed=1 skipped=0 failed=0 interrupted=0 not_attempted=1"
        in lines
    )
    assert any("progress accounted=2/2" in line for line in lines)


def test_partial_failure_cancellation_and_protected_completion_reconcile_terminal_facts():
    plan = _plan("desc", "json", limit=1)
    facts = []
    emit = _emit_facts(facts, plan)
    # Image 0 completes an already protected publication, then fails JSON.
    # Image 1 is interrupted at desc; its queued JSON stage was not attempted.
    for kind, image_id, stage in (
        ("stage_evaluated", 0, "desc"),
        ("transform_started", 0, "desc"),
        ("stage_evaluated", 0, "json"),
        ("transform_started", 0, "json"),
        ("stage_evaluated", 1, "desc"),
    ):
        emit(kind, image_id=image_id, stage=stage, generation=0)
    _terminal(emit, plan, 0, "desc", "completed")
    _terminal(emit, plan, 0, "json", "failed", category="network_timeout")
    _terminal(emit, plan, 1, "desc", "interrupted", reason="interrupted")
    _terminal(emit, plan, 1, "json", "not_attempted", reason="batch_aborted")
    facts_by_stage = {
        (0, "desc"): ("completed", None, None),
        (0, "json"): ("failed", None, "network_timeout"),
        (1, "desc"): ("interrupted", "interrupted", None),
        (1, "json"): ("not_attempted", "batch_aborted", None),
    }
    result = _result(plan, facts_by_stage)
    lines, errors = [], []
    reporter = BatchReporter(
        plan, emit=lines.append, emit_error=errors.append, verbose=True
    )
    for event in reversed(facts):
        reporter.consume(event)

    assert reporter.render_summary(result)
    assert errors == []
    assert (
        "actual stage=desc evaluated=2 transformed=1 completed=1 skipped=0 failed=0 interrupted=1 not_attempted=0"
        in lines
    )
    assert (
        "actual stage=json evaluated=1 transformed=1 completed=0 skipped=0 failed=1 interrupted=0 not_attempted=1"
        in lines
    )
    assert any("progress accounted=4/4" in line for line in lines)
    assert any("status=failed reason=network_timeout" in line for line in lines)
    assert any("status=interrupted" in line for line in lines)
    assert any("status=not_attempted" in line for line in lines)


def test_exact_duplicate_facts_are_idempotent_but_conflicts_and_stale_requests_are_rejected():
    plan = _plan("desc")
    facts = []
    emit = _emit_facts(facts, plan)
    emit(
        "provider_request_started",
        image_id=0,
        stage="desc",
        generation=0,
        request_id="current-request",
        attempt_number=0,
        is_validation_retry=False,
    )
    emit(
        "provider_request_result",
        image_id=0,
        stage="desc",
        generation=0,
        request_id="current-request",
        attempt_number=0,
        is_validation_retry=False,
        disposition="completed",
    )
    _terminal(emit, plan, 0, "desc", "completed")
    _terminal(emit, plan, 1, "desc", "not_attempted")
    result = _result(
        plan,
        {
            (0, "desc"): ("completed", None, None),
            (1, "desc"): ("not_attempted", None, None),
        },
    )
    repeated = [facts[0], facts[1], facts[2], facts[3], facts[0], facts[1], facts[2]]
    reporter = BatchReporter(
        plan, emit=lambda _line: None, emit_error=lambda _line: None
    )
    for event in repeated:
        reporter.consume(event)
    assert reporter.reconcile(result)

    stale = BatchReporter(plan, emit=lambda _line: None, emit_error=lambda _line: None)
    for event in facts[2:]:
        stale.consume(event)
    stale.consume(
        replace(
            facts[0],
            sequence=10,
            generation=99,
            request_id="stale-request",
        )
    )
    stale.consume(
        replace(
            facts[1],
            sequence=11,
            generation=99,
            request_id="stale-request",
        )
    )
    assert not stale.reconcile(result)

    conflicting = BatchReporter(
        plan, emit=lambda _line: None, emit_error=lambda _line: None
    )
    for event in facts:
        conflicting.consume(event)
    conflicting.consume(replace(facts[2], sequence=10, disposition="failed"))
    assert not conflicting.reconcile(result)


def test_summary_redacts_paths_and_untrusted_failure_categories_on_terminal_channels():
    secret = "synthetic-secret-93"
    path = f"synthetic-{secret}\nname.jpg"
    stage = StageDescriptor("desc", True, False, lambda _image: False)
    plan = build_plan(
        [PlanningInput(path, ("synthetic-selection", ".", "file"))],
        {},
        stages=(stage,),
    )
    facts = []
    emit = _emit_facts(facts, plan)
    _terminal(emit, plan, 0, "desc", "failed", category="internal")
    failure = StageResult("desc", "failed", error_category="internal", message=secret)
    result = BatchExecutionResult(
        (
            ImageExecutionResult(
                Path(path),
                Admission.ADMITTED,
                (StageOutcome("desc", "failed", failure),),
                PipelineResult(Path(path), (failure,)),
                "not_required",
            ),
        )
    )
    stdout, stderr = [], []
    reporter = BatchReporter(
        plan,
        emit=stdout.append,
        emit_error=stderr.append,
        redact=lambda value: value.replace(secret, "[REDACTED]"),
        verbose=True,
    )
    reporter.consume(facts[0])

    assert reporter.render_summary(result)
    rendered = "\n".join(stdout + stderr)
    assert secret not in rendered
    assert "forged" not in rendered
    assert any('image="synthetic-[REDACTED]\\nname.jpg"' in line for line in stdout)
    assert any("status=failed reason=internal" in line for line in stdout)
    assert any("progress accounted=1/1" in line for line in stdout)
    assert stderr == []


def test_unknown_failure_category_is_redacted_without_losing_failure_accounting():
    plan = _plan("desc")
    sentinel = "synthetic-private-category-sentinel\nforged output"
    facts = []
    emit = _emit_facts(facts, plan)
    _terminal(emit, plan, 0, "desc", "failed", category=sentinel)
    _terminal(emit, plan, 1, "desc", "not_attempted")
    result = _result(
        plan,
        {
            (0, "desc"): ("failed", None, sentinel),
            (1, "desc"): ("not_attempted", None, None),
        },
    )
    lines, errors = [], []
    reporter = BatchReporter(
        plan, emit=lines.append, emit_error=errors.append, verbose=True
    )
    for event in facts:
        reporter.consume(event)

    assert reporter.render_summary(result)
    rendered = "\n".join(lines + errors)
    assert "reason=unknown" in rendered
    assert sentinel not in rendered
    assert "forged output" not in rendered
    assert "failed=1" in next(
        line for line in lines if line.startswith("actual stage=desc")
    )
    assert result.images[0].stages[0].disposition == "failed"
    assert errors == []

    conflicting = BatchReporter(
        plan, emit=lambda _line: None, emit_error=lambda _line: None
    )
    for event in facts:
        conflicting.consume(event)
    conflicting.consume(replace(facts[0], sequence=10, error_category="other-category"))
    assert not conflicting.reconcile(result)


def test_unhashable_event_fields_fail_with_only_sanitized_accounting_error():
    plan = _plan("desc")
    facts = []
    emit = _emit_facts(facts, plan)
    _terminal(emit, plan, 0, "desc", "completed")
    _terminal(emit, plan, 1, "desc", "not_attempted")
    result = _result(
        plan,
        {
            (0, "desc"): ("completed", None, None),
            (1, "desc"): ("not_attempted", None, None),
        },
    )
    secret = "synthetic-private-accounting-payload"
    malformed = (
        replace(facts[0], stage=[secret]),
        replace(facts[0], disposition=[secret]),
        replace(facts[0], error_category=[secret]),
        replace(facts[0], reason_code=[secret], disposition="skipped"),
        replace(
            facts[0],
            kind="provider_request_started",
            invocation_id=[secret],
            request_id="synthetic-request",
            attempt_number=0,
            is_validation_retry=False,
        ),
    )

    for event in malformed:
        stdout, stderr = [], []
        reporter = BatchReporter(
            plan, emit=stdout.append, emit_error=stderr.append, verbose=True
        )
        for terminal in facts:
            reporter.consume(terminal)
        reporter.consume(event)

        assert not reporter.render_summary(result)
        rendered = "\n".join(stdout + stderr)
        assert secret not in rendered
        assert stderr == ["image-clarus: internal accounting error; summary incomplete"]


def test_result_with_unhashable_stage_fails_reconciliation_without_raising():
    plan = _plan("desc")
    facts = []
    emit = _emit_facts(facts, plan)
    _terminal(emit, plan, 0, "desc", "completed")
    _terminal(emit, plan, 1, "desc", "not_attempted")
    valid = _result(
        plan,
        {
            (0, "desc"): ("completed", None, None),
            (1, "desc"): ("not_attempted", None, None),
        },
    )
    malformed_image = replace(
        valid.images[0],
        stages=(replace(valid.images[0].stages[0], stage=["synthetic-secret"]),),
    )
    malformed_result = replace(valid, images=(malformed_image, valid.images[1]))
    reporter = BatchReporter(
        plan, emit=lambda _line: None, emit_error=lambda _line: None
    )
    for event in facts:
        reporter.consume(event)

    assert not reporter.reconcile(malformed_result)


def test_conflicting_invocation_and_retry_metadata_do_not_pair_requests():
    plan = _plan("desc")
    facts = []
    emit = _emit_facts(facts, plan, invocation="synthetic-invocation")
    emit(
        "provider_request_started",
        image_id=0,
        stage="desc",
        generation=0,
        request_id="synthetic-request",
        attempt_number=0,
        is_validation_retry=False,
    )
    emit(
        "provider_request_result",
        image_id=0,
        stage="desc",
        generation=0,
        request_id="synthetic-request",
        attempt_number=1,
        is_validation_retry=True,
        disposition="completed",
    )
    _terminal(emit, plan, 0, "desc", "completed")
    _terminal(emit, plan, 1, "desc", "not_attempted")
    result = _result(
        plan,
        {
            (0, "desc"): ("completed", None, None),
            (1, "desc"): ("not_attempted", None, None),
        },
    )
    reporter = BatchReporter(
        plan, emit=lambda _line: None, emit_error=lambda _line: None
    )
    for event in facts:
        reporter.consume(event)

    assert not reporter.reconcile(result)

    mismatched_nonce = BatchReporter(
        plan, emit=lambda _line: None, emit_error=lambda _line: None
    )
    for event in facts:
        if event.kind == "provider_request_result":
            event = replace(event, invocation_id="different-invocation")
        mismatched_nonce.consume(event)
    assert not mismatched_nonce.reconcile(result)
