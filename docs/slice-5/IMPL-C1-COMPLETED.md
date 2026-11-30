# Step C1 — Verify request concurrency through the real CLI [TEST]

**Status:** Complete. At C1 closeout C2–C5 and Phase C remained open; C2 was subsequently completed. Review acceptance is separate.

**Scope deviations:** None.

**Tested version and environment:** `0.4.14`; Linux; Python 3.13; genuine ExifTool 13.55 on `PATH`; `uv` on `PATH`. Provider calls used a synthetic HTTP server bound to loopback and fictional responses. No live provider, private image or external host was used. Actor tracing is explicit test-only subprocess instrumentation; HTTP arrival/completion and published artifacts are observed at the actual CLI/provider boundary.

**Inputs:** [Slice 5 plan](IMPL-PLAN-slice-5.md), [Slice 5 requirements](REQ-slice-5.md), [B1 configuration evidence](IMPL-B1-COMPLETED.md), [B4 actor evidence](IMPL-B4-COMPLETED.md), [B5 accounting evidence](IMPL-B5-COMPLETED.md), and [single-image pipeline regressions](../../tests/integration/test_single_image_pipeline.py).

## Files Created/Updated/Removed

- Created: this C1 completion record; `tests/integration/test_slice5_concurrency_cli.py`, `test_slice5_compatibility_cli.py`, `test_slice5_admission_cli.py`, and `test_slice5_fairness_cli.py`; and `tests/unit/test_slice5_fairness_arbitration.py`.
- Updated: `docs/slice-5/IMPL-PLAN-slice-5.md`, `docs/slice-5/REQ-slice-5.md`, `README.md`, `pyproject.toml`, and `uv.lock` for C1 status/evidence and the `0.4.15` closeout version.
- Removed: None.
- No production files were modified by C1.

## Scenario-to-test evidence

### Configuration, concurrency ceilings, and stage ownership (plan E01–E03)

- `test_real_cli_selected_stage_request_limits_and_refill` in `test_slice5_concurrency_cli.py` is parametrized for `desc` and `json` at limits `1`, `2`, and `3`. The loopback handler holds requests at explicit arrival/release barriers and records active/peak counts, stage, image and attempt. At each limit, the test observes the exact peak, releases requests, verifies refill to all eligible images, checks exact request identities and summaries, reads each output artifact, and asserts original image bytes are unchanged. For limit `1`, the HTTP no-arrival observation is supplemented by child-side actor instrumentation recording an eligible queued image and a capacity refusal at limit one; the refusal is not inferred from a short wait alone. Actor-turn/work/publication tracing separately verifies one actor identity and serial stage work/publication.
- `test_real_cli_unequal_stage_limits_share_provider_and_model` uses one loopback endpoint and one configured model for both stages, yet observes `desc=1` and `json=2` active concurrently, then observes JSON capacity refill. It verifies per-stage peaks, request/image identities, matching desc/JSON artifacts, exact summaries and unchanged image bytes. The same actor trace checks serialization independently for each stage. B4's actor-level `tests/unit/test_slice5_actors.py::test_independent_stages_use_independent_capacity_and_non_llm_ignores_limit` is the earlier synthetic actor boundary; this C1 HTTP test adds real CLI/provider-boundary proof for two actual selected stages.
- `test_cli_yaml_and_set_precedence_and_invalid_values` exercises actual CLI YAML versus `--set` precedence: a valid ordered override repairs an invalid YAML limit, and a later boolean override fails with the sanitized positive-integer diagnostic. `test_yaml_limit_is_accepted_by_actual_xmp_only_run` proves an XMP-only selected-stage execution accepts a configured limit with genuine ExifTool, makes no provider request and preserves source/JSON input. B1's `tests/unit/test_slice5_config.py` supplies exact broader configuration evidence included in the full regression run: `test_common_configuration_keys_match_every_registered_stage`, `test_each_registered_stage_resolves_positive_integer`, `test_each_registered_stage_defaults_to_one`, `test_selected_stage_rejects_non_positive_or_non_integer_values`, `test_leaf_override_wins_yaml_and_later_leaf_override_wins_earlier`, `test_yaml_value_is_overridden_by_set_leaf`, `test_parent_stages_replacement_restores_defaults_for_all_stages`, `test_parent_replacement_discards_previous_leaf_and_defaults_are_reapplied`, `test_leaf_override_after_parent_replacement_sets_new_value`, `test_invalid_known_value_in_unselected_stage_is_not_validated_until_selected`, `test_unknown_setting_in_unselected_stage_is_still_rejected`, `test_unknown_override_path_in_unselected_stage_is_rejected`, and `test_unknown_stage_is_rejected_even_when_not_selected`. These are actual full-suite evidence; C1's CLI cases add real-boundary evidence rather than presenting unit tests as HTTP concurrency proof.

### Out-of-order result and validation retry (plan E04/E05 C1 portion)

- `test_real_cli_accepts_b_before_held_a_with_matching_artifacts` holds image A's description response, observes B's response and artifact complete while A remains held and unpublished, then releases A. It checks all three exact provider identities, final artifacts/source bytes, and actor-side publication trace. This proves the C1 real-CLI B-before-A scenario; stale/mismatched/duplicate cross-boundary evidence remains assigned to C2 and E04 stays pending overall.
- `test_json_validation_retry_waits_for_other_request_capacity` holds image 1's JSON request while image 0 receives an invalid first response and requests validation retry. The actor instrumentation reports `occupied_before == 1` and `admitted == True` at limit `2`, before the held request is released; therefore the test establishes that the retry is admitted while another request still occupies capacity. It does **not** establish a capacity-blocked retry and this record makes no such claim. The test then verifies the retry reaches HTTP after release, the peak remains two, attempt identities are exactly first/retry/other-image, the original request snapshot is preserved despite subsequent sidecar mutation, feedback is carried, summaries count three requests/one retry, and output provenance/artifacts/source bytes are correct.

### Fairness and early forwarding (plan E06)

- `test_continuously_eligible_lanes_are_serviced_within_three_turns` exercises the production actor's lane selector for 90 performed turns using controlled ledger and driver collaborators, continually replenishing response, request, fresh ingress and deferred work. It checks the three-turn bound for the three actor lanes and fresh/deferred alternation. This is deterministic arbitration evidence, not a claim of sustained real HTTP traffic or a wall-clock bound. `test_capacity_and_dispatch_closure_make_lanes_ineligible` checks capacity and closed-dispatch eligibility at the same controlled boundary.
- The `0.4.16` correction checks every continuously eligible lane's age after every performed turn, including before its first service and after its last, and checks fresh/deferred alternation across the entire ingress sequence. The earlier assertion checked a lane only when served and inspected only the first 12 ingress turns.
- `test_bypass_confirmation_reaches_downstream_while_same_stage_requests_held` holds two real loopback description requests at the configured limit and observes persisted-description confirmation reach the JSON provider before releasing either. `test_ready_response_and_queued_request_progress_amid_bypass_confirmations` observes a released description response published and another eligible request reach the provider while other description and JSON requests remain held. The latter dispatch occurs after a description slot is freed, not while that stage remains full.
- Both real-CLI scenarios verify request identities, artifacts, source bytes and summaries. Explicit child-side instrumentation records actual stage inspection, continuation callbacks, and publication for both stages and checks for concurrent cross-stage activity on the same image. A controlled handoff test distinguishes the coordinator's post-forward bookkeeping from stage work; a negative control confirms that overlapping semantic intervals are rejected. The observations are limited to these controlled scenarios; no live provider or universal scheduling proof is claimed.

### Admission, correction, compatibility, and real ExifTool (plan E07/E08)

- `test_cli_admission_retry_runtime_skip_and_exclusion_at_limit_two` runs two admitted description requests at once with work budget two, injects a post-plan artifact mutation, and forces one JSON validation retry under `on_stage_failure: continue`. It asserts the expected request/stage identities, peaks, retry count, excluded image's lack of calls/artifacts, runtime-mutated image's downstream outcome, and unchanged image bytes.
- `test_cli_concurrent_corrective_inference_exceeds_twice_budget_without_refilling` freezes a one-image admission plan, then removes three predicted-existing descriptions behind a confirmation barrier. It observes three corrective images and simultaneous corrective requests at limit two; total work is four images (>2N), while the initially excluded image remains untouched and no admission slot is replenished. It checks all four exact provider requests, artifacts, source bytes and final counters. The `sitecustomize` hooks pause only at the named test barriers after plan freeze; they do not replace stage decisions or publication.
- `test_default_and_explicit_one_keep_single_image_cli_behavior`, `test_default_single_request_cap_with_multiple_eligible_images`, `test_sequential_mode_ignores_high_valid_limit_for_one_image`, and `test_sequential_high_limits_serialize_eligible_images_and_stages` verify omitted/default-one and explicit-one behavior, real single-image output, one-request maximum across eligible images, and image-first sequential processing despite high per-stage limits. The latter observes only one request active while its first response is held, then verifies both selected stages finish for both images.
- `test_empty_and_dry_run_do_not_require_xmp_runtime_or_write` verifies a valid empty XMP selection and metadata-only XMP dry-run without ExifTool in the isolated PATH, provider calls, runtime dependency probe or filesystem changes. This is distinct from the real ExifTool XMP execution in `test_yaml_limit_is_accepted_by_actual_xmp_only_run`.
- `test_single_image_pipeline.py::test_combined_and_default_persisted_handoff` (two cases, omitted/default stages and explicit `desc,json`), `::test_desc_only`, `::test_json_only_existing_description`, `::test_json_only_missing_description`, `::test_skip_and_explicit_regeneration`, and `::test_independent_processes_consume_persisted_snapshot` were included in the focused run and preserve the established single-image, subset, persisted-handoff, missing-prerequisite, skip/regeneration and independent-process boundaries. The parent full-suite run at `0.4.14` also included `tests/integration/test_slice4_c1_overlap.py::test_real_cli_stages_overlap_and_sequential_is_image_first`, `::test_bypass_candidate_reaches_json_while_upstream_inference_is_held`, and `tests/integration/test_stage_lifetimes.py::test_cli_full_stage_lifetimes`, providing the inherited cross-stage overlap/default-one/early-forwarding and real stage-lifecycle regression boundary. The prior [Slice 4 C1 record](../slice-4/IMPL-C1-COMPLETED.md) supplies the historical scope and limitations; these results are not relabeled as Slice 5-specific tests.

### Cleanup boundary

The C1 test harnesses use `finally` cleanup for their subprocesses and loopback servers and surface cleanup failures; the admission tests likewise release barriers and join/close their server. `test_case_cleanup_closes_server_if_child_communicate_raises` verifies cleanup still closes the server and waits/kills the child when synthetic `communicate()` fails. Test-level original-byte assertions are described above. These are controlled Linux test-process cleanup observations, not C2's real signal/failure matrix or C4 installed-distribution cleanup evidence.

## Verification

The parent run executed the focused C1 boundary set at `0.4.14` with genuine ExifTool 13.55 and `uv` available on `PATH`:

```text
uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider \
  tests/integration/test_single_image_pipeline.py \
  tests/integration/test_slice5_concurrency_cli.py \
  tests/integration/test_slice5_compatibility_cli.py \
  tests/integration/test_slice5_admission_cli.py
27 passed in 60.59s
```

The stable full regression suite completed at `0.4.14` on Linux after the tree stopped changing:

```text
uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider
2224 passed in 996.42s
```

No tests were skipped in that stable run. An earlier run while files were changing reported **5 failed, 2215 passed**; it is not the final result and is not presented as a passing run. The subsequent stable full run above passed. Full-suite output is attributed only to `0.4.14`, not to this closeout's `0.4.15` version.

At `0.4.14`, Ruff lint passed across 255 files (`ruff check .`: `All checks passed!`). After the closeout version bump, `uv lock` and `uv lock --check` passed, `uv sync --locked --extra dev` installed the `0.4.15` package, and `uv run --no-sync --locked image-clarus --version` reported `image-clarus 0.4.15`. A post-bump focused rerun without ExifTool on `PATH` reported `24 passed, 3 skipped in 51.40s`.

At `0.4.15`, a full run including the initial fairness CLI tests reported `2226 passed in 985.76s`; it preceded the arbitration tests and expanded interval instrumentation. After those additions, the focused arbitration and fairness CLI files reported `4 passed in 16.20s`; `ruff check .` passed and `ruff format --check .` reported 258 files already formatted. The fresh full suite, with genuine ExifTool 13.55 available and the expanded tests in place, reported `2228 passed in 952.06s` with no skips:

```text
uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider
2228 passed in 952.06s
```

At `0.4.16`, the corrected focused arbitration and CLI fairness files reported `4 passed in 12.89s`; Ruff lint passed, the format check reported 258 files already formatted, and the CLI reported `image-clarus 0.4.16`. The fresh full suite, with ExifTool available, reported `2228 passed in 1015.32s` with no skips:

```text
uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider
2228 passed in 1015.32s
```

Disposable-copy mutation probes confirmed that the corrected test fails when a request lane is never served, when it is served once and then starved, and when ingress alternation breaks after the first 12 ingress turns. An initial probe accidentally imported the unmodified package and passed; it was discarded, and the isolated package-copy probes produced the expected failures. No production change was made.

## Boundaries and remaining evidence

- The provider is a synthetic loopback server, not a live provider. Actor serialization is established through explicitly labeled child-process instrumentation; it is not inferred from HTTP overlap.
- C1 closed only its own work. At C1 closeout, C3 usage documentation beyond the required current-status/index cross-links, C4 installed-artifact/Python 3.12/package/build gates, and C5 final requirement reconciliation remained open. The [C3 record](IMPL-C3-COMPLETED.md) subsequently records completion of its usage documentation scope; C4 and C5 remain open. C2's real signals, concurrent failure/shutdown/resume and stale-result cross-boundary scenarios were addressed in the [C2 record](IMPL-C2-COMPLETED.md).
- Linux was tested. No Windows runtime claim, remote cancellation/billing claim, throughput guarantee, or installed-wheel claim is made.
- At C1 closeout, E04, E09–E11, E12's broader C2 portion and E13 remained pending. Subsequent [C2 evidence](IMPL-C2-COMPLETED.md) addresses E04 and E09–E12; E13 remains pending. No full Slice 5 or Phase C completion is claimed.

## Acceptance

- [x] Actual CLI/provider barriers prove limits `1`, `2`, `3` and independent stage ceilings, including shared-provider/model cases; actor-side serialization is separately demonstrated.
- [x] Out-of-order B-before-A completion and retry capacity show correct artifacts, identities, counts and ordering without duplicate work.
- [x] Admission/correction/exclusion and generic config/non-LLM/sequential/default/single-image/empty/dry-run cases have actual boundary-specific evidence.
- [x] Tests preserve source bytes and clean up all spawned test servers/processes; missing prerequisites or skipped cases remain explicit unsatisfied evidence, not a pass.
- [x] `IMPL-C1-COMPLETED.md` is created and linked in Outputs with exact commands, versions, per-scenario evidence, files and scope disposition.
