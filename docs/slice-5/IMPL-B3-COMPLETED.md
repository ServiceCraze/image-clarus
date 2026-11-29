# Step B3 — Implement bounded request ownership and transport lifecycle [CODE]

**Status:** Complete and ready for review. Separate review acceptance is not implied.

**Scope deviations:** None.

**Version:** `0.4.9`; Linux, Python `3.13.15`.

**Inputs:** [Slice 5 plan](IMPL-PLAN-slice-5.md), [A2 lifecycle contract](IMPL-A2-COMPLETED.md), [B2 driver record](IMPL-B2-COMPLETED.md).

## Files Created/Updated/Removed

- Created: `tests/unit/test_slice5_request_lifecycle.py`, this record.
- Updated: `src/image_clarus/batch_execution.py`, `src/image_clarus/stage_protocol.py`, `tests/unit/test_batch_concurrency.py`, `tests/unit/test_stage_protocol.py`, `pyproject.toml`, `uv.lock`, `docs/slice-5/IMPL-PLAN-slice-5.md`, `docs/slice-5/REQ-slice-5.md`.
- Removed: None; superseded single-slot tracking was replaced in the production path.

## Implementation and scope

The request ledger tracks independently bounded per-stage attempts and retains request identities, children and transport threads until cleanup and completion. Capacity release follows cleanup and transport-thread exit; retries reacquire. Reservation precedes the request-start event, with launch after that event. Existing concurrent `_submit()`/`_await()` callers use the ledger; `drive()` retains its synchronous interface. `ChildProvider` serializes cleanup and retains unconfirmed resources. Shutdown closes and drains the ledger. This is the B3 helper and existing one-request adapter boundary: configured same-stage actor overlap and its full settlement/reporting protocol belong to B4/B5, and are not claimed here.

## Reference and import audit

The production concurrent path `_run_stage()` → `drive()` → `_submit()`/`_await()` now uses the request ledger. The old stage-indexed single-slot registry was replaced; the inherited retry-ordering test was revised to check cleanup and thread exit before reacquisition. Existing protocol consumers continue through the shared synchronous adapter. Changes remain in existing protocol and coordination modules; no dependency was added and no new reverse import from protocol to coordinator was introduced. This is an affected-module reference/import review, not a whole-repository dynamic-import proof. No orphan-retention exception was introduced.

## Verification

At `0.4.9` on Linux and Python `3.13.15`:

- `uv lock`, `uv sync --locked --extra dev`, `uv lock --check`, and `uv run --no-sync --locked image-clarus --version`: passed; CLI reported `image-clarus 0.4.9`. Sync used a hardlink-to-copy fallback.
- `uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider tests/unit/test_slice5_request_lifecycle.py tests/unit/test_batch_concurrency.py tests/unit/test_batch_execution.py tests/unit/test_c2_failure_request_accounting.py tests/unit/test_stage_protocol.py tests/integration/test_m3_concurrency.py`: **131 passed in 86.20s** after the final production edit.
- With `uv` on the child-process PATH, `uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider`: **2099 passed, 68 skipped in 851.61s** after the final production edit. Skipped tests are not claimed as exercised.
- `uv run --no-sync --locked --extra dev ruff check .`: passed; `uv run --no-sync --locked --extra dev ruff format --check .`: 245 files already formatted.

The lifecycle tests exercise independent limits 1/2/3, exhaustion/refill and retries, identity and duplicate handling, stop/reservation/launch and delayed-spawn boundaries, cleanup and thread-exit ordering, failed thread start, fatal transport/cleanup faults and bounded frame paths. They combine deterministic injected barriers/faults, pipe fixtures and a real worker subprocess with a controlled loopback HTTP server. Injected faults are not physical OS failures. The inherited concurrency tests exercise the existing production adapter, not B4 configured actor overlap.

Read-only audits identified lock-held cleanup, blocking polling, missing fatal exception settlement, start-event ordering, identity/retirement and drain issues; corrections and targeted tests were added. A final probe exposed non-`RuntimeError` thread-start failure; `RuntimeError` and `OSError` are now tested. Tests and implementation evolved together; no unobserved RED result is claimed. A delegated full-suite launch with an incorrect PATH failed before tests ran, and earlier full-suite attempts were stopped when further source corrections were required; neither is counted as a pass.

No Windows runtime, live provider, remote-computation cancellation, configured same-stage actor overlap, or comprehensive real OS-signal claim is made by this step.

### Subsequent review correction — helper ownership

The review identified that the pipe-exchange helper removed itself from its ownership set before its thread exited. The correction retains its handle until another thread joins it and confirms termination; failed helper starts remove unjoinable registrations. `test_live_helper_retains_ledger_slot_until_external_join` uses the actual helper and ledger with a held thread-exit boundary; the delegated pre-fix test failed because the still-live helper was absent from the registry. `test_helper_start_failure_does_not_register_unjoinable_thread` covers injected `RuntimeError` and `OSError`. The old self-discard was restored only for the pre-fix test and removed again; it is not part of the delivered correction. This exercises the threaded pipe path with controlled collaborators on Linux, not a native Windows runtime.

At `0.4.10`, the focused command above passed **134 tests in 86.72s**; lock/sync/version, Ruff and formatting checks passed. With `uv` on the child-process PATH, `uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider` passed **2102 tests, with 68 skipped, in 859.62s** after the correction. The `0.4.9` full-suite result above remains historical. Review acceptance remains separate.

## Acceptance

- [x] Helper-level requests cannot exceed independent configured capacities, including retries; all terminal/failure paths release once and retain required cleanup ownership.
- [x] Spawn/registration/cancellation/timeout/protocol races have deterministic tests with no unowned child/helper or provider-thread stage logic.
- [x] Existing production one-request callers use the new helper and pass focused regressions; no unsupported end-to-end overlap claim or temporary feature flag is introduced.
- [x] `IMPL-B3-COMPLETED.md` is created and linked in Outputs with tests/version, reachability/import audit, file inventory and scope disposition.
