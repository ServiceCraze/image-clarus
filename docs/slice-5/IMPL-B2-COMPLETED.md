# Step B2 — Add suspendable stage driving with synchronous compatibility [CODE]

**Status:** Complete and ready for review. Review acceptance is separate.

**Scope deviations:** None.

**Version:** `0.4.8`, Linux, Python `3.13.15`.

**Inputs:** [Slice 5 plan](IMPL-PLAN-slice-5.md), [A1 driver contract](IMPL-A1-COMPLETED.md), [A2 lifecycle contract](IMPL-A2-COMPLETED.md).

## Files Created/Updated/Removed

- Created: `tests/unit/test_stage_protocol.py` and this record.
- Updated: `src/image_clarus/stage_protocol.py`, `pyproject.toml`, `uv.lock`, `docs/slice-5/IMPL-PLAN-slice-5.md`, `docs/slice-5/REQ-slice-5.md`.
- Removed: None; the old synchronous loop was replaced in place.

## Implementation

`StageDriver` exposes caller-driven work, request, publication and terminal boundaries; validates request and publication identities; retains per-driver callback latches; restores service callbacks after every turn; and retires drivers on stage/observer exceptions and invalid stage output. `perform_publication()` shares the existing artifact adapter. `drive()` uses these same mechanics while preserving synchronous adapter precedence and deferral/resume behavior. The scheduler still permits one outstanding request per stage; manually interleaved drivers are not evidence of configured actor overlap.

## Reference and dependency audit

Production callers of `drive()` are the description, structure and XMP runners and batch `_run_stage()`; all route through the refactored shared implementation. The old inline request/publication loop was replaced, not retained as a competing production path. Existing protocol types and provider interfaces remain. The affected module imports artifacts and provider error types, while concrete stages and batch execution import the protocol; no new reverse import or dependency edge was added. This is an affected-module import review, not a whole-repository dynamic-import proof. No orphan-retention exceptions were needed; existing tests were retained and new contract coverage added.

## Verification

- `uv lock`, `uv sync --locked --extra dev`, `uv lock --check` and `uv run --no-sync --locked image-clarus --version` passed; CLI reported `image-clarus 0.4.8`. Sync used a hardlink-to-copy fallback.
- `uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider tests/unit/test_stage_protocol.py tests/unit/test_description_stage.py tests/unit/test_structure_stage.py tests/unit/test_pipeline.py tests/unit/test_batch_execution.py tests/unit/test_batch_concurrency.py tests/unit/test_c2_failure_request_accounting.py tests/unit/test_xmp_stage.py tests/unit/test_xmp_integration.py`: **366 passed, 6 skipped in 107.71s** after the final source change.
- With `uv` available on the child-process PATH, `uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider`: **2069 passed, 68 skipped in 901.56s** after the final source change.
- `uv run --no-sync --locked --extra dev ruff check .`: passed; `uv run --no-sync --locked --extra dev ruff format --check .`: 243 files already formatted.
- An independent read-only audit exposed replay after an invalid stage return and missing duplicate-result and await-only partial-hook tests. The driver now retires after an invalid return; `test_invalid_stage_output_retires_driver_without_replaying_work`, `test_duplicate_provider_result_cannot_reenter_stage`, and the adapter-precedence test cover those boundaries. The audit's bounded pre-fix probe observed replay; tests and implementation otherwise evolved together, with no unobserved RED claims.
- The earlier full-suite run was stopped after the source defect was found and before the correction, and is not counted as a pass. An earlier delegated background test launch failed because `uv` was missing from PATH; subsequent runs used the correct PATH.

Direct tests interleave real description and JSON contexts with synthetic inputs, including out-of-order results, retry snapshots, identity rejection, callback ownership and publication acknowledgement. XMP transform timing uses a backend double; skipped tests are not claimed as exercised. No Windows runtime, live provider, configured multi-request scheduling or transport shutdown behavior is claimed.

## Acceptance

- [x] The common driver can suspend and resume independent image contexts without cross-wiring requests, snapshots, callbacks or publication acknowledgements.
- [x] Retries, skip/recovery/create-only/regeneration and synchronous stage/pipeline contracts pass focused tests without a second stage-policy implementation.
- [x] Production callers use the shared implementation; reference/orphan and import-boundary audits have explicit findings/disposition.
- [x] `IMPL-B2-COMPLETED.md` is created and linked in Outputs with actual tests/version, file inventory, limits and scope disposition.
