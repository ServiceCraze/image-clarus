# Step C4 — Run regression packaging and quality checks [TEST]

**Status:** Complete. C5, Phase C, and full Slice 5 closeout remain open. Review acceptance is separate.

**Scope deviations:** None. No Product Owner exception was needed. The Slice 5 REQ remains draft.

**Tested version and environment:** Image Clarus `0.4.19`; Linux; CPython `3.13.15` and `3.12.14`; ExifTool `13.55`. Full-suite results below were obtained after the final source and test changes. The installed artifacts were built from the corrected source. One supplemental cancellation-poll test was added after that build; it changed tests only, not the installed artifact's source. No Windows runtime was available or claimed.

## Files created, updated, and removed

- **Created:** `docs/slice-5/IMPL-C4-COMPLETED.md`.
- **Updated:** `README.md`; `docs/REQ-image-clarus.md`; `docs/HLD-image-clarus.md`; `docs/slice-5/REQ-slice-5.md`; `docs/slice-5/IMPL-PLAN-slice-5.md`; `docs/slice-5/IMPL-C3-COMPLETED.md`; `src/image_clarus/batch_execution.py`; `tests/unit/test_slice5_request_lifecycle.py`; `pyproject.toml`; and `uv.lock`.
- **Removed:** None. The production and test changes are the cancellation correction and its regressions described below; package metadata was synchronized to `0.4.19`.

## Regression and quality evidence

At `0.4.19`, with ExifTool available, the full sequential test command was `uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider`, run in separately selected Python 3.13 and 3.12 locked environments. Results:

| Runtime | Result |
| --- | --- |
| Linux CPython `3.13.15`, ExifTool `13.55` | `2289 passed in 973.19s` |
| Linux CPython `3.12.14`, ExifTool `13.55` | `2289 passed in 967.00s` |

Both final suites had no skips. Before the cancellation correction, the observed full-suite failures were `2283 passed, 4 failed` on Python 3.13 and `2286 passed, 1 failed` on Python 3.12. Preserve these as failed pre-fix runs, not green baselines. The initial attempt to invoke `uv` failed because it was absent from that command's `PATH`; after correcting `PATH`, the intended verification ran.

`uv lock --check` passed; `uv run --no-sync --locked --extra dev ruff check .` passed; `uv run --no-sync --locked --extra dev ruff format --check .` initially reported `267 files already formatted` and, after the completion record was added, `268 files already formatted`; focused version checks reported `2 passed, 56 deselected`; and `uv run --no-sync --locked image-clarus --version` reported `image-clarus 0.4.19`.

The fix adds POSIX `_wait` cancellation polling because `select` was not woken by closing a pipe from another thread. A real child process with a held pipe reproduced the failure before the correction and passed afterward. A supplemental cancellation-poll test was added later. The lifecycle-focused set reported `31 passed`; the initial focused set reported `124 passed` before the supplemental test was added. Neither focused count substitutes for the final full-suite results. No claim is made about a permanent deadlock or the exact observed pipe owner.

## Distribution and installed-artifact evidence

`uv build --out-dir "$DIST_DIR"` produced the following distributions from the corrected source:

- Wheel SHA-256: `1725744b77242b1f34929721930f1ab23e2a589546385e29265f9b5dd7ebd791`
- Source distribution SHA-256: `a9b8890fec3f600b49f2de7d2996375c2f70de0e3ecec80b0efbc6f10298985a`

The wheel was installed with normal dependencies using `uv pip install --python "$CHECK_ENV/bin/python" "$WHEEL"` into an isolated Python 3.12 environment and exercised outside the checkout with `PYTHONPATH` unset. The exact installed-command output and exit status were retained in isolated scratch; scratch host paths are omitted here. The installed CLI checks covered:

- Actual same-stage HTTP overlap at limit `2`, omitted/default limit `1`, exact image/stage sequential ordering, and default inter-stage overlap.
- Exact packaged-resource/source-byte comparisons.
- A real ExifTool XMP operation and source-byte preservation.
- All nine documented help entry points, the unchanged search stub returning exit `3` without provider calls, and category behavior.

These are controlled synthetic/provider-free checks except for the local HTTP test harness and real local ExifTool; no live provider, external service, or private image was used. The installed artifact contains the corrected source but predates the supplemental test-only addition; the final full test runs include that addition. Documentation edits after artifact creation are not represented as tested artifact contents.

## Reachability, privacy, and documentation checks

- Baseline/current production reachability audit: 38 modules and 88 import edges; zero cyclic strongly connected components. Function-local imports were included. Dynamic import behavior is outside static reachability analysis. No Slice 5 production orphan was identified.
- A bounded privacy scan checked 96 public text files for the targeted patterns and found no matches. This is not proof against every possible private detail or pattern.
- Local Markdown links, checklist/acceptance consistency, and whitespace were checked for this documentation update. No host-specific paths or private internal infrastructure details are recorded in the public docs.

## Limitations

- No Windows runtime evidence; Linux results do not establish Windows behavior.
- The privacy scan has bounded file and pattern scope, as stated above.
- No live provider was contacted. Controlled local-provider evidence does not establish remote-provider performance, throughput, or remote cancellation.
- No full suite or installed-artifact check is claimed for documentation edits made after the tested artifact; C5 owns final reconciliation and its own final-version checks.

## Acceptance

- [x] Full Python 3.13 and 3.12 regressions, actual ExifTool coverage, lint/format, lock, build and version checks have passing recorded results or an explicit Product Owner-approved exception for the affected criterion.
- [x] Installed-artifact overlap/compatibility/resources/CLI/category/XMP checks pass outside the checkout with no source-path injection, with exact artifact/runtime identities and limitations recorded.
- [x] Production reachability/orphan, static dependency/cycle, privacy, link, checklist and whitespace audits have concrete scope and disposition; no unapproved retained orphan remains.
- [x] All evidence is attributed to its tested version after the final source/test change; failures and skipped prerequisites are not presented as passes.
- [x] `IMPL-C4-COMPLETED.md` is created and linked in Outputs with commands/results, file inventory, limits and scope disposition.
