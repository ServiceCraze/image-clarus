# Step B5 — Reconcile concurrent accounting and compatibility [CODE]

**Status:** Complete; the code correction was verified in review, but Patch 016 was Not accepted pending documentation reconciliation and re-review. Completion remains checked and is separate from reviewer acceptance.

**Scope deviations:** None.

**Implementation/test versions:** Original B5 behavior/tests were covered at `0.4.12`. The review correction was validated at `0.4.13` on Linux, Python `3.13`; the package-only closeout bump is `0.4.14`. The version bump does not relabel or rerun the `0.4.13` full suite.

**Inputs:** [Slice 5 plan](IMPL-PLAN-slice-5.md), [Slice 5 requirements](REQ-slice-5.md), [A2 lifecycle contract](IMPL-A2-COMPLETED.md), and [B4 actor record](IMPL-B4-COMPLETED.md).

## Files Created/Updated/Removed

- Created: this B5 completion record; `tests/unit/test_slice5_accounting.py`; `tests/unit/test_slice5_cli_compatibility.py`.
- Updated for B5 behavior/tests: `src/image_clarus/batch_reporting.py`.
- Updated for B5 plan/status and this version closeout: `docs/slice-5/IMPL-PLAN-slice-5.md`, `docs/slice-5/REQ-slice-5.md`, `README.md`, `pyproject.toml`, `uv.lock`.
- Removed: None.
- Review correction/version closeout: Updated this record, `pyproject.toml`, and `uv.lock`; no other files were changed for the correction.

## Implementation and evidence

B5 reconciles the existing event vocabulary with request/attempt and terminal outcome accounting. The reporter treats request starts/results and terminal facts as idempotent only when duplicate payloads agree; it rejects conflicting, stale, or mismatched identities rather than adjusting outcomes to fit counters. Summary reconciliation keeps distinct-image counts separate from request/retry counts and checks terminal events against executor outcomes.

The synthetic emitter/reducer tests exercise shuffled delivery including a result observed before its start, validation retry accounting, exact duplicate delivery, conflicting/stale request and terminal facts, partial failure/cancellation, protected completed publication, progress denominator closure, sanitized diagnostics/categories and terminal output channels. These directly exercise `_Emitter` and `BatchReporter`; they are not real provider-barrier or external CLI concurrency tests.

In-process CLI tests cover omitted and explicit `1` single-image output, sequential mode with a configured limit of `3`, one-image directory and pattern routes, empty selection, and dry-run. The dry-run/empty checks guard runtime-only provider, state, ExifTool and write operations and verify the synthetic input tree remains unchanged. Existing reporting/routing tests cover compatibility output and exits. No new report format was introduced.

### Verification at `0.4.12`

The focused B5/reporting/routing command passed:

```text
uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider tests/unit/test_slice5_accounting.py tests/unit/test_slice5_cli_compatibility.py tests/unit/test_b6_cli_reporting.py tests/unit/test_b6_cli_routing.py tests/unit/test_c2_failure_request_accounting.py
34 passed in 4.35s
```

The original full suite was run at `0.4.12` after the initial B5 behavior changes:

```text
uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider
2135 passed, 68 skipped in 873.53s
```

This original full-suite result is attributed exactly to `0.4.12`; skipped tests are not claimed as exercised.

### Review correction evidence at `0.4.13`

The pre-fix RED was one failure: `reporter.render_summary` returned `False` for the unfamiliar string category. The corrected behavior reconciles that string category, renders the category as sanitized `unknown`, and preserves the actual failed-stage outcome. Conflicting facts and malformed fields remain rejected.

The focused post-fix regression run passed `28 passed in 0.50s`. The test `test_unknown_failure_category_is_redacted_without_losing_failure_accounting` verifies reconciliation, sanitized rendering, preserved failure disposition, and conflict rejection; `test_unhashable_event_fields_fail_with_only_sanitized_accounting_error` verifies malformed event fields fail safely.

The full suite was run by the parent agent after the correction and before the version-only bump, at `0.4.13`:

```text
uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider
2136 passed, 68 skipped in 889.75s
```

This result is parent-run evidence, not a rerun in this closeout. Skipped tests are not claimed as exercised. A separate focused command run during this closeout also passed `30 passed in 4.11s` across the B5 accounting/reporting/routing/failure-accounting modules.

### Package-only closeout verification at `0.4.14`

After the version-only bump, `uv lock --check` resolved 21 packages with no lock drift, and `uv run --locked --python 3.13 image-clarus --version` printed `image-clarus 0.4.14`. The focused regression plus CLI metadata-version tests passed `3 passed in 0.42s`. `ruff check src tests` reported `All checks passed!`; `ruff format --check src tests` reported `160 files already formatted`. The full suite was not rerun after this package-only bump.

## Boundaries and remaining evidence

- The reducer/event evidence uses synthetic facts and the in-process CLI harness. It does not prove actual CLI-to-provider request barriers or installed-artifact behavior; those remain assigned to C1/C4.
- These tests do not deliver operating-system SIGINT/SIGTERM to the multi-request CLI. Broader real-process signal, failure and resume evidence remains assigned to C2.
- Windows runtime, live providers and private images were not used or verified.
- B5 review is Not accepted pending re-review of the documentation corrections; its code correction was verified in review. B4 review was accepted following Patch 013.
- Phase B is complete; Phase C and full Slice 5 acceptance are not complete.

## Acceptance

- [x] Request/attempt and terminal accounting reconcile under out-of-order, retry, stale/duplicate and partial-failure scenarios without conflating requests and images.
- [x] Existing verbose/concise output contracts, sanitized categories, channels, exits and progress semantics pass focused tests with no new report format.
- [x] Omitted/`1`, sequential/single-image, empty and dry-run compatibility have observed evidence; dry-run remains metadata-only.
- [x] `IMPL-B5-COMPLETED.md` is created and linked in Outputs with actual tests/version, file inventory and scope disposition.
