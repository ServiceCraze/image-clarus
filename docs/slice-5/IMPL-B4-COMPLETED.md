# Step B4 — Integrate multi-request stage actors and shutdown [CODE]

**Status:** Complete and ready for review. Separate review acceptance is not implied.

**Scope deviations:** None.

**Implementation version:** `0.4.10`; Linux, Python `3.13` (full-suite runtime supplied by the parent run). The documentation/version closeout advances the package to `0.4.11`; that version-only change does not relabel the implementation test results.

**Inputs:** [Slice 5 plan](IMPL-PLAN-slice-5.md), [Slice 5 requirements](REQ-slice-5.md), [A1 driver contract](IMPL-A1-COMPLETED.md), [A2 lifecycle contract](IMPL-A2-COMPLETED.md), [B2 driver record](IMPL-B2-COMPLETED.md), and [B3 ownership record](IMPL-B3-COMPLETED.md).

## Files Created/Updated/Removed

- Created: `tests/unit/test_slice5_actors.py`, this B4 completion record.
- Updated for B4 implementation/tests: `src/image_clarus/batch_execution.py`, `tests/integration/test_stage_lifetimes.py`, `tests/unit/test_batch_concurrency.py`, `tests/unit/test_slice5_request_lifecycle.py`.
- Updated for this documentation/version closeout: `docs/slice-5/IMPL-PLAN-slice-5.md`, `docs/slice-5/REQ-slice-5.md`, `pyproject.toml`, `uv.lock`.
- Removed: None reported.

## Implementation and evidence

The concurrent coordinator now maintains one actor lane per selected stage. Each lane owns resumable image drivers and separate response-ready, request-ready and deferred-work queues; provider requests are independently capacity-bounded by the per-stage request ledger. The actor performs inspection, continuation decisions, validation and publication serially, resumes only the matching live continuation, and can publish a ready image before an earlier held response. Shutdown closes dispatch/publication admission, cancels and settles all owned pending work, drains already-admitted writes, and finalizes queued/active image lifecycles.

The B4 actor tests exercise actual coordinator/driver behavior with deterministic synthetic collaborators: same-stage limits 2 and 3, default-one, serial stage operations, independent stage capacities, non-LLM ignore, ready bypass/confirmation, B-before-A publication, retry slot reuse, request-local `continue`/`stop`/`abort`, fatal actor failure with multiple pending requests, stop-token settlement, protected-write draining, admission exclusions and stale-result rejection. These are actor-level tests, not CLI/installed-distribution proof. The test named `test_handled_stop_signal_settles_multiple_real_pending_requests` sets a synthetic stop token (`signum=15`); it does **not** send an operating-system signal.

### Verification

The full suite was run after the final production changes, at implementation version `0.4.10`, with `uv` available on the PATH for child processes:

```text
uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider
2119 passed, 68 skipped in 873.75s
```

The scoped worker's result did not include an exact command/count, so it is not used. During this closeout, the following scoped regression command was run at package version `0.4.11`:

```text
uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider tests/unit/test_slice5_actors.py tests/unit/test_slice5_request_lifecycle.py tests/unit/test_batch_concurrency.py tests/integration/test_stage_lifetimes.py
102 passed, 1 skipped in 78.96s
```

Skipped tests are not counted as exercised. This closeout did not rerun the full suite.

After bumping to `0.4.11`, closeout verification returned:

- `uv lock --check`: passed; lock resolves 21 packages.
- `uv sync --locked --extra dev`: installed `image-clarus==0.4.11` (uv reported hardlink fallback to copy).
- `uv run --no-sync --locked image-clarus --version`: `image-clarus 0.4.11`.
- `uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider tests/unit/test_cli.py -k version`: **2 passed, 56 deselected in 0.32s**.
- `uv run --no-sync --locked --extra dev ruff check .`: passed; `ruff format --check .`: **248 files already formatted**.
- Documentation checks: B4 plan/completion acceptance rows exactly match (5/5 checked); local links resolve, except future completion links for still-unchecked steps; whitespace and targeted public-infrastructure scan passed. Historical hard-break trailing spaces in the REQ header were preserved.
- No full-suite result is claimed at `0.4.11`; the full suite evidence above remains attributed to `0.4.10`.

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
