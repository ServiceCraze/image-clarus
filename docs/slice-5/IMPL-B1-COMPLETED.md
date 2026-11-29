# Step B1 — Add generic per-stage request configuration [CODE]

**Status:** Complete and ready for review. Review acceptance is separate.

**Scope deviations:** None.

**Version:** `0.4.7` on Linux, Python `3.13.15`.

**Requirements and plan:** [Slice 5 REQ](REQ-slice-5.md), [implementation plan](IMPL-PLAN-slice-5.md), [A1 configuration contract](IMPL-A1-COMPLETED.md).

## Files Created/Updated/Removed

- Created: `tests/unit/test_slice5_config.py` and this completion record.
- Updated: `src/image_clarus/config.py`, `pyproject.toml`, `uv.lock`, `docs/slice-5/IMPL-PLAN-slice-5.md`, and `docs/slice-5/REQ-slice-5.md` (progress link only).
- Removed: None.

## Implementation and boundary

Common stage defaults supply `max_concurrent_requests: 1`; selected-stage validation accepts positive integers but rejects booleans and other invalid values without echoing them. The existing YAML and override machinery owns layering, replacement, unknown-key checks, and selected-stage scope. XMP accepts the common leaf without a model or provider. Registry parity is tested without adding a configuration-to-registry production import. No CLI flag, provider implementation, stage actor, or scheduler was changed. This step does not implement same-stage request concurrency; operational non-LLM behavior and actual limits are owned by later steps.

## Verification

At `0.4.7` on Linux and Python `3.13.15`:

- `uv lock`, `uv sync --locked --extra dev`, and `uv lock --check` passed; `uv run --no-sync --locked image-clarus --version` reported `image-clarus 0.4.7`. Sync reported a hardlink-to-copy fallback warning and completed successfully.
- `uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider tests/unit/test_slice5_config.py tests/unit/test_config.py tests/unit/test_slice4_config.py tests/unit/test_cli_config_acceptance.py`: **173 passed in 15.57s**. Scenarios include all registered stages and defaults, strict types and values, YAML and ordered overrides, replacement and repair, unknown keys, unselected and management scopes, XMP static preflight, sequential configuration retention, and actual CLI dry-run and empty-batch paths. The tests were developed alongside the implementation; no historical RED result is claimed.
- `uv run --no-sync --locked --extra dev ruff check .`: passed; `uv run --no-sync --locked --extra dev ruff format --check .`: 241 files already formatted.
- An initial full-suite execution exceeded the tool deadline without a captured summary; it is not counted as a pass. A first background retry did not launch because `uv` was absent from that shell's PATH (exit 127). A subsequent full run using the resolved executable reported **3 failed, 2046 passed, 70 skipped**: the three wheel-resource tests could not find `uv` in their child-process PATH. Those three tests passed when rerun with `uv` available on PATH (**3 passed in 2.82s**).
- With `uv` on the child-process PATH, `uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider` completed: **2051 passed, 68 skipped in 904.26s**. Skipped tests are not claimed as exercised.

No live provider or Windows runtime was exercised. Configuration tests do not establish actual provider overlap or cancellation. Prior design and Slice 4 results retain their original version attribution.

## Acceptance

- [x] Defaults, valid values, strict rejection, YAML/`--set` precedence/parent replacement and unknown-key behavior pass focused tests for registered stages.
- [x] Non-LLM acceptance and existing selected-stage validation/preflight separation are preserved; no dedicated flag or unrelated behavior change is introduced.
- [x] Exact focused test/version checks and limits are recorded; configuration acceptance is not presented as runtime concurrency proof.
- [x] `IMPL-B1-COMPLETED.md` is created and linked in Outputs with accurate file inventory and scope disposition.
