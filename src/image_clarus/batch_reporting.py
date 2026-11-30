"""Human-readable reporting for Slice 4 batch planning and execution."""

from __future__ import annotations

import json
import time
from collections import Counter, defaultdict
from collections.abc import Callable

from image_clarus.batch_execution import (
    BatchExecutionResult,
    ExecutionEvent,
    StageOutcome,
)
from image_clarus.batch_plan import Admission, Plan, Row, route

# Categories are internal codes, not provider messages. Unknown values must not
# be echoed: worker responses can cross a process boundary.
_FAILURE_CATEGORIES = frozenset(
    {
        "authentication",
        "configuration",
        "corrupt_image",
        "file_io",
        "internal",
        "interrupted",
        "invalid_artifact",
        "missing_prerequisite",
        "network_timeout",
        "provider_unavailable",
        "schema_validation",
        "unknown_model",
        "unsupported_image",
    }
)


class BatchReporter:
    """Reduce coordinator facts into bounded, deterministic terminal output."""

    def __init__(
        self,
        plan: Plan,
        *,
        emit: Callable[[str], None] = print,
        emit_error: Callable[[str], None] | None = None,
        redact: Callable[[str], str] | None = None,
        verbose: bool = False,
    ) -> None:
        self.plan = plan
        self.emit = emit
        self.emit_error = emit_error
        self.redact = redact or (lambda value: value)
        self.verbose = verbose
        self.started = time.monotonic()
        self.paths = {index: row[0] for index, row in enumerate(plan.rows)}
        self.evaluated: Counter[str] = Counter()
        self.transformed: Counter[str] = Counter()
        self.outcomes: dict[str, Counter[str]] = defaultdict(Counter)
        self.skip_reasons: dict[str, Counter[str]] = defaultdict(Counter)
        self.requests = 0
        self.retries = 0
        self.llm_images: set[int] = set()
        self.corrective_images: set[int] = set()
        self._request_starts: dict[tuple, ExecutionEvent] = {}
        self._request_results: dict[tuple, ExecutionEvent] = {}
        self._evaluated_pairs: dict[tuple[int, str, int], ExecutionEvent] = {}
        self._transformed_pairs: dict[tuple[int, str, int], ExecutionEvent] = {}
        self._terminal_events: dict[tuple[int, str], ExecutionEvent] = {}
        self._accounting_error = False

    def render_dry_run_row(
        self, row: Row, _target: int | None, _confirmation: int
    ) -> None:
        path, _origin, work, bypass, admission, _generation = row
        predictions = []
        for index, stage in enumerate(self.plan.stages):
            bit = 1 << index
            if bypass & bit:
                value = "existing_output"
            elif (
                work & bit and stage.uses_llm and admission is Admission.KNOWN_EXCLUDED
            ):
                value = "budget_excluded"
            elif work & bit:
                value = "work"
            else:
                value = "not_required"
            predictions.append(f"{stage.name}={value}")
        target, _ = route(row, self.plan.stages)
        route_name = self.plan.stages[target].name if target is not None else "none"
        ordinal = sum(
            1
            for candidate in self.plan.rows
            if candidate is row and candidate[4] is Admission.ADMITTED
        )
        # Aggregate dry-run intentionally has no retained rows, so calculate the
        # admission position from the streamed immutable classifications instead.
        if admission is Admission.ADMITTED:
            ordinal = getattr(self, "_admitted_seen", 0) + 1
            self._admitted_seen = ordinal
        limit = getattr(self, "_limit", None)
        if limit is None:
            budget = "unlimited"
        elif admission is Admission.ADMITTED and ordinal == limit:
            budget = "reached"
        else:
            budget = "not_reached"
        admission_field = "-" if admission is not Admission.ADMITTED else str(ordinal)
        self.emit(
            f"plan provisional image={self._quote(path)} class={admission.value} "
            f"{' '.join(predictions)} route={route_name} admission={admission_field} "
            f"budget={budget}"
        )

    def set_budget_limit(self, limit: int | None) -> None:
        self._limit = limit

    def render_complete_plan(self) -> None:
        counts = self.plan.counts
        self.emit(
            "plan complete "
            f"images={sum(counts.values())} admitted={counts[Admission.ADMITTED]} "
            f"no_work={counts[Admission.NO_LLM_WORK]} "
            f"excluded={counts[Admission.KNOWN_EXCLUDED]} "
            "runtime_dependencies=not_checked"
        )
        self.emit(
            "estimated initial plan/queue memory: "
            f"{self.plan.estimated_bytes} bytes (estimate, not peak or bound)"
        )

    def consume(self, event: ExecutionEvent) -> None:
        """Consume a fact without allowing malformed metadata to escape."""
        try:
            self._consume(event)
        except Exception:  # noqa: BLE001 - boundary must fail closed on malformed facts
            # Event objects cross a worker boundary. Unhashable or otherwise
            # malformed fields are accounting failures, never user diagnostics.
            self._accounting_error = True

    def _consume(self, event: ExecutionEvent) -> None:
        if event.kind == "state_diagnostic":
            return
        event_kinds = {
            "stage_evaluated",
            "transform_started",
            "provider_request_started",
            "provider_request_result",
            "stage_terminal",
        }
        if event.kind not in event_kinds:
            return
        if (
            type(event.image_id) is not int
            or not 0 <= event.image_id < len(self.plan.rows)
            or event.stage not in {stage.name for stage in self.plan.stages}
            or type(event.generation) is not int
        ):
            self._accounting_error = True
            return
        row = self.plan.rows[event.image_id]
        if event.generation != row[5] or event.admission is not row[4]:
            self._accounting_error = True
            return
        key = (event.image_id, event.stage, event.generation)
        if event.kind in {"stage_evaluated", "transform_started"}:
            collection = (
                self._evaluated_pairs
                if event.kind == "stage_evaluated"
                else self._transformed_pairs
            )
            previous = collection.get(key)
            if previous is not None:
                if self._event_payload(previous) != self._event_payload(event):
                    self._accounting_error = True
                return
            collection[key] = event
            if event.kind == "stage_evaluated":
                self.evaluated[event.stage] += 1
            else:
                self.transformed[event.stage] += 1
        elif event.kind in {"provider_request_started", "provider_request_result"}:
            if (
                not isinstance(event.request_id, str)
                or not event.request_id
                or type(event.attempt_number) is not int
                or event.attempt_number < 0
                or type(event.is_validation_retry) is not bool
                or event.is_validation_retry != (event.attempt_number > 0)
            ):
                self._accounting_error = True
                return
            if event.kind == "provider_request_result" and (
                event.disposition not in {"completed", "failed"}
                or (event.disposition == "failed") != (event.error_category is not None)
            ):
                self._accounting_error = True
                return
            collection = (
                self._request_starts
                if event.kind == "provider_request_started"
                else self._request_results
            )
            request_key = self._request_key(event)
            previous = collection.get(request_key)
            if previous is not None:
                if self._event_payload(previous) != self._event_payload(event):
                    self._accounting_error = True
                return
            collection[request_key] = event
            if event.kind == "provider_request_started":
                self.requests += 1
                self.retries += bool(event.is_validation_retry)
                self.llm_images.add(event.image_id)
                if row[4] is Admission.NO_LLM_WORK:
                    self.corrective_images.add(event.image_id)
        elif event.kind == "stage_terminal":
            terminal_key = (event.image_id, event.stage)
            if terminal_key in self._terminal_events:
                if self._event_payload(
                    self._terminal_events[terminal_key]
                ) != self._event_payload(event):
                    self._accounting_error = True
                return
            if event.disposition not in {
                "completed",
                "skipped",
                "failed",
                "interrupted",
                "not_attempted",
            }:
                self._accounting_error = True
                return
            if event.disposition == "failed":
                if not isinstance(event.error_category, str):
                    self._accounting_error = True
            elif event.error_category is not None:
                self._accounting_error = True
            self._terminal_events[terminal_key] = event
            self.outcomes[event.stage][event.disposition] += 1
            if event.disposition == "skipped" and event.reason_code:
                self.skip_reasons[event.stage][event.reason_code] += 1
        if self.verbose and event.kind in {"stage_evaluated", "stage_terminal"}:
            path = self.paths.get(event.image_id, "")
            stage = event.stage or ""
            elapsed = time.monotonic() - self.started
            if event.kind == "stage_evaluated":
                self.emit(
                    f"stage start image={self._quote(path)} stage={stage} elapsed={elapsed:.3f}s"
                )
            else:
                accounted = sum(
                    sum(values.values()) for values in self.outcomes.values()
                )
                total = len(self.plan.rows) * len(self.plan.stages)
                progress = "0/0 (no work)" if total == 0 else f"{accounted}/{total}"
                reason = event.reason_code or "-"
                if event.disposition == "failed":
                    reason = (
                        event.error_category
                        if event.error_category in _FAILURE_CATEGORIES
                        else "unknown"
                    )
                    reason = self.redact(reason)
                self.emit(
                    f"stage end image={self._quote(path)} stage={stage} "
                    f"status={event.disposition} reason={reason} "
                    f"progress={progress} accounted elapsed={elapsed:.3f}s"
                )

    def render_summary(self, result: BatchExecutionResult) -> bool:
        counts = self.plan.counts
        self.emit(
            "summary "
            f"images={len(self.plan.rows)} admitted={counts[Admission.ADMITTED]} "
            f"no_work={counts[Admission.NO_LLM_WORK]} excluded={counts[Admission.KNOWN_EXCLUDED]}"
        )
        for index, stage in enumerate(self.plan.stages):
            predicted = Counter()
            bit = 1 << index
            for row in self.plan.rows:
                if row[3] & bit:
                    predicted["existing_output"] += 1
                elif (
                    row[2] & bit
                    and stage.uses_llm
                    and row[4] is Admission.KNOWN_EXCLUDED
                ):
                    predicted["budget_excluded"] += 1
            actual = self.outcomes[stage.name]
            self.emit(
                f"planned stage={stage.name} existing_output={predicted['existing_output']} "
                f"budget_excluded={predicted['budget_excluded']}"
            )
            self.emit(
                f"actual stage={stage.name} evaluated={self.evaluated[stage.name]} "
                f"transformed={self.transformed[stage.name]} completed={actual['completed']} "
                f"skipped={actual['skipped']} failed={actual['failed']} "
                f"interrupted={actual['interrupted']} not_attempted={actual['not_attempted']}"
            )
            for reason, count in sorted(self.skip_reasons[stage.name].items()):
                self.emit(f"skip stage={stage.name} reason={reason} count={count}")
        self.emit(
            f"work llm_images={len(self.llm_images)} corrective_images={len(self.corrective_images)} "
            f"requests={self.requests} first_requests={self.requests - self.retries} retries={self.retries}"
        )
        if any(stage.name == "xmp" for stage in self.plan.stages):
            xmp = self.outcomes["xmp"]
            self.emit(
                f"xmp evaluated={self.evaluated['xmp']} writes={xmp['completed']} "
                f"no_change={self.skip_reasons['xmp']['no_change']}"
            )
        accounted = sum(sum(values.values()) for values in self.outcomes.values())
        total = len(self.plan.rows) * len(self.plan.stages)
        progress = "0/0 (no work)" if total == 0 else f"{accounted}/{total}"
        self.emit(
            f"progress accounted={progress} elapsed_seconds={time.monotonic() - self.started:.3f}"
        )
        reconciled = self.reconcile(result, accounted)
        if not reconciled:
            self._error("image-clarus: internal accounting error; summary incomplete")
        return reconciled

    def reconcile(
        self, result: BatchExecutionResult, accounted: int | None = None
    ) -> bool:
        """Check final outcomes; malformed metadata is a sanitized mismatch."""
        try:
            return self._reconcile(result, accounted)
        except Exception:  # noqa: BLE001 - reconciliation must fail closed
            self._accounting_error = True
            return False

    def _reconcile(
        self, result: BatchExecutionResult, accounted: int | None = None
    ) -> bool:
        """Check final executor outcomes without changing compatibility output."""
        expected_pairs = {
            (image_id, stage.name)
            for image_id in range(len(self.plan.rows))
            for stage in self.plan.stages
        }
        result_pairs: dict[tuple[int, str], StageOutcome] = {}
        result_count = 0
        for image_id, image in enumerate(result.images):
            for outcome in image.stages:
                result_count += 1
                pair = (image_id, outcome.stage)
                if pair in result_pairs:
                    self._accounting_error = True
                else:
                    result_pairs[pair] = outcome
        result_matches_events = all(
            self._terminal_matches_outcome(pair, outcome)
            for pair, outcome in result_pairs.items()
        )
        return (
            len(result.images) == len(self.plan.rows)
            and result_count == len(result_pairs)
            and set(result_pairs) == expected_pairs
            and set(self._terminal_events) == expected_pairs
            and (accounted if accounted is not None else len(self._terminal_events))
            == len(expected_pairs)
            and self._request_identities_match()
            and result_matches_events
            and not self._accounting_error
        )

    def _quote(self, value: str) -> str:
        """Keep each redacted path on one UTF-8 terminal line."""
        return json.dumps(self.redact(value), ensure_ascii=True)

    def _error(self, value: str) -> None:
        if self.emit_error is not None:
            self.emit_error(value)

    @staticmethod
    def _event_payload(event: ExecutionEvent) -> tuple:
        """Compare immutable event facts without transport ordering metadata."""
        return tuple(
            getattr(event, name)
            for name in ExecutionEvent.__dataclass_fields__
            if name not in {"sequence", "monotonic_ns"}
        )

    @staticmethod
    def _request_key(event: ExecutionEvent) -> tuple:
        return (
            event.invocation_id,
            event.image_id,
            event.stage,
            event.generation,
            event.request_id,
        )

    def _request_identities_match(self) -> bool:
        return self._request_starts.keys() == self._request_results.keys() and all(
            self._request_identity(self._request_starts[key])
            == self._request_identity(self._request_results[key])
            for key in self._request_starts
        )

    def _terminal_matches_outcome(
        self, pair: tuple[int, str], outcome: StageOutcome
    ) -> bool:
        image_id, _stage = pair
        if image_id >= len(self.plan.rows):
            return False
        terminal = self._terminal_events.get(pair)
        if terminal is None:
            return False
        row = self.plan.rows[image_id]
        result = outcome.result
        return (
            terminal.generation == row[5]
            and terminal.admission is row[4]
            and terminal.disposition == outcome.disposition
            and terminal.reason_code == outcome.reason_code
            and terminal.error_category
            == (result.error_category if result is not None else None)
            and (
                terminal.publication_confirmed is None
                or terminal.publication_confirmed
                == (outcome.disposition == "completed")
            )
            and (result is None or result.stage == outcome.stage)
        )

    @staticmethod
    def _request_identity(
        event: ExecutionEvent,
    ) -> tuple[object, ...]:
        return (
            event.invocation_id,
            event.image_id,
            event.stage,
            event.generation,
            event.admission,
            event.attempt_number,
            event.is_validation_retry,
        )
