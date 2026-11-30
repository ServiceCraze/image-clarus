"""Sequential execution of complete plans with per-image finalization."""

import math
import os
import select
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic, monotonic_ns
from types import SimpleNamespace
from typing import Any, Literal
from uuid import uuid4

from image_clarus.batch_plan import Admission, Plan, Row, route
from image_clarus.provider_frame import (
    FrameError,
    decode_frame,
    encode_frame,
    validate_frame_size,
)
from image_clarus.results import PipelineResult, StageResult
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
from image_clarus.state.accumulation import accumulate_categories
from image_clarus.state.service import StateService
from image_clarus.state.storage import MemoryStoragePool, StateStopped

# A provider call is bounded by the configured request timeout plus child
# startup and teardown; the stage actor owns the child for its one request.
CHILD_STARTUP_ALLOWANCE_SECONDS = 30.0
# Bounded reap: a child whose pipe is held by a helper thread may not be
# reapable at once, and the actor must never block on it.
CHILD_REAP_ALLOWANCE_SECONDS = 5.0

# Bound how long a POSIX pipe readiness wait can delay cooperative shutdown.
CHILD_CANCEL_POLL_SECONDS = 0.05

# One pipe read at a time; large image frames stream in bounded chunks.
CHILD_READ_CHUNK = 1 << 20

StageDisposition = Literal[
    "completed", "skipped", "failed", "interrupted", "not_attempted"
]


@dataclass(frozen=True, slots=True)
class ExecutionEvent:
    """Sanitized coordinator fact; paths and provider payloads are excluded."""

    sequence: int
    monotonic_ns: int
    invocation_id: str
    kind: str
    image_id: int | None = None
    origin_id: int | None = None
    stage: str | None = None
    generation: int | None = None
    admission: Admission | None = None
    stage_predictions: tuple[tuple[str, str], ...] = ()
    route: str | None = None
    admission_ordinal: int | None = None
    request_id: str | None = None
    attempt_number: int | None = None
    is_validation_retry: bool | None = None
    disposition: str | None = None
    reason_code: str | None = None
    publication_confirmed: bool | None = None
    error_category: str | None = None
    state_outcome: str | None = None
    signal: int | None = None
    cause: str | None = None


@dataclass(frozen=True, slots=True)
class StageOutcome:
    stage: str
    disposition: StageDisposition
    result: StageResult | None
    reason_code: str | None = None


@dataclass(frozen=True, slots=True)
class ImageExecutionResult:
    image_path: Path
    admission: Admission
    stages: tuple[StageOutcome, ...]
    pipeline: PipelineResult
    state_outcome: str
    state_diagnostics: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class BatchExecutionResult:
    images: tuple[ImageExecutionResult, ...]
    aborted: bool = False
    interrupted_by: int | None = None

    @property
    def exit_code(self) -> int:
        if self.interrupted_by is not None:
            return 128 + self.interrupted_by
        if self.aborted or any(
            outcome.disposition in {"failed", "interrupted"}
            for image in self.images
            for outcome in image.stages
        ):
            return 1
        return 0


class _Emitter:
    """Ordered event channel shared by coordinator and stage actors.

    Sequence assignment, event construction and the observer callback happen
    under one lock, so identifiers are unique and monotonic and a reporting
    consumer never sees overlapping calls.
    """

    def __init__(
        self,
        sink: Callable[[ExecutionEvent], None] | None,
        invocation_id: str | None = None,
    ) -> None:
        self.sink = sink
        self.invocation_id = invocation_id or uuid4().hex
        self.sequence = 0
        self._lock = threading.Lock()

    def emit(self, kind: str, **values: Any) -> None:
        with self._lock:
            event = ExecutionEvent(
                sequence=self.sequence,
                monotonic_ns=monotonic_ns(),
                invocation_id=self.invocation_id,
                kind=kind,
                **values,
            )
            self.sequence += 1
            if self.sink is not None:
                self.sink(event)


def _read_envelope(data: bytes) -> Any:
    from image_clarus.stages.structure import _read_envelope as read

    return read(data)


def _stage_functions(plan: Plan) -> tuple[tuple[Any, Callable, Callable], ...]:
    resolved = []
    try:
        for stage in plan.stages:
            inspect_stage = stage.inspect
            execute_stage = stage.start_or_resume
            if not callable(inspect_stage) or not callable(execute_stage):
                raise TypeError
            resolved.append((stage, inspect_stage, execute_stage))
    except Exception:  # noqa: BLE001 - no image may start with partial wiring
        raise ValueError("selected stage implementation is unavailable") from None
    return tuple(resolved)


def _stage_predictions(
    row: Row, stages: tuple[Any, ...]
) -> tuple[tuple[str, str], ...]:
    _, _, work, bypass, admission, _ = row
    predictions = []
    for index, stage in enumerate(stages):
        bit = 1 << index
        if bypass & bit:
            prediction = "existing_output"
        elif work & bit and stage.uses_llm and admission is Admission.KNOWN_EXCLUDED:
            prediction = "budget_excluded"
        elif work & bit:
            prediction = "predicted_work"
        else:
            prediction = "not_required"
        predictions.append((stage.name, prediction))
    return tuple(predictions)


def _emit_plan(plan: Plan, emitter: _Emitter) -> None:
    origin_ids = {origin: index for index, origin in enumerate(plan.origins)}
    admission_ordinal = 0
    for image_id, row in enumerate(plan.rows):
        _, origin, _, _, admission, generation = row
        if origin not in origin_ids:
            raise ValueError("invalid batch plan")
        emitter.emit("discovered", image_id=image_id, origin_id=origin_ids[origin])
        ordinal = None
        if admission is Admission.ADMITTED:
            admission_ordinal += 1
            ordinal = admission_ordinal
        target, _ = route(row, plan.stages)
        route_name = plan.stages[target].name if target is not None else None
        emitter.emit(
            "planned",
            image_id=image_id,
            generation=generation,
            admission=admission,
            stage_predictions=_stage_predictions(row, plan.stages),
            route=route_name,
            admission_ordinal=ordinal,
        )


def _disposition(result: StageResult) -> StageDisposition:
    if result.status == "skipped" and result.reason_code == "interrupted":
        return "interrupted"
    return result.status


class PublicationGate:
    """Serialize stop with admission of protected publication and recovery.

    The lock guards only the atomic check-and-increment (or refusal), then is
    released before any filesystem or subprocess work, so an admitted
    publication never blocks the coordinator's stop transition from linearizing.
    """

    def __init__(self, stop: Any = None) -> None:
        self._lock = threading.Lock()
        self._stop = stop
        self._stopping = False
        self._protected = 0

    @property
    def protected(self) -> int:
        """Admitted protected operations not yet finished."""
        with self._lock:
            return self._protected

    @property
    def refusing(self) -> bool:
        """True once stop has linearly preceded all further admission."""
        with self._lock:
            return self._stopping or (
                self._stop is not None and self._stop.signum is not None
            )

    def begin(self) -> bool:
        with self._lock:
            if self._stopping or (
                self._stop is not None and self._stop.signum is not None
            ):
                return False
            self._protected += 1
            return True

    def end(self) -> None:
        with self._lock:
            self._protected -= 1

    def stop(self) -> None:
        with self._lock:
            self._stopping = True

    def drain(self, timeout: float | None = None) -> bool:
        """Wait for admitted protected operations; False if some are still active."""
        deadline = None if timeout is None else monotonic() + timeout
        while True:
            with self._lock:
                if self._protected == 0:
                    return True
            if deadline is not None and monotonic() >= deadline:
                return False
            time.sleep(0.001)


class PublicationRefused(Exception):
    """Stop linearized before an operation could be admitted."""


class GatedArtifacts:
    """Present the artifact boundary while gating every mutating call.

    `write` and `recover` can both replace files inside the destination
    directory, so both are admitted against the publication gate. Admission is
    checked immediately before the call, never held across it.
    """

    def __init__(self, inner: Any, gate: PublicationGate) -> None:
        self._inner = inner
        self.gate = gate
        self._lock = threading.Lock()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def write(self, *args: Any, **kwargs: Any) -> Any:
        if not self.gate.begin():
            raise PublicationRefused
        try:
            # Stages share one artifact service; keep mutations serialized.
            with self._lock:
                return self._inner.write(*args, **kwargs)
        finally:
            self.gate.end()

    def recover(self, *args: Any, **kwargs: Any) -> Any:
        if not self.gate.begin():
            raise PublicationRefused
        try:
            with self._lock:
                return self._inner.recover(*args, **kwargs)
        finally:
            self.gate.end()


def _not_attempted(
    image_id: int,
    image_path: Path,
    admission: Admission,
    stage_names: tuple[str, ...],
    generation: int,
    reason: str,
    emitter: _Emitter,
    *,
    interrupted_by: int | None = None,
) -> ImageExecutionResult:
    outcomes = []
    for name in stage_names:
        outcomes.append(StageOutcome(name, "not_attempted", None, reason))
        emitter.emit(
            "stage_terminal",
            image_id=image_id,
            stage=name,
            generation=generation,
            admission=admission,
            disposition="not_attempted",
            reason_code=reason,
            publication_confirmed=False,
        )
    pipeline = PipelineResult(image_path, (), interrupted_by)
    emitter.emit(
        "image_finalized",
        image_id=image_id,
        state_outcome="not_attempted",
    )
    return ImageExecutionResult(
        image_path,
        admission,
        tuple(outcomes),
        pipeline,
        "not_attempted",
    )


def _request_metadata(request: Request) -> tuple[str, int]:
    request_id = request.request_id
    if (
        not isinstance(request_id, tuple)
        or len(request_id) < 4
        or type(request_id[2]) is not int
        or request_id[2] < 0
        or not isinstance(request_id[-1], str)
    ):
        raise ValueError("invalid provider request identity")
    # The opaque nonce plus the separate attempt number is enough for event
    # correlation; the stage's private ID also contains the image path.
    return request_id[-1], request_id[2]


def _run_stage(
    *,
    image_id: int,
    row: Row,
    stage_index: int,
    stage: Any,
    inspect_stage: Callable,
    execute_stage: Callable,
    services: Any,
    config: Mapping[str, Any],
    emitter: _Emitter,
    stop: Any,
    defer_transformation: bool = False,
    resume: Any = None,
) -> tuple[StageResult, bool] | WorkRequired:
    image_path = Path(row[0])
    generation = row[5]
    admission = row[4]
    bit = 1 << stage_index
    _, _, work, bypass, _, _ = row
    known_excluded_llm = stage.uses_llm and admission is Admission.KNOWN_EXCLUDED
    inference_allowed = not known_excluded_llm
    if known_excluded_llm and work & bit and not bypass & bit:
        return StageResult(stage.name, "skipped", reason_code="budget_excluded"), False

    previous_transform_callback = getattr(services, "on_transform_started", None)
    transform_started = False

    def mark_transform() -> None:
        nonlocal transform_started
        if transform_started:
            return
        transform_started = True
        emitter.emit(
            "transform_started",
            image_id=image_id,
            stage=stage.name,
            generation=generation,
            admission=admission,
        )

    services.on_transform_started = mark_transform
    try:
        # A preserved continuation is driven from where it stopped; only a
        # fresh stage runs its own authoritative inspection.
        step = (
            resume
            if resume is not None
            else inspect_stage(
                image_path, config, services, inference_allowed=inference_allowed
            )
        )
        if known_excluded_llm and isinstance(step, WorkRequired):
            step = Terminal(
                StageResult(stage.name, "skipped", reason_code="budget_excluded")
            )
        if not (
            known_excluded_llm
            and isinstance(step, Terminal)
            and step.result.status == "skipped"
            and step.result.reason_code == "budget_excluded"
        ):
            emitter.emit(
                "stage_evaluated",
                image_id=image_id,
                stage=stage.name,
                generation=generation,
                admission=admission,
            )
        if isinstance(step, Terminal):
            result = step.result
        elif isinstance(step, WorkRequired):
            if step.stage != stage.name:
                raise ValueError("stage continuation identity mismatch")
            if defer_transformation:
                # Deferring inspection is finished: the continuation is returned
                # untouched, before `start_or_resume` can turn it into a request.
                # The caller keeps it and runs it once this stage has capacity.
                return step
            if stop is not None and stop.signum is not None:
                return StageResult(
                    stage.name, "skipped", reason_code="interrupted"
                ), False

            def request_started(request: Request) -> None:
                request_nonce, attempt = _request_metadata(request)
                emitter.emit(
                    "provider_request_started",
                    image_id=image_id,
                    stage=stage.name,
                    generation=generation,
                    admission=admission,
                    request_id=request_nonce,
                    attempt_number=attempt,
                    is_validation_retry=attempt > 0,
                )

            def request_result(request: Request, response: ProviderResult) -> None:
                request_nonce, attempt = _request_metadata(request)
                emitter.emit(
                    "provider_request_result",
                    image_id=image_id,
                    stage=stage.name,
                    generation=generation,
                    admission=admission,
                    request_id=request_nonce,
                    attempt_number=attempt,
                    is_validation_retry=attempt > 0,
                    disposition="failed" if response.error_category else "completed",
                    error_category=response.error_category,
                )

            result = drive(
                stage,
                step,
                services,
                start_or_resume=execute_stage,
                on_provider_request=request_started,
                on_provider_result=request_result,
                defer_transformation=defer_transformation,
            )
        else:
            raise TypeError("invalid stage inspection result")
        if not isinstance(result, StageResult) or result.stage != stage.name:
            raise TypeError("invalid stage terminal result")
        return result, False
    except PublicationRefused:
        # No file was replaced: the stage is interrupted, not failed.
        return StageResult(stage.name, "skipped", reason_code="interrupted"), False
    except StateStopped:
        if stop is not None and stop.signum is not None:
            return StageResult(stage.name, "skipped", reason_code="interrupted"), False
        return (
            StageResult(
                stage.name,
                "failed",
                error_category="internal",
                message="Stage execution failed",
            ),
            True,
        )
    except Exception:  # noqa: BLE001 - unexpected stage faults abort the coordinator
        return (
            StageResult(
                stage.name,
                "failed",
                error_category="internal",
                message="Stage execution failed",
            ),
            True,
        )
    finally:
        services.on_transform_started = previous_transform_callback


def _execute_image(
    *,
    image_id: int,
    row: Row,
    resolved_stages: tuple[tuple[Any, Callable, Callable], ...],
    config: Mapping[str, Any],
    base_services: Any,
    memory_pool: MemoryStoragePool,
    cwd: Path,
    stop: Any,
    observe_stop: Callable[[], None],
    emitter: _Emitter,
    policy: str,
    read_envelope: Callable[[bytes], Any],
) -> tuple[ImageExecutionResult, str | None]:
    image_path = Path(row[0])
    admission = row[4]
    generation = row[5]
    stage_names = tuple(stage.name for stage, _, _ in resolved_stages)
    needs_state = any(name in {"desc", "json"} for name in stage_names)
    diagnostics: list[str] = []
    state = None

    def state_diagnostic(operation: str) -> None:
        diagnostics.append(operation)
        emitter.emit(
            "state_diagnostic",
            image_id=image_id,
            error_category=operation,
            reason_code=operation,
        )

    if needs_state:
        try:
            state = StateService.select(
                config.get("state", {}).get("directory"),
                cwd,
                image_path,
                stop=stop,
                memory_pool=memory_pool,
                on_diagnostic=state_diagnostic,
            )
        except StateStopped:
            if stop is not None and stop.signum is not None:
                observe_stop()
                return (
                    _not_attempted(
                        image_id,
                        image_path,
                        admission,
                        stage_names,
                        generation,
                        "interrupted",
                        emitter,
                        interrupted_by=stop.signum,
                    ),
                    None,
                )
            raise

    stage_services = SimpleNamespace(
        artifacts=getattr(base_services, "artifacts", None),
        provider_factory=getattr(base_services, "provider_factory", None),
        state=state,
        stop=stop,
    )
    actual_results: list[StageResult] = []
    outcomes: list[StageOutcome] = []
    abort_cause = None
    remaining_reason = None

    try:
        for stage_index, (stage, inspect_stage, execute_stage) in enumerate(
            resolved_stages
        ):
            if stop is not None and stop.signum is not None:
                observe_stop()
                remaining_reason = "interrupted"
                break
            if remaining_reason is not None:
                break
            result, fatal = _run_stage(
                image_id=image_id,
                row=row,
                stage_index=stage_index,
                stage=stage,
                inspect_stage=inspect_stage,
                execute_stage=execute_stage,
                services=stage_services,
                config=config,
                emitter=emitter,
                stop=stop,
            )
            # Sequential execution never defers, so a WorkRequired cannot occur.
            assert not isinstance(result, WorkRequired)
            actual_results.append(result)
            disposition = _disposition(result)
            outcome = StageOutcome(stage.name, disposition, result, result.reason_code)
            outcomes.append(outcome)
            emitter.emit(
                "stage_terminal",
                image_id=image_id,
                stage=stage.name,
                generation=generation,
                admission=admission,
                disposition=disposition,
                reason_code=result.reason_code,
                publication_confirmed=result.status == "completed",
                error_category=result.error_category,
            )

            if stop is not None and stop.signum is not None:
                observe_stop()
                remaining_reason = "interrupted"
                break
            if fatal:
                abort_cause = "internal_error"
                remaining_reason = "batch_aborted"
                emitter.emit("abort", cause=abort_cause)
                break
            if result.status == "failed":
                if policy == "stop":
                    remaining_reason = "stage_not_run_after_failure"
                    break
                if policy == "abort":
                    abort_cause = "stage_failure"
                    remaining_reason = "stage_not_run_after_failure"
                    emitter.emit("abort", cause=abort_cause)
                    break

        if remaining_reason is not None:
            next_index = len(outcomes)
            for stage, _, _ in resolved_stages[next_index:]:
                outcomes.append(
                    StageOutcome(stage.name, "not_attempted", None, remaining_reason)
                )
                emitter.emit(
                    "stage_terminal",
                    image_id=image_id,
                    stage=stage.name,
                    generation=generation,
                    admission=admission,
                    disposition="not_attempted",
                    reason_code=remaining_reason,
                    publication_confirmed=False,
                )

        pipeline = PipelineResult(
            image_path,
            tuple(actual_results),
            stop.signum if stop is not None else None,
        )
        if state is not None:
            accumulate_categories(
                pipeline,
                state,
                enabled=config.get("state", {}).get("accumulate_categories", True),
                read_envelope=read_envelope,
                stop=stop,
                on_diagnostic=state_diagnostic,
            )
    finally:
        if state is not None:
            state.close()

    state_outcome = "diagnostic" if diagnostics else "closed"
    emitter.emit(
        "image_finalized",
        image_id=image_id,
        state_outcome=state_outcome if needs_state else "not_required",
    )
    return (
        ImageExecutionResult(
            image_path,
            admission,
            tuple(outcomes),
            pipeline,
            state_outcome if needs_state else "not_required",
            tuple(diagnostics),
        ),
        abort_cause,
    )


class ChildProvider:
    """Own exactly one disposable transport child per admitted request.

    Credentials travel only in the private framed payload on stdin; never in
    argv, logs or files. The child runs in its own session so terminal-generated
    group signals cannot reach it, and the actor terminates and reaps it on
    stop, deadline expiry, or a malformed result. Every pipe operation is bounded
    by the request deadline, so a stalled child cannot block the actor forever.
    """

    def __init__(
        self, stop: Any = None, *, cancelled: Callable[[], bool] | None = None
    ) -> None:
        self.stop = stop
        self._cancelled = cancelled
        self._lock = threading.Lock()
        self._cleanup_lock = threading.Lock()
        self._process: subprocess.Popen | None = None
        self._deadline: float | None = None
        self._exhausted = False
        self._unreaped = False
        self._helper_threads: set[threading.Thread] = set()
        self._cleanup_in_progress = False
        self._startup_allowance = CHILD_STARTUP_ALLOWANCE_SECONDS

    @property
    def cleanup_complete(self) -> bool:
        """Whether this provider owns no process, helper, or cleanup in flight."""
        with self._lock:
            return (
                self._process is None
                and not self._helper_threads
                and not self._unreaped
                and not self._cleanup_in_progress
            )

    def _is_cancelled(self) -> bool:
        return (self.stop is not None and self.stop.signum is not None) or (
            self._cancelled is not None and self._cancelled()
        )

    def _timed_out(self) -> bool:
        return self._deadline is not None and monotonic() >= self._deadline

    def _portable_io(self) -> bool:
        """Whether this platform can do readiness-checked, bounded pipe I/O."""
        return os.name != "nt"

    def _wait(self, stream: Any, writing: bool) -> bool:
        """Wait until `stream` is ready for `writing`, bounded by the deadline.

        Poll cancellation as well as the deadline; closing a descriptor from
        another thread does not necessarily wake an active select. Readiness
        alone is never trusted: callers still retry on
        `BlockingIOError`, so a race between "ready" and "would block" cannot
        turn into an unbounded wait.
        """
        while True:
            if self._is_cancelled():
                return False
            deadline = self._deadline
            if deadline is None:
                return True
            remaining = deadline - monotonic()
            if remaining <= 0:
                self._exhausted = True
                return False
            try:
                wait_for = min(remaining, CHILD_CANCEL_POLL_SECONDS)
                if writing:
                    _, ready, _ = select.select([], [stream], [], wait_for)
                else:
                    ready, _, _ = select.select([stream], [], [], wait_for)
            except (OSError, ValueError):
                return False
            if ready:
                return True

    def _write_all(self, stream: Any, data: bytes) -> bool:
        """Write one whole frame, bounded by the deadline in both directions.

        Each chunk is at most `CHILD_READ_CHUNK` and is retried when the pipe
        reports it would block, so a writable-but-full pipe cannot stall the
        actor past its deadline.
        """
        view = memoryview(data)
        try:
            fd = stream.fileno()
            # Readiness only says that *some* bytes fit. A blocking write of a
            # larger chunk can still wait for the rest, so put this disposable
            # child pipe in non-blocking mode before every os.write.
            os.set_blocking(fd, False)
        except (AttributeError, OSError, ValueError):
            return False
        while view:
            if not self._wait(stream, writing=True):
                return False
            try:
                written = os.write(fd, view[:CHILD_READ_CHUNK])
            except (BlockingIOError, InterruptedError):
                continue
            except (OSError, ValueError):
                return False
            if written <= 0:
                return False
            view = view[written:]
        return True

    def _read_exact(self, stream: Any, count: int) -> bytes | None:
        """Read exactly `count` bytes or give up at the deadline.

        Readiness is bounded per chunk, so a child that never writes (or writes
        a short frame) is classified as a timeout instead of hanging the actor.
        End-of-file is reported as short input, which the caller classifies
        using the deadline rather than as a timeout by itself.
        """
        chunks = []
        remaining = count
        while remaining:
            if not self._wait(stream, writing=False):
                return None
            try:
                chunk = os.read(stream.fileno(), min(remaining, CHILD_READ_CHUNK))
            except (BlockingIOError, InterruptedError):
                continue
            except (OSError, ValueError):
                return None
            if not chunk:
                return None
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _exchange(self, frame: bytes) -> bytes | None:
        process = self._process
        if process is None or process.stdin is None or process.stdout is None:
            return None
        if not self._portable_io():
            # Windows pipes are not selectable in any direction, so the whole
            # exchange runs on a helper thread bounded by the deadline.
            return self._exchange_threaded(process, frame)
        # Deadline-bounded in both directions on POSIX pipes.
        try:
            if not self._write_all(process.stdin, frame):
                return None
            process.stdin.flush()
            process.stdin.close()
        except (OSError, ValueError):
            return None
        header = self._read_exact(process.stdout, 4)
        if header is None:
            return None
        try:
            size = validate_frame_size(int.from_bytes(header, "big"))
        except FrameError:
            return None
        body = self._read_exact(process.stdout, size) if size else b""
        if body is None:
            return None
        return header + body

    def _exchange_threaded(self, process: Any, frame: bytes) -> bytes | None:
        """Run the whole exchange on a helper thread; give up at the deadline.

        Used where a pipe cannot be polled. Neither the write nor the read may
        run on the stage actor there, so both happen on this thread. The thread
        may outlive the call: `terminate()` kills the child, which unblocks it.
        """
        outcome: dict[str, bytes | None] = {}
        finished = threading.Event()

        def exchange() -> None:
            try:
                process.stdin.write(frame)
                process.stdin.flush()
                process.stdin.close()
                header = process.stdout.read(4)
                if not header or len(header) != 4:
                    return
                try:
                    size = validate_frame_size(int.from_bytes(header, "big"))
                except FrameError:
                    return
                body = process.stdout.read(size) if size else b""
                if body is None or len(body) != size:
                    return
                outcome["frame"] = header + body
            except (OSError, ValueError):
                return
            finally:
                # Completion is not termination: cleanup owns this handle until
                # terminate() joins the helper and confirms it is no longer alive.
                finished.set()

        worker = threading.Thread(
            target=exchange, name="image-clarus-pipe-exchange", daemon=True
        )
        # Register and start while holding the same lock `terminate()` uses for
        # its helper snapshot. A shutdown cannot join a thread in the interval
        # after registration but before `start()` makes it joinable.
        with self._lock:
            self._helper_threads.add(worker)
            try:
                worker.start()
            except Exception:  # noqa: BLE001 - failed helper launch
                # start() can fail before the Thread is joinable. Remove that
                # never-started handle while still serialized with terminate().
                self._helper_threads.discard(worker)
                return None
            except BaseException:
                # Preserve fatal exceptions, but never strand an unjoinable
                # registration that cleanup would later try to join.
                self._helper_threads.discard(worker)
                raise
        while True:
            if finished.wait(0.01):
                return outcome.get("frame")
            deadline = self._deadline
            if deadline is not None and monotonic() >= deadline:
                self._exhausted = True
                return None

    def call(self, request: Request) -> ProviderResult:
        payload = request.private_payload
        provider = payload.get("provider") or {}
        timeout = (
            provider.get("timeout_seconds", 60) if isinstance(provider, dict) else 60
        )
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            return ProviderResult(request.request_id, error_category="configuration")
        if self._is_cancelled():
            return ProviderResult(request.request_id, error_category="interrupted")
        self._exhausted = False
        self._unreaped = False
        try:
            frame = encode_frame(
                {
                    "payload": {
                        "provider": payload.get("provider"),
                        "model": payload.get("model"),
                        "operation": request.operation,
                        "arguments": payload.get("arguments"),
                    }
                }
            )
        except FrameError:
            return ProviderResult(request.request_id, error_category="configuration")
        try:
            process = subprocess.Popen(
                [sys.executable, "-m", "image_clarus.provider_worker"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                shell=False,
                start_new_session=True,
            )
        except (OSError, ValueError):
            return ProviderResult(
                request.request_id, error_category="provider_unavailable"
            )
        with self._lock:
            self._process = process
            self._deadline = monotonic() + float(timeout) + self._startup_allowance
        # Register-then-recheck: cancellation that won the spawn race reaps this child.
        if self._is_cancelled():
            self.terminate()
            category = "provider_unavailable" if self._unreaped else "interrupted"
            return ProviderResult(request.request_id, error_category=category)
        cleanup_failed = False
        try:
            raw = self._exchange(frame)
            timed_out = raw is None and (self._timed_out() or self._exhausted)
            stopped = self._is_cancelled()
        finally:
            self.terminate()
            cleanup_failed = self._unreaped
            with self._lock:
                self._deadline = None
        if cleanup_failed:
            return ProviderResult(
                request.request_id, error_category="provider_unavailable"
            )
        if raw is None:
            if stopped:
                return ProviderResult(request.request_id, error_category="interrupted")
            category = "network_timeout" if timed_out else "provider_unavailable"
            return ProviderResult(request.request_id, error_category=category)
        try:
            result = decode_frame(raw)
        except FrameError:
            return ProviderResult(
                request.request_id, error_category="provider_unavailable"
            )
        if not isinstance(result, dict):
            return ProviderResult(
                request.request_id, error_category="provider_unavailable"
            )
        category = result.get("category")
        content = result.get("content")
        if category is not None:
            if not isinstance(category, str):
                return ProviderResult(
                    request.request_id, error_category="provider_unavailable"
                )
            return ProviderResult(request.request_id, error_category=category)
        if not isinstance(content, str):
            return ProviderResult(
                request.request_id, error_category="provider_unavailable"
            )
        return ProviderResult(request.request_id, content=content)

    def terminate(self) -> None:
        """Kill and reap the registered child; never leave it unowned.

        The reap is bounded: a child whose pipe is still held by a helper thread
        may not become reapable immediately, and the actor must never wait on it
        longer than the reap allowance.
        """
        with self._cleanup_lock:
            with self._lock:
                self._cleanup_in_progress = True
                process = self._process
                helpers = tuple(self._helper_threads)
            if process is not None:
                try:
                    if process.poll() is None:
                        process.kill()
                except OSError:
                    pass
                # Reap before closing: a stream another thread is blocked in
                # cannot be closed without waiting for that thread.
                reaped = False
                try:
                    process.wait(timeout=CHILD_REAP_ALLOWANCE_SECONDS)
                    reaped = True
                except (subprocess.TimeoutExpired, OSError):
                    pass
                for stream in (process.stdin, process.stdout):
                    try:
                        if stream is not None and not stream.closed:
                            stream.close()
                    except (OSError, ValueError):
                        pass
                if reaped:
                    with self._lock:
                        if self._process is process:
                            self._process = None
                        self._unreaped = False
                else:
                    with self._lock:
                        self._unreaped = True
            for helper in helpers:
                helper.join(timeout=CHILD_REAP_ALLOWANCE_SECONDS)
            with self._lock:
                alive_helpers = {
                    thread for thread in self._helper_threads if thread.is_alive()
                }
                self._helper_threads.intersection_update(alive_helpers)
                if alive_helpers:
                    self._unreaped = True
                elif self._process is None:
                    self._unreaped = False
                self._cleanup_in_progress = False


class _PendingRequest:
    """One admitted provider request that is outstanding for its stage.

    The request runs on its own transport thread while the owning actor keeps
    servicing confirmations. The actor alone decides what the result means, so
    this object carries no stage decision, only the transport result and the
    completion signal.
    """

    __slots__ = (
        "cancelled",
        "capacity_released",
        "cleanup_complete",
        "consumed",
        "done",
        "fatal_error",
        "image_id",
        "key",
        "provider",
        "request",
        "result",
        "result_reported",
        "retired",
        "started",
        "thread",
    )

    def __init__(
        self,
        key: tuple,
        image_id: int,
        request: Request,
        provider: ChildProvider | None = None,
    ):
        self.key = key
        self.image_id = image_id
        self.request = request
        self.provider = provider
        self.thread: threading.Thread | None = None
        self.done = threading.Event()
        self.result: ProviderResult | None = None
        self.cleanup_complete = False
        self.cancelled = False
        self.capacity_released = False
        self.result_reported = False
        self.consumed = False
        self.retired = False
        self.started = False
        self.fatal_error: str | None = None


class _RequestLedger:
    """Request-keyed per-stage capacity and transport ownership registry."""

    def __init__(
        self, limits: Mapping[str, int], condition: threading.Condition, *, stop=None
    ):
        if any(type(value) is not int or value < 1 for value in limits.values()):
            raise ValueError("request limits must be positive integers")
        self.limits = dict(limits)
        self.condition = condition
        self.stop = stop
        self.pending: dict[tuple, _PendingRequest] = {}
        self.occupied = dict.fromkeys(self.limits, 0)
        self.live_attempt: dict[tuple, tuple] = {}
        self.completed: dict[str, deque[tuple]] = {
            name: deque() for name in self.limits
        }
        self.closed = False
        self.retired_keys: set[tuple] = set()

    def has_capacity(self, stage_name: str) -> bool:
        with self.condition:
            if stage_name not in self.limits:
                raise RuntimeError("unknown request-ledger stage")
            return (
                not self.closed and self.occupied[stage_name] < self.limits[stage_name]
            )

    def reserve(self, key: tuple, request: Request) -> _PendingRequest | None:
        if (
            not isinstance(key, tuple)
            or len(key) != 2
            or not isinstance(key[0], tuple)
            or len(key[0]) != 3
        ):
            raise RuntimeError("invalid provider request key")
        continuation, request_id = key
        image_id, stage_name, generation = continuation
        if (
            type(image_id) is not int
            or image_id < 0
            or not isinstance(stage_name, str)
            or type(generation) is not int
            or generation < 0
            or not isinstance(request_id, tuple)
            or len(request_id) < 4
            or type(request_id[2]) is not int
            or request_id[2] < 0
            or not isinstance(request_id[-1], str)
            or not isinstance(request, Request)
            or request.request_id != request_id
        ):
            raise RuntimeError("provider request identity mismatch")
        with self.condition:
            if stage_name not in self.limits:
                raise RuntimeError("unknown request-ledger stage")
            if self.closed or (self.stop is not None and self.stop.signum is not None):
                return None
            if key in self.retired_keys:
                raise RuntimeError("retired provider request key reused")
            if key in self.pending or continuation in self.live_attempt:
                raise RuntimeError("duplicate live provider request")
            if self.occupied[stage_name] >= self.limits[stage_name]:
                return None
            pending = _PendingRequest(key, image_id, request)
            self.pending[key] = pending
            self.live_attempt[continuation] = key
            self.occupied[stage_name] += 1
            return pending

    def launch(self, pending: _PendingRequest) -> None:
        with self.condition:
            if self.pending.get(pending.key) is not pending or pending.started:
                raise RuntimeError("invalid request launch")
            if pending.provider is None:
                raise RuntimeError("request provider was not attached")
            provider = pending.provider
            if self.closed or (self.stop is not None and self.stop.signum is not None):
                pending.cancelled = True
                pending.result = ProviderResult(
                    pending.request.request_id, error_category="interrupted"
                )
                # No transport target has run, so no provider resource exists.
                pending.cleanup_complete = True
                pending.done.set()
                self.condition.notify_all()
                return

            def run_transport() -> None:
                try:
                    try:
                        pending.result = provider.call(pending.request)
                    except Exception:  # noqa: BLE001 - transport errors are request local
                        pending.result = ProviderResult(
                            pending.request.request_id,
                            error_category="provider_unavailable",
                        )
                    except BaseException:  # noqa: BLE001 - fatal transport infrastructure
                        pending.fatal_error = "provider transport failed"
                finally:
                    try:
                        provider.terminate()
                    except BaseException:  # noqa: BLE001 - ownership cannot be released
                        pending.fatal_error = "provider cleanup failed"
                    try:
                        pending.cleanup_complete = provider.cleanup_complete
                    except BaseException:  # noqa: BLE001 - ownership remains uncertain
                        pending.cleanup_complete = False
                        pending.fatal_error = (
                            pending.fatal_error or "provider cleanup failed"
                        )
                    if not pending.cleanup_complete:
                        pending.fatal_error = (
                            pending.fatal_error or "provider cleanup incomplete"
                        )
                    # Publish completion and wake waiters even if transport or
                    # cleanup crossed a BaseException boundary. Fatal requests
                    # keep their slot and ownership handles until shutdown.
                    pending.done.set()
                    with self.condition:
                        self.condition.notify_all()

            thread = threading.Thread(
                target=run_transport,
                name=f"image-clarus-provider-{pending.key[0][1]}",
                daemon=True,
            )
            pending.thread = thread
            pending.started = True
            try:
                # Registration-before-start is serialized with close/drain.
                thread.start()
            except Exception:  # noqa: BLE001 - failed transport thread start
                pending.started = False
                pending.thread = None
                pending.result = ProviderResult(
                    pending.request.request_id,
                    error_category="provider_unavailable",
                )
                # Thread.start failed before the transport target could run.
                pending.cleanup_complete = True
                pending.done.set()
            self.condition.notify_all()

    def poll_ready(self, stage_name: str) -> tuple[_PendingRequest, ...]:
        with self.condition:
            if stage_name not in self.limits:
                raise RuntimeError("unknown request-ledger stage")
            candidates = tuple(
                item
                for item in self.pending.values()
                if item.key[0][1] == stage_name and item.done.is_set()
            )
        ready = []
        for item in candidates:
            thread = item.thread
            if thread is not None:
                if not item.started:
                    raise RuntimeError("unstarted transport registered as complete")
                # done is published in the target's finally block before the
                # thread has fully returned. Never make the stage actor wait
                # for that final thread-exit window; a later timed poll will
                # observe it once it is no longer alive.
                if thread.is_alive():
                    continue
                thread.join()
            if item.provider is None:
                raise RuntimeError("request provider was not attached")
            try:
                item.provider.terminate()
                clean = item.provider.cleanup_complete
            except BaseException:  # noqa: BLE001 - ownership remains uncertain
                with self.condition:
                    item.fatal_error = item.fatal_error or "provider cleanup failed"
                raise RuntimeError("provider cleanup incomplete") from None
            with self.condition:
                if self.pending.get(item.key) is not item:
                    continue
                if not clean or item.fatal_error is not None:
                    item.fatal_error = item.fatal_error or "provider cleanup incomplete"
                    raise RuntimeError("provider cleanup incomplete")
                item.cleanup_complete = True
                if not item.capacity_released:
                    self.occupied[stage_name] -= 1
                    if self.occupied[stage_name] < 0:
                        raise RuntimeError("request capacity underflow")
                    item.capacity_released = True
                    self.completed[stage_name].append(item.key)
                    self.condition.notify_all()
                ready.append(item)
        return tuple(ready)

    def accept(self, pending: _PendingRequest) -> ProviderResult | None:
        continuation, _ = pending.key
        stage_name = continuation[1]
        with self.condition:
            if self.closed or (self.stop is not None and self.stop.signum is not None):
                return None
            if self.pending.get(pending.key) is not pending:
                return None
            if self.live_attempt.get(continuation) != pending.key:
                raise RuntimeError("request owner registry mismatch")
            if not pending.capacity_released or not pending.cleanup_complete:
                raise RuntimeError("request accepted before cleanup completion")
            if pending.consumed:
                return None
            if (
                pending.result is None
                or pending.result.request_id != pending.request.request_id
            ):
                raise RuntimeError("provider result identity mismatch")
            pending.consumed = True
            if stage_name in self.completed:
                try:
                    self.completed[stage_name].remove(pending.key)
                except ValueError:
                    pass
            return pending.result

    def close(self) -> tuple[_PendingRequest, ...]:
        with self.condition:
            self.closed = True
            for item in self.pending.values():
                item.cancelled = True
            snapshot = tuple(self.pending.values())
            self.condition.notify_all()
            return snapshot

    def cancel_and_join(self, pending: _PendingRequest) -> None:
        pending.cancelled = True
        if pending.provider is None:
            raise RuntimeError("request provider was not attached")
        cleanup_failed = False
        try:
            pending.provider.terminate()
        except BaseException:  # noqa: BLE001 - ownership remains uncertain
            pending.fatal_error = pending.fatal_error or "provider cleanup failed"
            cleanup_failed = True
        thread = pending.thread
        if thread is not None and pending.started:
            thread.join()
        try:
            pending.provider.terminate()
            clean = pending.provider.cleanup_complete
        except BaseException:  # noqa: BLE001 - ownership remains uncertain
            pending.fatal_error = pending.fatal_error or "provider cleanup failed"
            clean = False
        with self.condition:
            if not clean or cleanup_failed:
                pending.fatal_error = (
                    pending.fatal_error or "provider cleanup incomplete"
                )
            else:
                pending.cleanup_complete = True
            pending.result = pending.result or ProviderResult(
                pending.request.request_id, error_category="interrupted"
            )
            # Cancellation also has to wake waiters when cleanup is fatal; the
            # retained slot and pending handle prevent unsafe result acceptance.
            pending.done.set()
            self.condition.notify_all()
        if not clean or cleanup_failed:
            raise RuntimeError("provider cleanup incomplete")

    def retire(self, pending: _PendingRequest) -> None:
        with self.condition:
            if pending.retired:
                return
            if not pending.capacity_released or not pending.cleanup_complete:
                raise RuntimeError("cannot retire live request resources")
            if not (pending.consumed or pending.cancelled):
                raise RuntimeError("cannot retire an unobserved request result")
            if self.pending.get(pending.key) is pending:
                del self.pending[pending.key]
            self.retired_keys.add(pending.key)
            continuation = pending.key[0]
            if self.live_attempt.get(continuation) == pending.key:
                del self.live_attempt[continuation]
            pending.retired = True

    def drain(self) -> None:
        self.close()
        while True:
            with self.condition:
                snapshot = tuple(self.pending.values())
            if not snapshot:
                return
            for pending in snapshot:
                self.cancel_and_join(pending)
                if not pending.capacity_released:
                    # Clean cancelled attempts still release their reserved slot.
                    self.poll_ready(pending.key[0][1])
                if pending.consumed or pending.cancelled:
                    self.retire(pending)


class _ImageJob:
    """Per-image job state shared by the actor that owns it and the coordinator."""

    __slots__ = (
        "aborted",
        "confirmations",
        "finished",
        "image_id",
        "image_path",
        "outcomes",
    )

    def __init__(self, image_id: int, image_path: str, confirmations: int = 0) -> None:
        self.image_id = image_id
        self.image_path = image_path
        # Predicted earlier-stage bypasses still requiring authoritative
        # confirmation. These are never terminal outcomes.
        self.confirmations = confirmations
        self.outcomes: list[StageOutcome] = []
        self.finished = False
        self.aborted = False


@dataclass
class _ActorLane:
    drivers: dict[tuple[int, str, int], StageDriver]
    response_ready: deque[tuple]
    request_ready: deque[tuple[int, str, int]]
    deferred_work: deque[tuple[int, str, int]]
    lane_cursor: int = 0
    ingress_turn: int = 0
    queued_responses: set[tuple] = field(default_factory=set)
    queued_requests: set[tuple[int, str, int]] = field(default_factory=set)
    queued_deferred: set[tuple[int, str, int]] = field(default_factory=set)
    stage_faults: dict[tuple[int, str, int], list[bool]] = field(default_factory=dict)


class _ConcurrentCoordinator:
    """One serial stage actor with independently pending provider requests."""

    def __init__(
        self,
        *,
        plan: Plan,
        emitter: _Emitter,
        stop: Any,
        config: Mapping[str, Any],
        cwd: Path,
        memory_pool: MemoryStoragePool,
        policy: str,
        gate: PublicationGate,
        base_services: Any,
        read_envelope: Callable[[bytes], Any],
        override: tuple[Callable, Callable] | None,
    ) -> None:
        self.plan = plan
        self.emitter = emitter
        self.stop = stop
        self.config = config
        self.cwd = cwd
        self.memory_pool = memory_pool
        self.policy = policy
        self.gate = gate
        self.base_services = base_services
        self.read_envelope = read_envelope
        self.stages = plan.stages
        self.stage_names = tuple(stage.name for stage in plan.stages)
        self._override = override
        self._condition = threading.Condition()
        request_limits = {
            stage.name: config.get("stages", {})
            .get(stage.name, {})
            .get("max_concurrent_requests", 1)
            for stage in self.stages
            if stage.uses_llm
        }
        self._request_ledger = _RequestLedger(
            request_limits, self._condition, stop=stop
        )
        self._queues: dict[str, deque[int]] = {
            name: deque() for name in self.stage_names
        }
        self._lanes = {
            index: _ActorLane({}, deque(), deque(), deque())
            for index in range(len(self.stage_names))
        }
        self._queued: set[int] = set()
        self._active: set[int] = set()
        self._owners: dict[int, int] = {}
        self._finalized: dict[int, ImageExecutionResult] = {}
        self._finalizing: set[int] = set()
        self._finalizer_threads: set[threading.Thread] = set()
        self._finalization_fallback: set[int] = set()
        self._jobs: dict[int, _ImageJob] = {}
        self._children: dict[int, ChildProvider] = {}

        self._services: dict[int, Any] = {}
        self._abort_cause: str | None = None
        self._stopping_cause: str | None = None
        self._stop_emitted = False
        self._closed = False
        self._actor_error = False
        self._drain_timeout: float | None = None
        self._threads: list[threading.Thread] = []
        self._transport_threads: set[threading.Thread] = set()
        for index in range(len(self.stage_names)):
            self._threads.append(
                threading.Thread(
                    target=self._run_thread,
                    args=(index,),
                    name=f"image-clarus-stage-{self.stage_names[index]}",
                    daemon=True,
                )
            )

    # -- shared coordinator state ----------------------------------------

    def _observe_stop(self) -> None:
        if self.stop is None or self.stop.signum is None:
            return
        with self._condition:
            if not self._stop_emitted:
                self._stop_emitted = True
                self.emitter.emit("stop", signal=self.stop.signum)

    def _close_dispatch(self, cause: str) -> None:
        """Close dispatch and settle queued work; never active work.

        A queued image cannot be picked up once an actor stops draining, so it
        can be settled here exactly once. Active work is deliberately left
        alone: its actor is still inside a provider request or an admitted
        publication, and only its own real result may become terminal. The
        actor that observes the closed dispatch marks its own operation.
        """
        with self._condition:
            # Linearize publication admission with dispatch closure. Work that
            # already passed `begin()` remains protected and drains normally;
            # no inference completing after this point can start a new write.
            self.gate.stop()
            self._closed = True
            self._request_ledger.close()
            if cause in {"signal", "interrupted"} and self._abort_cause is None:
                self._stopping_cause = "interrupted"
            elif cause == "publication_refused":
                if self._abort_cause is None:
                    self._abort_cause = "publication_refused"
            elif cause == "stage_failure" and self._abort_cause is None:
                self._abort_cause = "stage_failure"
            elif cause == "internal_error":
                self._abort_cause = "internal_error"
                self.emitter.emit("abort", cause="internal_error")
            self._settle_queued_locked()
            self._condition.notify_all()

    def _settle_queued_locked(self) -> None:
        """Caller holds the condition: not-attempted facts for queued work."""
        for name in self.stage_names:
            while self._queues[name]:
                queued = self._queues[name].popleft()
                self._queued.discard(queued)
                job = self._jobs.get(queued)
                if job is None or queued in self._finalized:
                    continue
                self._stop_unstarted_locked(job, reason=self._settle_reason())

    def _settle_reason(self) -> str:
        """The interruption cause that applies to work which never started."""
        if self._abort_cause is not None:
            return "batch_aborted"
        return "interrupted"

    def _dispatch_closed(self) -> bool:
        with self._condition:
            return self._closed

    def _interrupting(self) -> bool:
        """Caller may hold the condition: no new work may start."""
        return self._closed or self._abort_cause is not None or self._stopping()

    def _stopping(self) -> bool:
        """Interruption by signal, independent of publication admission."""
        return self._stopping_cause is not None or (
            self.stop is not None and self.stop.signum is not None
        )

    def _enqueue(self, stage_index: int, image_id: int) -> bool:
        with self._condition:
            return self._offer(stage_index, image_id)

    def _offer(self, stage_index: int, image_id: int) -> bool:
        """Caller holds the condition; atomically hand ownership to a queue."""
        if self._closed:
            return False
        if image_id in self._queued or image_id in self._finalized:
            return False
        # Transfer, never duplicate: an image is either queued or active.
        self._active.discard(image_id)
        self._owners[image_id] = stage_index
        self._queued.add(image_id)
        self._queues[self.stage_names[stage_index]].append(image_id)
        self._condition.notify_all()
        return True

    def _finish(self, image_id: int, result: ImageExecutionResult) -> None:
        with self._condition:
            self._finish_locked(image_id, result)

    def _finish_locked(self, image_id: int, result: ImageExecutionResult) -> None:
        if image_id in self._finalized:
            return
        self._finalized[image_id] = result
        self._owners.pop(image_id, None)
        self._active.discard(image_id)
        self._queued.discard(image_id)
        self._condition.notify_all()

    # -- seeding ----------------------------------------------------------

    def seed(self) -> None:
        """Seed predicted routes only after planning is complete."""
        with self._condition:
            self._seed_all()

    def _seed_all(self) -> None:
        for image_id, row in enumerate(self.plan.rows):
            target, confirmation = route(row, self.stages)
            if target is None:
                image_path = Path(row[0])
                self.emitter.emit(
                    "image_finalized", image_id=image_id, state_outcome="not_required"
                )
                self._finish_locked(
                    image_id,
                    ImageExecutionResult(
                        image_path,
                        row[4],
                        (),
                        PipelineResult(image_path, (), None),
                        "not_required",
                    ),
                )
                continue
            self._jobs[image_id] = _ImageJob(image_id, row[0], confirmation)
            # A predicted bypass is an unproven prerequisite, so the image starts
            # at the earliest stage that still owes an authoritative check: a
            # downstream stage must never run ahead of its unconfirmed upstream.
            origin = target
            for index in range(target):
                if confirmation & (1 << index):
                    origin = index
                    break
            self.emitter.emit(
                "routed", image_id=image_id, stage=self.stage_names[origin]
            )
            self._offer(origin, image_id)

    # -- actors -----------------------------------------------------------

    def _request_event(self, kind: str, pending: _PendingRequest, result=None) -> None:
        request = pending.request
        nonce, attempt = _request_metadata(request)
        values = {
            "image_id": pending.image_id,
            "stage": pending.key[0][1],
            "generation": pending.key[0][2],
            "admission": self.plan.rows[pending.image_id][4],
            "request_id": nonce,
            "attempt_number": attempt,
            "is_validation_retry": attempt > 0,
        }
        if result is not None:
            values.update(
                disposition="failed" if result.error_category else "completed",
                error_category=result.error_category,
            )
        self.emitter.emit(kind, **values)

    def _record_request_result(
        self, pending: _PendingRequest, result: ProviderResult
    ) -> None:
        with self._condition:
            if pending.result_reported:
                return
            pending.result_reported = True
        self._request_event("provider_request_result", pending, result)

    def _actor_step(
        self, stage_index: int, key: tuple[int, str, int], step: Any
    ) -> None:
        lane = self._lanes[stage_index]
        image_id = key[0]
        job = self._jobs[image_id]
        if isinstance(step, WorkRequired):
            if step.stage != self.stage_names[stage_index]:
                raise RuntimeError("stage continuation identity mismatch")
            if key not in lane.queued_deferred:
                lane.queued_deferred.add(key)
                lane.deferred_work.append(key)
        elif isinstance(step, Request):
            if key not in lane.queued_requests:
                lane.queued_requests.add(key)
                lane.request_ready.append(key)
        elif isinstance(step, Publish):
            try:
                acknowledgement = perform_publication(step, self._services[image_id])
            except PublicationRefused:
                del lane.drivers[key]
                lane.stage_faults.pop(key, None)
                self._not_attempted_image(job, "interrupted")
                return
            self._actor_step(
                stage_index,
                key,
                self._advance_driver(stage_index, key, acknowledgement),
            )
        elif isinstance(step, Terminal):
            name = self.stage_names[stage_index]
            result = step.result
            disposition = _disposition(result)
            job.outcomes.append(
                StageOutcome(name, disposition, result, result.reason_code)
            )
            self._emit_stage_terminal(
                image_id,
                name,
                key[2],
                self.plan.rows[image_id][4],
                disposition,
                reason=result.reason_code,
                error_category=result.error_category,
            )
            stage_callback_failed = lane.stage_faults.get(key, [False])[0]
            del lane.drivers[key]
            lane.stage_faults.pop(key, None)
            self._active.discard(image_id)
            if result.status == "failed":
                self._failed(
                    job,
                    result,
                    cause="internal_error" if stage_callback_failed else None,
                )
            else:
                self.forward(job)
        else:
            raise TypeError("invalid stage driver boundary")

    def _advance_driver(
        self,
        stage_index: int,
        key: tuple[int, str, int],
        result: ProviderResult | PublicationResult | None = None,
    ) -> Any:
        """Advance a continuation, attributing exceptions from its stage callback.

        Coordinator/protocol faults still escape to the actor-level abort path.
        Only an exception raised by the stage's own resume callback is an image
        failure and receives an ``internal`` stage result.
        """
        lane = self._lanes[stage_index]
        driver = lane.drivers[key]
        try:
            step = driver.advance(result)
        except BaseException:
            if not lane.stage_faults[key][0]:
                raise
            step = Terminal(
                StageResult(
                    key[1],
                    "failed",
                    error_category="internal",
                    message="Stage execution failed",
                )
            )
        return step

    def _actor_ingress(self, stage_index: int, image_id: int) -> None:
        name = self.stage_names[stage_index]
        job = self._jobs[image_id]
        row = self.plan.rows[image_id]
        services = self._services.get(image_id) or self._open_services(job)
        if services is None:
            return
        stage, inspect_stage, execute_stage = self._resolved()[stage_index]
        known_excluded_llm = stage.uses_llm and row[4] is Admission.KNOWN_EXCLUDED
        allowed = not known_excluded_llm
        _, _, work, bypass, _, _ = row
        bit = 1 << stage_index
        inspection_fault = False
        if known_excluded_llm and work & bit and not bypass & bit:
            initial = Terminal(
                StageResult(name, "skipped", reason_code="budget_excluded")
            )
        else:
            try:
                initial = inspect_stage(
                    Path(row[0]), self.config, services, inference_allowed=allowed
                )
            except PublicationRefused:
                self._not_attempted_image(job, "interrupted")
                return
            except Exception:  # noqa: BLE001 - worker inspection faults abort dispatch
                inspection_fault = True
                initial = Terminal(
                    StageResult(
                        name,
                        "failed",
                        error_category="internal",
                        message="Stage execution failed",
                    )
                )
        if known_excluded_llm and isinstance(initial, WorkRequired):
            initial = Terminal(
                StageResult(name, "skipped", reason_code="budget_excluded")
            )
        if not (
            known_excluded_llm
            and isinstance(initial, Terminal)
            and initial.result.status == "skipped"
            and initial.result.reason_code == "budget_excluded"
        ):
            self.emitter.emit(
                "stage_evaluated",
                image_id=image_id,
                stage=name,
                generation=row[5],
                admission=row[4],
            )
        if isinstance(initial, Terminal):
            result = initial.result
            disposition = _disposition(result)
            job.outcomes.append(
                StageOutcome(name, disposition, result, result.reason_code)
            )
            self._emit_stage_terminal(
                image_id,
                name,
                row[5],
                row[4],
                disposition,
                reason=result.reason_code,
                error_category=result.error_category,
            )
            self._active.discard(image_id)
            if result.status == "failed":
                self._failed(
                    job,
                    result,
                    cause="internal_error" if inspection_fault else None,
                )
            else:
                self.forward(job)
            return
        if not isinstance(initial, WorkRequired) or initial.stage != name:
            raise RuntimeError("invalid stage inspection result")
        key = (image_id, name, row[5])
        lane = self._lanes[stage_index]
        if key in lane.drivers:
            raise RuntimeError("duplicate live stage continuation")
        stage_fault = [False]

        def invoke_stage(context: Any, result: Any) -> Any:
            try:
                return execute_stage(context, result)
            except BaseException:
                stage_fault[0] = True
                raise

        driver = StageDriver(
            stage,
            initial,
            services,
            start_or_resume=invoke_stage,
            on_transform_started=lambda: self._emit_transform(job, name),
            on_provider_request=lambda request: None,
        )
        lane.stage_faults[key] = stage_fault
        lane.drivers[key] = driver
        if stage.uses_llm and not self._request_ledger.has_capacity(name):
            lane.deferred_work.append(key)
            lane.queued_deferred.add(key)
            return
        self._actor_step(stage_index, key, self._advance_driver(stage_index, key))

    def _emit_transform(self, job: _ImageJob, name: str) -> None:
        row = self.plan.rows[job.image_id]
        self.emitter.emit(
            "transform_started",
            image_id=job.image_id,
            stage=name,
            generation=row[5],
            admission=row[4],
        )

    def _actor_turn(self, stage_index: int) -> bool:
        """Perform at most one lane turn; all stage decisions stay actor-owned."""
        lane = self._lanes[stage_index]
        name = self.stage_names[stage_index]
        ready = (
            self._request_ledger.poll_ready(name)
            if self.stages[stage_index].uses_llm
            else ()
        )
        for pending in ready:
            if pending.key not in lane.queued_responses:
                lane.queued_responses.add(pending.key)
                lane.response_ready.append(pending.key)
        for offset in range(3):
            which = (lane.lane_cursor + offset) % 3
            if which == 0 and lane.response_ready:
                request_key = lane.response_ready.popleft()
                lane.queued_responses.discard(request_key)
                pending = self._request_ledger.pending.get(request_key)
                if pending is None:
                    continue
                result = self._request_ledger.accept(pending)
                if result is None:
                    continue
                self._record_request_result(pending, result)
                key = pending.key[0]
                driver = lane.drivers.get(key)
                if driver is None:
                    raise RuntimeError("response has no owning continuation")
                following = self._advance_driver(stage_index, key, result)
                self._request_ledger.retire(pending)
                if pending.thread is not None:
                    self._transport_threads.discard(pending.thread)
                self._children.pop(pending.image_id, None)
                self._actor_step(stage_index, key, following)
                lane.lane_cursor = (which + 1) % 3
                return True
            if which == 1 and lane.request_ready:
                key = lane.request_ready[0]
                driver = lane.drivers.get(key)
                if driver is None:
                    lane.request_ready.popleft()
                    lane.queued_requests.discard(key)
                    continue
                request = driver.current
                if not isinstance(request, Request):
                    raise RuntimeError("prepared request boundary changed")
                pending_key = (key, request.request_id)
                pending = self._request_ledger.reserve(pending_key, request)
                if pending is None:
                    continue
                lane.request_ready.popleft()
                lane.queued_requests.discard(key)
                transport = ChildProvider(self.stop, cancelled=self._dispatch_closed)
                pending.provider = transport
                self._children[pending.image_id] = transport
                driver.request_started(request)
                self._request_event("provider_request_started", pending)
                self._request_ledger.launch(pending)
                if pending.thread is not None:
                    self._transport_threads.add(pending.thread)
                lane.lane_cursor = (which + 1) % 3
                return True
            if which == 2:
                has_deferred = bool(lane.deferred_work)
                with self._condition:
                    has_fresh = bool(self._queues[name]) and not self._closed
                take_deferred = has_deferred and (
                    not has_fresh or lane.ingress_turn % 2 == 1
                )
                if take_deferred:
                    lane.ingress_turn += 1
                    key = lane.deferred_work[0]
                    driver = lane.drivers.get(key)
                    stage = self.stages[stage_index]
                    if driver is None:
                        lane.deferred_work.popleft()
                        lane.queued_deferred.discard(key)
                        continue
                    if stage.uses_llm and not self._request_ledger.has_capacity(name):
                        continue
                    lane.deferred_work.popleft()
                    lane.queued_deferred.discard(key)
                    self._actor_step(
                        stage_index, key, self._advance_driver(stage_index, key)
                    )
                    lane.lane_cursor = (which + 1) % 3
                    return True
                with self._condition:
                    # Closure and dequeue share this critical section. If close
                    # wins, it settles this job; if dequeue wins, ownership is
                    # transferred to this actor before close can settle queues.
                    image_id = None
                    if not self._closed and self._queues[name]:
                        candidate = self._queues[name].popleft()
                        self._queued.discard(candidate)
                        if candidate not in self._finalized:
                            self._owners[candidate] = stage_index
                            self._active.add(candidate)
                            image_id = candidate
                if image_id is not None:
                    lane.ingress_turn += 1
                    if self._interrupting():
                        self._finish_if_interrupted(self._jobs[image_id], stage_index)
                    else:
                        self._actor_ingress(stage_index, image_id)
                    lane.lane_cursor = (which + 1) % 3
                    return True
                if has_deferred:
                    key = lane.deferred_work[0]
                    driver = lane.drivers.get(key)
                    stage = self.stages[stage_index]
                    if driver is None:
                        lane.deferred_work.popleft()
                        lane.queued_deferred.discard(key)
                        continue
                    if stage.uses_llm and not self._request_ledger.has_capacity(name):
                        continue
                    lane.deferred_work.popleft()
                    lane.queued_deferred.discard(key)
                    self._actor_step(
                        stage_index, key, self._advance_driver(stage_index, key)
                    )
                    lane.lane_cursor = (which + 1) % 3
                    return True
        return False

    def _run_thread(self, stage_index: int) -> None:
        try:
            while True:
                self._observe_stop()
                if self._stopping():
                    self._close_dispatch("signal")
                if self._dispatch_closed():
                    self._settle_owned(stage_index)
                    return
                if self._actor_turn(stage_index):
                    continue
                with self._condition:
                    if self._closed and not self._lanes[stage_index].drivers:
                        return
                    self._condition.wait(timeout=0.01)
        except BaseException:  # noqa: BLE001 - stage actor failure is fatal
            with self._condition:
                self._actor_error = True
            self._close_dispatch("internal_error")
            self._settle_owned(stage_index)

    def _settle_owned(self, stage_index: int) -> None:
        lane = self._lanes[stage_index]
        for key in tuple(lane.drivers):
            job = self._jobs.get(key[0])
            if job is None:
                continue
            pending = next(
                (p for p in self._request_ledger.pending.values() if p.key[0] == key),
                None,
            )
            if pending is not None:
                try:
                    self._request_ledger.cancel_and_join(pending)
                    self._request_ledger.poll_ready(self.stage_names[stage_index])
                    pending.cancelled = True
                    pending.consumed = False
                    self._record_request_result(
                        pending,
                        ProviderResult(
                            pending.request.request_id, error_category="interrupted"
                        ),
                    )
                    self._request_ledger.retire(pending)
                    if pending.thread is not None:
                        self._transport_threads.discard(pending.thread)
                    self._children.pop(pending.image_id, None)
                except BaseException:  # noqa: BLE001 - retain fatal cleanup ownership
                    self._actor_error = True
            with self._condition:
                stage_name = key[1]
                if not any(outcome.stage == stage_name for outcome in job.outcomes):
                    generation = key[2]
                    job.outcomes.append(
                        StageOutcome(stage_name, "interrupted", None, "interrupted")
                    )
                    self._emit_stage_terminal(
                        job.image_id,
                        stage_name,
                        generation,
                        self.plan.rows[job.image_id][4],
                        "interrupted",
                        reason="interrupted",
                    )
                self._stop_unstarted_locked(job, reason=self._settle_reason())
            lane.drivers.pop(key, None)
            lane.stage_faults.pop(key, None)
        with self._condition:
            active = tuple(self._active)
        for image_id in active:
            if self._owners.get(image_id) != stage_index or image_id in self._finalized:
                continue
            if any(key[0] == image_id for key in lane.drivers):
                continue
            job = self._jobs.get(image_id)
            if job is not None:
                self._stop_unstarted_locked(job, reason=self._settle_reason())

    def _finish_if_interrupted(self, job: _ImageJob, stage_index: int) -> None:
        """Settle an image this actor took but could not keep running.

        Called when an actor gives up on an image it had already dequeued. The
        coordinator settles queued work, so a dequeued image is invisible to it
        and would otherwise hold a token forever.
        """
        with self._condition:
            if job.image_id in self._finalized:
                return
            if not self._interrupting():
                return
            # Queue state alone cannot identify ownership: the next actor may
            # already have dequeued the job. Only the currently assigned stage
            # may settle its in-flight work.
            if self._owners.get(job.image_id) != stage_index:
                return
            self._stop_unstarted_locked(job, reason=self._settle_reason())
        with self._condition:
            finalizer = next(
                (
                    thread
                    for thread in self._finalizer_threads
                    if thread.name == f"image-clarus-finalize-{job.image_id}"
                ),
                None,
            )
        if finalizer is not None:
            finalizer.join()

    def _resolved(self) -> tuple[tuple[Any, Callable, Callable], ...]:
        if self._override is not None:
            inspect_stage, execute_stage = self._override
            return tuple((stage, inspect_stage, execute_stage) for stage in self.stages)
        return _stage_functions(self.plan)

    def _open_services(self, job: _ImageJob) -> Any:
        row = self.plan.rows[job.image_id]
        image_path = Path(row[0])
        needs_state = any(name in {"desc", "json"} for name in self.stage_names)
        diagnostics: list[str] = []

        def state_diagnostic(operation: str) -> None:
            diagnostics.append(operation)
            self.emitter.emit(
                "state_diagnostic",
                image_id=job.image_id,
                error_category=operation,
                reason_code=operation,
            )

        state = None
        if needs_state:
            try:
                state = StateService.select(
                    self.config.get("state", {}).get("directory"),
                    self.cwd,
                    image_path,
                    stop=self.stop,
                    memory_pool=self.memory_pool,
                    on_diagnostic=state_diagnostic,
                )
            except StateStopped:
                if self.stop is not None and self.stop.signum is not None:
                    self._observe_stop()
                    self._not_attempted_image(job, "interrupted")
                else:
                    self._internal_error(job, self.stage_names[0])
                return None
        artifacts = getattr(self.base_services, "artifacts", None)
        services = SimpleNamespace(
            artifacts=GatedArtifacts(artifacts, self.gate)
            if artifacts is not None
            else None,
            provider_factory=getattr(self.base_services, "provider_factory", None),
            state=state,
            stop=self.stop,
        )
        services.diagnostics = diagnostics
        self._services[job.image_id] = services
        return services

    # -- forwarding, failures and finalization ----------------------------

    def forward(self, job: _ImageJob) -> None:
        """Hand the image to the next selected stage's own actor."""
        with self._condition:
            self._forward_locked(job)

    def _forward_locked(self, job: _ImageJob) -> None:
        image_id = job.image_id
        _, _, work, _, admission, generation = self.plan.rows[image_id]
        done = {outcome.stage for outcome in job.outcomes}
        # A predicted bypass is an obligation of its own stage actor until that
        # actor records the authoritative result; it is not a finished stage.
        pending = {
            index
            for index in range(len(self.stage_names))
            if job.confirmations & (1 << index) and self.stage_names[index] not in done
        }
        for index, name in enumerate(self.stage_names):
            if name in done:
                continue
            # Unconfirmed bypasses are dispatched to their owning actors first,
            # in registry order, exactly once each.
            if index in pending:
                if self._offer(index, image_id):
                    return
                self._stop_unstarted_locked(job)
                return
            stage = self.stages[index]
            if (
                stage.uses_llm
                and admission is Admission.KNOWN_EXCLUDED
                and work & (1 << index)
            ):
                job.outcomes.append(
                    StageOutcome(name, "skipped", None, "budget_excluded")
                )
                self._emit_stage_terminal(
                    image_id,
                    name,
                    generation,
                    admission,
                    "skipped",
                    reason="budget_excluded",
                )
                continue
            if self._offer(index, image_id):
                return
            self._stop_unstarted_locked(job)
            return
        self._finalize_locked(job)

    def _stop_unstarted_locked(
        self, job: _ImageJob, *, reason: str | None = None
    ) -> None:
        """Caller holds the condition: terminal facts for stages that never ran."""
        if reason is None:
            reason = self._settle_reason()
            disposition: StageDisposition = (
                "not_attempted" if reason == "batch_aborted" else "interrupted"
            )
        else:
            disposition = "interrupted" if reason == "interrupted" else "not_attempted"
        done = {outcome.stage for outcome in job.outcomes}
        _, _, _, _, admission, generation = self.plan.rows[job.image_id]
        for name in self.stage_names:
            if name in done:
                continue
            job.outcomes.append(StageOutcome(name, disposition, None, reason))
            self._emit_stage_terminal(
                job.image_id,
                name,
                generation,
                admission,
                disposition,
                reason=reason,
            )
        self._finalize_locked(job)

    def _emit_stage_terminal(
        self,
        image_id: int,
        name: str,
        generation: int,
        admission: Admission,
        disposition: str,
        *,
        reason: str | None = None,
        error_category: str | None = None,
    ) -> None:
        self.emitter.emit(
            "stage_terminal",
            image_id=image_id,
            stage=name,
            generation=generation,
            admission=admission,
            disposition=disposition,
            reason_code=reason,
            error_category=error_category,
            publication_confirmed=disposition == "completed",
        )

    def _failed(
        self, job: _ImageJob, result: StageResult, *, cause: str | None = None
    ) -> None:
        if cause is None and self.policy == "continue":
            self.forward(job)
            return
        with self._condition:
            self._failed_locked(job, result, cause)

    def _failed_locked(
        self, job: _ImageJob, result: StageResult, cause: str | None
    ) -> None:
        name = result.stage
        index = self.stage_names.index(name)
        for later in self.stage_names[index + 1 :]:
            job.outcomes.append(
                StageOutcome(
                    later, "not_attempted", None, "stage_not_run_after_failure"
                )
            )
            self.emitter.emit(
                "stage_terminal",
                image_id=job.image_id,
                stage=later,
                generation=self.plan.rows[job.image_id][5],
                admission=self.plan.rows[job.image_id][4],
                disposition="not_attempted",
                reason_code="stage_not_run_after_failure",
                publication_confirmed=False,
            )
        if cause is not None:
            job.aborted = True
            # Record why before closing, so unstarted work is reported as aborted.
            with self._condition:
                self._abort_cause = cause
            self._close_dispatch(cause)
        elif self.policy == "abort":
            job.aborted = True
            with self._condition:
                self._abort_cause = "stage_failure"
            self._close_dispatch("stage_failure")
        self._finalize_locked(job)

    def _internal_error(self, job: _ImageJob, name: str) -> None:
        result = StageResult(
            name,
            "failed",
            error_category="internal",
            message="Stage execution failed",
        )
        job.outcomes.append(StageOutcome(name, "failed", result, None))
        self.emitter.emit(
            "stage_terminal",
            image_id=job.image_id,
            stage=name,
            generation=self.plan.rows[job.image_id][5],
            admission=self.plan.rows[job.image_id][4],
            disposition="failed",
            error_category="internal",
            publication_confirmed=False,
        )
        for later in self.stage_names[self.stage_names.index(name) + 1 :]:
            job.outcomes.append(
                StageOutcome(later, "not_attempted", None, "batch_aborted")
            )
            self.emitter.emit(
                "stage_terminal",
                image_id=job.image_id,
                stage=later,
                generation=self.plan.rows[job.image_id][5],
                admission=self.plan.rows[job.image_id][4],
                disposition="not_attempted",
                reason_code="batch_aborted",
                publication_confirmed=False,
            )
        self._close_dispatch("internal_error")
        self._finalize(job)

    def _not_attempted_image(self, job: _ImageJob, reason: str) -> None:
        """Caller holds the condition or is the sole owner of the job."""
        with self._condition:
            self._stop_unstarted_locked(job, reason=reason)

    def _finalize(self, job: _ImageJob) -> None:
        with self._condition:
            self._finalize_locked(job)

    def _finalize_locked(self, job: _ImageJob) -> None:
        """Claim finalization once; run state I/O outside the condition."""
        image_id = job.image_id
        if image_id in self._finalized or image_id in self._finalizing:
            return
        self._finalizing.add(image_id)
        thread = threading.Thread(
            target=self._finalizer_entry,
            args=(job,),
            name=f"image-clarus-finalize-{image_id}",
            daemon=True,
        )
        self._finalizer_threads.add(thread)
        try:
            thread.start()
        except BaseException:  # noqa: BLE001 - retain ownership for shutdown fallback
            self._finalizer_threads.discard(thread)
            self._finalizing.discard(image_id)
            self._finalization_fallback.add(image_id)
            self._actor_error = True
            self._close_dispatch("internal_error")

    def _finalizer_entry(self, job: _ImageJob) -> None:
        try:
            self._finalize_claimed(job)
        except BaseException:  # noqa: BLE001 - finalizer failure is diagnostic-only
            self._actor_error = True
            image_id = job.image_id
            row = self.plan.rows[image_id]
            with self._condition:
                services = self._services.pop(image_id, None)
            if services is not None and getattr(services, "state", None) is not None:
                try:
                    services.state.close()
                except BaseException:  # noqa: BLE001, S110 - cleanup is best-effort after fatal finalizer fault
                    pass
            order = {name: index for index, name in enumerate(self.stage_names)}
            seen: dict[str, StageOutcome] = {}
            for outcome in job.outcomes:
                current = seen.get(outcome.stage)
                if current is None or current.disposition == "not_attempted":
                    seen[outcome.stage] = outcome
            outcomes = tuple(
                seen[name] for name in sorted(seen, key=lambda name: order[name])
            )
            results = tuple(
                outcome.result
                for outcome in outcomes
                if outcome.result is not None and outcome.disposition != "not_attempted"
            )
            result = ImageExecutionResult(
                Path(row[0]),
                row[4],
                outcomes,
                PipelineResult(
                    Path(row[0]), results, self.stop.signum if self.stop else None
                ),
                "diagnostic",
                ("finalization",),
            )
            try:
                self.emitter.emit(
                    "state_diagnostic",
                    image_id=image_id,
                    error_category="finalization",
                    reason_code="finalization",
                )
                self.emitter.emit(
                    "image_finalized", image_id=image_id, state_outcome="diagnostic"
                )
            except BaseException:  # noqa: BLE001 - diagnostic emission must not strand finalized ownership
                self._actor_error = True
            finally:
                with self._condition:
                    self._finalized[image_id] = result
                    self._finalizing.discard(image_id)
                    self._owners.pop(image_id, None)
                    self._active.discard(image_id)
                    self._queued.discard(image_id)
                    self._condition.notify_all()

    def _finalize_claimed(self, job: _ImageJob) -> None:
        image_id = job.image_id
        row = self.plan.rows[image_id]
        image_path = row[0]
        order = {name: index for index, name in enumerate(self.stage_names)}
        seen: dict[str, StageOutcome] = {}
        for outcome in job.outcomes:
            current = seen.get(outcome.stage)
            if current is None or current.disposition == "not_attempted":
                seen[outcome.stage] = outcome
        outcomes = tuple(
            seen[name] for name in sorted(seen, key=lambda name: order[name])
        )
        results = tuple(
            outcome.result
            for outcome in outcomes
            if outcome.result is not None and outcome.disposition != "not_attempted"
        )
        with self._condition:
            services = self._services.pop(image_id, None)
        diagnostics: tuple[str, ...] = ()
        state_outcome = "not_required"
        stop_signum = self.stop.signum if self.stop is not None else None
        try:
            if services is not None:
                accumulate_categories(
                    PipelineResult(image_path, results, stop_signum),
                    services.state,
                    enabled=self.config.get("state", {}).get(
                        "accumulate_categories", True
                    ),
                    read_envelope=self.read_envelope,
                    stop=self.stop,
                    on_diagnostic=lambda operation: self.emitter.emit(
                        "state_diagnostic",
                        image_id=image_id,
                        error_category=operation,
                        reason_code=operation,
                    ),
                )
                diagnostics = tuple(services.diagnostics)
                state_outcome = "diagnostic" if diagnostics else "closed"
        except Exception:  # noqa: BLE001 - optional state must not hide primary result
            state_outcome = "diagnostic"
            if "finalization" not in diagnostics:
                diagnostics += ("finalization",)
                self.emitter.emit(
                    "state_diagnostic",
                    image_id=image_id,
                    error_category="finalization",
                    reason_code="finalization",
                )
        finally:
            if services is not None and getattr(services, "state", None) is not None:
                try:
                    services.state.close()
                except Exception:  # noqa: BLE001 - close failure is diagnostic-only
                    state_outcome = "diagnostic"
                    if "finalization" not in diagnostics:
                        diagnostics += ("finalization",)
                        try:
                            self.emitter.emit(
                                "state_diagnostic",
                                image_id=image_id,
                                error_category="finalization",
                                reason_code="finalization",
                            )
                        except BaseException:  # noqa: BLE001 - diagnostics cannot block ownership cleanup
                            self._actor_error = True
        result = ImageExecutionResult(
            image_path,
            row[4],
            outcomes,
            PipelineResult(image_path, results, stop_signum),
            state_outcome,
            diagnostics,
        )
        try:
            self.emitter.emit(
                "image_finalized", image_id=image_id, state_outcome=state_outcome
            )
        except BaseException:  # noqa: BLE001 - reconcile despite observer failure
            self._actor_error = True
        finally:
            with self._condition:
                self._finalized[image_id] = result
                self._finalizing.discard(image_id)
                self._owners.pop(image_id, None)
                self._active.discard(image_id)
                self._queued.discard(image_id)
                self._condition.notify_all()

    # -- run and shutdown --------------------------------------------------

    def _drain_deadline(self) -> float | None:
        """When shutdown stops waiting for protected publications.

        Fixed when the run starts so the wait is a real bound rather than one
        that restarts on every poll.
        """
        return (
            None if self._drain_timeout is None else monotonic() + self._drain_timeout
        )

    def run(self, *, drain_timeout: float | None) -> BatchExecutionResult:
        self._drain_timeout = drain_timeout
        self.seed()
        for thread in self._threads:
            thread.start()
        # Drain in parallel with the finalization loop: a stalled protected
        # publication must be reported at its deadline instead of making
        # shutdown wait on an image that operation holds.
        drain_deadline = self._drain_deadline()
        drained = False
        while True:
            with self._condition:
                if len(self._finalized) >= len(self.plan.rows):
                    break
                if self._finalization_fallback and not any(
                    thread.is_alive() for thread in self._threads
                ):
                    break
                if self._stopping():
                    # Signal first: it is the cause reported for every image
                    # whose work this interruption owns, queued or active.
                    self._close_dispatch("signal")
                elif self._abort_cause is None and self.gate.refusing:
                    # Admission was refused although no signal has arrived. This
                    # is a shutdown of dispatch, recorded so it is never
                    # reported as a clean run.
                    self._close_dispatch("publication_refused")
                children = ()
                if self._closed:
                    # Cancel owned inference and settle queued, unstarted work
                    # so the batch can finish instead of running to completion.
                    children = tuple(self._children.values())
                    self._settle_queued_locked()
                deadline_reached = (
                    self._closed
                    and drain_deadline is not None
                    and monotonic() >= drain_deadline
                )
                if deadline_reached:
                    break
            # Child termination includes bounded process and helper-thread
            # cleanup. Keep it outside the coordinator condition so actors can
            # publish completion and shutdown state while cleanup runs.
            for child in children:
                child.terminate()
            with self._condition:
                self._condition.wait(timeout=0.05)
        with self._condition:
            self._closed = True
            self._condition.notify_all()
        if self._stopping() or self._abort_cause is not None:
            self.gate.stop()
            with self._condition:
                children = tuple(self._children.values())
            for child in children:
                child.terminate()
        # A deadline is a responsiveness/reporting bound, not permission to
        # abandon a write that already crossed publication admission. Record the
        # timeout, then retain ownership until each admitted operation exits.
        drained = self.gate.drain(timeout=drain_timeout)
        if not drained:
            self._actor_error = True
        self.gate.drain()
        # Once admitted publication has drained, every actor must settle its own
        # active work before results or shared services can be released.
        for thread in self._threads:
            thread.join()
        # Stage actors may have exited with a retained request after an
        # observer/transport/cleanup failure. Drain the ledger only after they
        # can no longer mutate it, then recheck ownership instead of trusting a
        # one-time child snapshot.
        self._request_ledger.close()
        try:
            self._request_ledger.drain()
        except BaseException:  # noqa: BLE001 - shutdown must report fatal cleanup
            self._actor_error = True
        with self._condition:
            if self._request_ledger.pending:
                self._actor_error = True
        # An actor may abandon a request while its child is still crossing the
        # spawn/registration boundary. Retain and join the transport threads so
        # their cancellation path has registered, terminated, and reaped any
        # late child before this coordinator relinquishes ownership.
        while True:
            with self._condition:
                transport_threads = tuple(self._transport_threads)
            if not transport_threads:
                break
            for thread in transport_threads:
                thread.join()
        with self._condition:
            fallback_ids = tuple(self._finalization_fallback)
            self._finalization_fallback.clear()
        for image_id in fallback_ids:
            job = self._jobs.get(image_id)
            if job is not None:
                self._finalizer_entry(job)
        # A finalizer publishes the result before returning. Keep every thread
        # handle until it has actually exited; result publication alone is not
        # resource-release evidence.
        while True:
            with self._condition:
                finalizers = tuple(self._finalizer_threads)
            if not finalizers:
                break
            for thread in finalizers:
                thread.join()
            with self._condition:
                self._finalizer_threads.difference_update(
                    thread for thread in finalizers if not thread.is_alive()
                )
        with self._condition:
            # Only now may anything still unfinished be settled: actors have
            # returned, so nothing active remains that could still report.
            self._settle_queued_locked()
        results = []
        for image_id in range(len(self.plan.rows)):
            result = self._finalized.get(image_id)
            if result is None:
                result = _not_attempted(
                    image_id,
                    Path(self.plan.rows[image_id][0]),
                    self.plan.rows[image_id][4],
                    self.stage_names,
                    self.plan.rows[image_id][5],
                    "interrupted" if self._abort_cause is None else "batch_aborted",
                    self.emitter,
                )
            results.append(result)
        aborted = (
            self._abort_cause is not None
            or not drained
            or self._actor_error
            or any(job.aborted for job in self._jobs.values())
            or any(
                outcome.reason_code == "batch_aborted"
                for result in results
                for outcome in result.stages
            )
        )
        return BatchExecutionResult(
            tuple(results), aborted, self.stop.signum if self.stop is not None else None
        )


def run_concurrent(
    plan: Plan,
    config: Mapping[str, Any],
    services: Any,
    *,
    cwd: Path | None = None,
    stop: Any = None,
    on_event: Callable[[ExecutionEvent], None] | None = None,
    read_envelope: Callable[[bytes], Any] | None = None,
    inspect_stage: Callable | None = None,
    execute_stage: Callable | None = None,
    drain_timeout: float | None = 30.0,
) -> BatchExecutionResult:
    """Run the plan with one long-lived actor per selected stage."""
    if plan.identities and not plan.rows:
        raise ValueError("aggregate-only plan cannot be executed")
    if len(plan.rows) != len(plan.identities):
        raise ValueError("invalid batch plan")
    policy = config.get("pipeline", {}).get("on_stage_failure", "stop")
    if policy not in {"continue", "stop", "abort"}:
        raise ValueError("invalid stage failure policy")
    _stage_functions(plan) if inspect_stage is None else _check_override(
        inspect_stage, execute_stage
    )
    if plan.stages and not hasattr(services, "artifacts"):
        raise ValueError("artifact service is unavailable")
    if stop is None:
        stop = getattr(services, "stop", None)
    cwd = Path.cwd() if cwd is None else Path(cwd)
    emitter = _Emitter(on_event)
    _emit_plan(plan, emitter)
    read_envelope = read_envelope or _read_envelope
    gate = PublicationGate(stop)
    override = None if inspect_stage is None else (inspect_stage, execute_stage)
    coordinator = _ConcurrentCoordinator(
        plan=plan,
        emitter=emitter,
        stop=stop,
        config=config,
        cwd=cwd,
        memory_pool=MemoryStoragePool(stop=stop),
        policy=policy,
        gate=gate,
        base_services=services,
        read_envelope=read_envelope,
        override=override,
    )
    try:
        return coordinator.run(drain_timeout=drain_timeout)
    finally:
        coordinator.memory_pool.close()


def _check_override(inspect_stage: Any, execute_stage: Any) -> None:
    if not callable(inspect_stage) or not callable(execute_stage):
        raise TypeError("selected stage implementation is unavailable")


def run_sequential(
    plan: Plan,
    config: Mapping[str, Any],
    services: Any,
    *,
    cwd: Path | None = None,
    stop: Any = None,
    on_event: Callable[[ExecutionEvent], None] | None = None,
    read_envelope: Callable[[bytes], Any] | None = None,
) -> BatchExecutionResult:
    """Execute one full image lifecycle at a time without changing plan facts."""
    if plan.identities and not plan.rows:
        raise ValueError("aggregate-only plan cannot be executed")
    if len(plan.rows) != len(plan.identities):
        raise ValueError("invalid batch plan")
    policy = config.get("pipeline", {}).get("on_stage_failure", "stop")
    if policy not in {"continue", "stop", "abort"}:
        raise ValueError("invalid stage failure policy")
    resolved_stages = _stage_functions(plan)
    if plan.stages and not hasattr(services, "artifacts"):
        raise ValueError("artifact service is unavailable")
    if stop is None:
        stop = getattr(services, "stop", None)
    cwd = Path.cwd() if cwd is None else Path(cwd)
    emitter = _Emitter(on_event)
    _emit_plan(plan, emitter)
    read_envelope = read_envelope or _read_envelope
    stage_names = tuple(stage.name for stage in plan.stages)
    memory_pool = MemoryStoragePool(stop=stop)
    results = []
    aborted = False
    stop_emitted = False

    def observe_stop() -> None:
        nonlocal stop_emitted
        if stop is not None and stop.signum is not None and not stop_emitted:
            emitter.emit("stop", signal=stop.signum)
            stop_emitted = True

    try:
        for image_id, row in enumerate(plan.rows):
            image_path = Path(row[0])
            admission = row[4]
            generation = row[5]
            if stop is not None and stop.signum is not None:
                observe_stop()
                results.append(
                    _not_attempted(
                        image_id,
                        image_path,
                        admission,
                        stage_names,
                        generation,
                        "interrupted",
                        emitter,
                        interrupted_by=stop.signum,
                    )
                )
                continue
            if aborted:
                results.append(
                    _not_attempted(
                        image_id,
                        image_path,
                        admission,
                        stage_names,
                        generation,
                        "batch_aborted",
                        emitter,
                    )
                )
                continue
            image_result, abort_cause = _execute_image(
                image_id=image_id,
                row=row,
                resolved_stages=resolved_stages,
                config=config,
                base_services=services,
                memory_pool=memory_pool,
                cwd=cwd,
                stop=stop,
                observe_stop=observe_stop,
                emitter=emitter,
                policy=policy,
                read_envelope=read_envelope,
            )
            results.append(image_result)
            if abort_cause is not None:
                aborted = True
            observe_stop()
    finally:
        memory_pool.close()

    return BatchExecutionResult(
        tuple(results), aborted, stop.signum if stop is not None else None
    )
