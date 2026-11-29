# Step B4 — Integrate multi-request stage actors and shutdown [CODE]

**Status:** Complete; review status is Not accepted, pending re-review.

**Scope deviations:** None.

**Implementation version:** `0.4.10`; Linux, Python `3.13` (full-suite runtime supplied by the parent run). Behavioral race corrections were tested at `0.4.11`. The later lint-only annotations and two supplemental regression cases were not included in the full-suite run. This correction/version closeout advances the package to `0.4.12`; the version-only change does not relabel earlier test results.

**Inputs:** [Slice 5 plan](IMPL-PLAN-slice-5.md), [Slice 5 requirements](REQ-slice-5.md), [A1 driver contract](IMPL-A1-COMPLETED.md), [A2 lifecycle contract](IMPL-A2-COMPLETED.md), [B2 driver record](IMPL-B2-COMPLETED.md), and [B3 ownership record](IMPL-B3-COMPLETED.md).

## Files Created/Updated/Removed

- Created: `tests/unit/test_slice5_actors.py`, `tests/unit/test_slice5_review_races.py`, this B4 completion record.
- Updated for B4 implementation/tests: `src/image_clarus/batch_execution.py`, `tests/integration/test_stage_lifetimes.py`, `tests/unit/test_batch_concurrency.py`, `tests/unit/test_slice5_request_lifecycle.py`.
- Updated for this correction/version closeout: this record, `docs/slice-5/IMPL-PLAN-slice-5.md`, `pyproject.toml`, `uv.lock`.
- Removed: None reported.

## Implementation and evidence

The concurrent coordinator now maintains one actor lane per selected stage. Each lane owns resumable image drivers and separate response-ready, request-ready and deferred-work queues; provider requests are independently capacity-bounded by the per-stage request ledger. The actor performs inspection, continuation decisions, validation and publication serially, resumes only the matching live continuation, and can publish a ready image before an earlier held response. Shutdown closes dispatch/publication admission, cancels and settles all owned pending work, drains already-admitted writes, and finalizes queued/active image lifecycles.

The B4 actor tests exercise actual coordinator/driver behavior with deterministic synthetic collaborators: same-stage limits 2 and 3, default-one, serial stage operations, independent stage capacities, non-LLM ignore, ready bypass/confirmation, B-before-A publication, retry slot reuse, request-local `continue`/`stop`/`abort`, fatal actor failure with multiple pending requests, stop-token settlement, protected-write draining, admission exclusions and stale-result rejection. These are actor-level tests, not CLI/installed-distribution proof. The test named `test_handled_stop_signal_settles_multiple_real_pending_requests` sets a synthetic stop token (`signum=15`); it does **not** send an operating-system signal.

Two shutdown races found during review were corrected. First, an actor could observe a nonempty ingress queue outside the condition lock, then lose the close/dequeue race: shutdown drained the queue before the actor dequeued, and the actor treated the resulting empty queue as an unexpected fatal error. Availability checking, dequeue and ownership transfer now happen together under the condition lock; if close wins, shutdown settles the queued job, and if dequeue wins, the actor owns it before shutdown can settle it. Second, the drain loop could treat published finalization results as proof that finalizer resources had exited, allowing `run()` to return and close shared state while a finalizer still ran. Finalizer thread handles are retained through exit and joined before `run()` returns or closes the shared pool. A failed finalizer-thread start is tracked for shutdown fallback; that fallback produces one diagnostic finalization result and closes state.

### Verification

The full suite was run at package version `0.4.11` after the behavioral fixes and before subsequent lint-only annotations and the two supplemental race-test cases. `uv` was available on PATH for child processes:

```text
uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider
2121 passed, 68 skipped in 889.22s
```

After the annotations, the supplemental race regression file was run at package version `0.4.11`:

```text
uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider tests/unit/test_slice5_review_races.py
4 passed in 0.50s
```

These four cases cover ingress close/dequeue, held finalization across drain, and finalizer-thread start failure (including a `BaseException` subclass). That `BaseException` is raised by `Thread.start()` and exercises the start-failure fallback; it is **not** a `BaseException` raised inside the finalization body. No failing/RED result is claimed or reconstructed.

After bumping to `0.4.12`, closeout verification returned:

- `uv lock`: resolved 21 packages; `uv lock --check`: passed.
- `uv sync --locked --extra dev`: installed `image-clarus==0.4.12`.
- `uv run --no-sync --locked image-clarus --version`: `image-clarus 0.4.12`.
- `uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider tests/unit/test_slice5_review_races.py`: **4 passed in 0.50s**.
- `uv run --no-sync --locked --extra dev ruff check .`: all checks passed; `ruff format --check .`: **249 files already formatted**.
- The full-suite result above is attributed only to `0.4.11`; no full-suite result is claimed at `0.4.12`.
- Review remains Not accepted pending re-review; the checked completion/acceptance status is preserved and does not claim reviewer acceptance.

## Reachability and compatibility disposition

The integrated execution path is the concurrent coordinator's stage actor and request ledger using `StageDriver`/`perform_publication`; the actor test file drives `run_concurrent` and real resumable protocol boundaries. The single-request nested actor wait path was replaced by actor lanes and request-ready/response-ready arbitration. Existing synchronous `drive()` consumers remain provided by the B2 adapter. The change remains within existing coordination/protocol boundaries and adds no dependency. No new reverse import or orphan-retention exception is reported. This is a bounded affected-module review, not a whole-repository static/dynamic import-cycle proof; broader reachability and distribution verification remains assigned to C4.

## Limitations and remaining work

- No real OS SIGINT/SIGTERM delivery was exercised by B4's stop test; the test uses a synthetic stop token. Real multi-request signal/process behavior remains for C2.
- Windows runtime behavior was not validated.
- An ExifTool-dependent case was skipped and therefore is not evidence of actual ExifTool execution.
- Real CLI/provider-barrier and installed-artifact concurrency evidence remains for C1/C4; B4 actor tests do not establish those boundaries.
- B5 reporting/accounting and compatibility reconciliation is unstarted. Phase B and Phase C are not complete; Slice 5 acceptance is not claimed.
- Review acceptance is separate and pending.

## Acceptance

- [x] Focused tests demonstrate configurable same-stage overlap/ceilings, independent stages and serial stage logic with matching out-of-order results and no duplicate request/publication/terminal outcome.
- [x] Multiple pending requests survive retry, request-local failure, configured abort, handled stop and fatal actor/coordinator failure without stranded tokens, unsafe new writes or unowned resources.
- [x] Early forwarding, admission/correction/exclusion, state lifetime, non-LLM ignore, default-one and sequential/single-image paths have focused compatibility evidence.
- [x] Superseded production coordination is removed after supported-consumer checks; dependency direction and reference/orphan audit are recorded.
- [x] `IMPL-B4-COMPLETED.md` is created and linked in Outputs with exact test/version results, file inventory, limitations and scope disposition.
