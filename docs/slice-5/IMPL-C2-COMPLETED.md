# Step C2 — Verify concurrent failures, interruption, and resume

**Status:** Complete. This is not C3, Phase C, or Slice 5 completion. Review acceptance is separate.

**Scope deviations:** None.

**Tested version and environment:** Image Clarus `0.4.17`; Linux; Python 3.13; `uv`. Synthetic provider traffic used loopback only. Test images and responses were synthetic; no live provider, external host, or private image was used.

**Inputs:** [Slice 5 implementation plan](IMPL-PLAN-slice-5.md), [Slice 5 requirements](REQ-slice-5.md), and C1's real CLI/provider-boundary evidence in [IMPL-C1-COMPLETED.md](IMPL-C1-COMPLETED.md).

## Files created/updated/removed

- **Created:** `docs/slice-5/IMPL-C2-COMPLETED.md` (this record); `tests/integration/test_slice5_c2_failures.py`; `tests/integration/test_slice5_c2_http_faults.py`; `tests/integration/test_slice5_c2_repeated_failures.py`; `tests/integration/test_slice5_c2_resume.py`; `tests/integration/test_slice5_c2_signals.py`; `tests/integration/test_slice5_c2_validator_group.py`; `tests/unit/test_slice5_attributed_actor_failure.py`.
- **Updated:** `src/image_clarus/batch_execution.py`; `tests/unit/test_slice5_actors.py`; `tests/integration/test_slice5_concurrency_cli.py`; `tests/integration/test_slice5_fairness_cli.py`; `docs/slice-5/IMPL-C1-COMPLETED.md`; `docs/slice-5/IMPL-PLAN-slice-5.md`; `docs/slice-5/REQ-slice-5.md`; `pyproject.toml`; `uv.lock`.
- **Removed:** None.
- `pyproject.toml` and `uv.lock` carry the delivered `0.4.17` version/lock state.

## Implementation and scenario evidence

`src/image_clarus/batch_execution.py` keeps one serial actor per selected stage while the request ledger tracks independently pending requests and their continuation/generation identity. `_advance_driver` distinguishes a stage callback exception (an image-stage `internal` failure) from a protocol/coordinator fault that must escape to the actor-level fatal path. `_close_dispatch` closes the publication and request gates, settles queued work and preserves work already admitted to protected publication. The changes are exercised through the actual coordinator/CLI paths below; this record does not claim guarantees beyond those tests.

### E04 — Out-of-order, stale, duplicate, and mismatched completion

- C1's `test_real_cli_accepts_b_before_held_a_with_matching_artifacts` already observes B's real loopback response/artifact before held A; C2 adds `test_stale_and_duplicate_completion_delivery_is_ignored_and_summary_reconciles` in `test_slice5_c2_failures.py`. It instruments `_RequestLedger.accept` inside the disposable CLI process to submit a wrong-generation completion, then the matching completion and a duplicate. The trace asserts rejection of stale/duplicate delivery, a single terminal per image/stage, matching summary/request accounting, and successful outputs.
- `tests/unit/test_slice5_review_races.py` and the stage actor coverage exercise the actor-side stale/duplicate/late publication gates. These injected actor/unit tests are not substitutes for the real CLI/provider overlap evidence.
- Scope: stale/duplicate acceptance is explicitly instrumented at the CLI coordinator boundary; the synthetic injected delivery does not claim a naturally occurring remote stale response or prove every conceivable transport race.

### E09 — Request-local versus fatal failures (`S5-05`)

- `test_request_local_http_failure_obeys_policy_without_corrupting_accounting` in `test_slice5_c2_failures.py` runs a real CLI against a loopback HTTP provider returning a controlled 503 while a second HTTP request is held. It checks `continue`, `stop`, and `abort`, unrelated-image eligibility, downstream behavior, exact request/accounted results, and unchanged source bytes.
- `test_real_http_provider_fault_with_held_peer_obeys_policy` in `test_slice5_c2_http_faults.py` covers actual loopback timeout and invalid response-envelope faults with a pending peer under all three policies. `test_provider_child_request_fault_obeys_policy_with_peer_pending` in `test_slice5_c2_failures.py` separately injects disposable-child exit, malformed frame, missing frame, invalid frame, and timeout while another provider request is held; it exercises the production parent framing/deadline/cleanup/coordinator, but the faulty child response itself is synthetic and does not prove the unmodified provider worker naturally emits those faults.
- `test_repeated_request_local_failures_do_not_escalate_policy` verifies repeated request-local failures under `continue` and `stop` do not silently become fatal while infrastructure remains functional.
- `test_fatal_actor_or_coordinator_fault_aborts_under_every_policy` injects actor death or a coordinator invariant exception in the CLI child only after two real loopback requests are simultaneously pending. For all configured policies, it checks fatal abort, no later-stage dispatch, all terminal stage facts exactly once, truthful interrupted/not-attempted dispositions, cleanup observations, and preserved source bytes. `test_dispatch_close_settles_genuinely_queued_jobs_as_not_attempted` covers queued work at the coordinator boundary. `test_stage_continuation_exception_is_attributed_failed_internal` in `tests/unit/test_slice5_attributed_actor_failure.py` confirms `KeyboardInterrupt`/`SystemExit` raised by a stage continuation is categorized as the stage's internal failure, while the fatal abort is still reported; provider request accounting remains completed rather than being misclassified as a request failure.
- **RED history:** the initial actor-fault verification exposed six failures caused by fault misclassification. The continuation fatal-exception cases under `continue`/`stop` also failed before the fixes. This records those observed failures without assigning an unverified additional count. The focused tests were rerun after the fixes; no historical RED result is represented as a passing result.

### E10 — Shutdown, signals, and owned resources (`S5-05`)

- `test_signal_cancels_all_held_requests_then_fresh_cli_resumes` in `test_slice5_c2_signals.py` launches the real CLI and provider-worker children, holds two loopback requests, sends real SIGINT/SIGTERM to the process or process group, observes handled signals and child PIDs, and checks child reaping and subsequent fresh-CLI resume. `test_signal_cancels_multiple_requests_during_partial_response` covers interruption during a partial transfer; `test_signal_during_provider_child_creation_reaps_late_registered_child` covers delayed child registration.
- `test_repeated_group_signals_drain_validator_with_other_requests_pending` in `test_slice5_c2_validator_group.py` holds a real validator child and two other requests while sending repeated process-group signals, then checks the protected validator drain and owned-child cleanup.
- The signal/process-group tests are explicitly POSIX-only and skip on other operating systems. They demonstrate the tested Linux behavior, not Windows signal/process semantics, universal process-tree termination, or a product cancellation-time bound. Test deadlines are hang guards only.

### E11 — Publication, state, recovery, and fresh-process resume (`S5-03/04/05`)

- `test_sigterm_with_multiple_requests_then_fresh_cli_resumes_only_missing_outputs`, `test_signal_before_json_publication_preserves_artifact_and_state_then_resume`, and `test_repeated_real_signals_drain_admitted_json_write_without_accumulating` in `test_slice5_c2_resume.py` cover existing completed outputs, pending outputs, pre-publication interruption, already-admitted write draining, category accumulation timing, source-byte preservation, and rescan/resume by a fresh CLI process. `test_corrupt_optional_state_is_visible_and_does_not_block_real_cli` checks visible nonblocking optional-state error behavior.
- `test_admitted_protected_write_drains_after_another_actor_aborts` in `tests/unit/test_slice5_actors.py` directly controls actor/write ordering. The integration signal cases use real CLI processes and the production publication path; their filesystem barriers are test instrumentation, not proof for every filesystem or crash boundary.
- Recovery is verified only for the exercised synthetic sidecars and established backup/recovery tests in the focused set; no universal crash consistency, cross-process sidecar serialization, or remote-provider cancellation claim is made.

### E12 — Observable accounting and diagnostics (`S5-06`)

- The failure, repeated-failure, signal, and resume scenarios assert exact provider request/attempt counts, stage dispositions, terminal-event counts, per-image/stage identity, accounted progress, exit status, and sanitized output for their respective cases. Fatal-fault traces check exactly one terminal result per selected image/stage. `tests/unit/test_slice5_attributed_actor_failure.py` asserts one completed provider request event plus one internal stage terminal and one fatal abort event for a continuation exception.
- These checks establish accounting in the exercised cases; fully accounted progress is not interpreted as universal success. No new telemetry system or performance/throughput guarantee is claimed.

## Verification

Focused C2 verification at `0.4.17`, before subsequent formatting-only changes, reported `74 passed in 97.69s`.

At `0.4.17`, the current package CLI reports `image-clarus 0.4.17`; `uv lock --check` passed; `ruff check .` reported `All checks passed!`; and `ruff format --check .` reported `265 files already formatted`. The formatting changes after the focused run were formatting-only; the focused count is not relabeled as a post-format rerun.

An initial full run at `0.4.17` reported `1 failed, 2284 passed in 1080.71s`: the C1 same-image overlap test flagged coordinator wrapper intervals. Subsequent inspection found those intervals included post-forward bookkeeping and did not cover the actual stage continuation. The test instrumentation was revised to observe inspection, continuation and publication; a controlled handoff case and an overlap negative control were added. The fairness file then reported `4 passed in 17.40s`.

A second full run reported `1 failed, 2286 passed in 1062.82s`; an HTTP-fault test released its peer without first observing dispatch closure. Its abort cases now wait for the CLI's closure acknowledgement; subsequent focused abort cases passed 10 repetitions each, and the complete HTTP-fault file passed six tests. Two analogous fault tests were changed to await closure or a terminal failure instead of relying on elapsed time.

The final full suite at `0.4.17`, with genuine ExifTool on `PATH`, completed with no skips:

```text
uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider
2287 passed in 1047.27s
```

## Boundaries and remaining evidence

- Loopback provider HTTP faults use the genuine CLI/provider transport path. Child-exit/frame faults and actor/coordinator faults are explicitly injected in disposable subprocesses; they are evidence for the production parent handling of synthetic faults, not natural faults produced by an unmodified provider worker or an uninstrumented coordinator crash.
- Real SIGINT/SIGTERM and process-group coverage is POSIX/Linux-only. There is no Windows runtime evidence and no Windows guarantee.
- Local transport cancellation and child cleanup do not establish cancellation of remote computation or billing, or cleanup behavior for arbitrary external process trees.
- At C2 closeout, C3–C5 and Phase C remained open. C3 subsequently completed usage/current-document alignment at `0.4.18`; C4 subsequently completed the full Linux regression and installed-artifact evidence at `0.4.19`; C5 has since completed the reconciliation and recorded final `0.5.4` suites/version evidence. The initial CPython 3.13 failure and focused rerun remain separately attributed alongside the successful full rerun. The validator marker-ordering race remains unresolved; no cause or root fix is inferred. Parent post-edit documentation checks remain. This later progress does not change C2's `0.4.17` results or limitations.

## Acceptance

- [x] Request-local failures obey all three policies with multiple pending requests; actor/coordinator failures always abort, with evidence distinguishing real child faults from injected infrastructure faults.
- [x] Real handled SIGINT/SIGTERM, result/stop/publication races and protected-write draining preserve truthful outcomes and forbid new dispatch/publication after their respective gates close.
- [x] Spawn/registration/transfer/late-result races, owned child/helper cleanup, exactly-once finalization and fresh-process resume have observed evidence without leaks or hangs.
- [x] Sanitized diagnostics, signal/abort exits, state accumulation timing, source integrity and recovery remain compatible; platform and injection limitations are explicit.
- [x] `IMPL-C2-COMPLETED.md` is created and linked in Outputs with actual versions/results, file inventory and scope disposition.
