# Step C3 — Document verified concurrency behavior [DOCS]

**Status:** Complete. C4–C5, Phase C, and full Slice 5 closeout remain open. Review acceptance is separate.

**Scope deviations:** None. The Slice 5 REQ retains its draft status.

**Version and environment:** `0.4.18`; Linux; synthetic local input and a fictional environment credential. No live provider or private image was used.

## Files created, updated, and removed

- **Created:** `docs/slice-5/IMPL-C3-COMPLETED.md`.
- **Updated:** `README.md`, `examples/config.yaml`, `docs/REQ-image-clarus.md`, `docs/HLD-image-clarus.md`, `docs/slice-5/IMPL-PLAN-slice-5.md`, `docs/slice-5/REQ-slice-5.md`, `docs/slice-5/IMPL-C1-COMPLETED.md`, `docs/slice-5/IMPL-C2-COMPLETED.md`, `pyproject.toml`, and `uv.lock`.
- **Removed:** None. No production implementation was changed in C3.

## Evidence

- README and sample configuration describe the positive per-stage `max_concurrent_requests` setting with default `1`, YAML and ordered `--set` examples, independent limits with shared providers/models, serial stage-actor ownership, non-LLM ignore, sequential override, retry capacity versus initial image-admission budget, out-of-order results, timing-dependent category visibility, and local/remote cancellation limitations. They do not promise throughput or remote cancellation.
- Parent REQ and HLD identify Slice 5's implemented concurrency and link to the [C1](IMPL-C1-COMPLETED.md) and [C2](IMPL-C2-COMPLETED.md) records. Slice 4's historical single-request boundary and versioned evidence remain historical; C1/C2 evidence is not represented as installed-distribution or Windows runtime verification.
- The example YAML was parsed and checked: `desc`, `json`, and `xmp` each set the value to `1`; the provider stores an environment-variable name rather than a credential. CLI dry-run validation used a fictional credential and synthetic image. The exact new README multiline `--set` example was executed in an isolated scratch directory and returned exit `0`, with one admitted image and `runtime_dependencies=not_checked`. No provider request was made.
- The README command pass covered version/help and documented provider-free dry-run examples with synthetic fixtures. An initial harness attempt mishandled a quoted glob and exited `2`; the documented quoted form was rerun directly and passed. The new multiline example initially had doubled continuation characters; these were corrected, and the exact corrected text was executed successfully.
- The top-level, `process`, `init`, `state`, `state categories`, `state categories list`, `clear`, `rebuild`, and `search` help forms returned exit `0`. An exploratory `categories --help` at the top level returned exit `2`: `categories` is correctly nested under `state`; this was not a documented command.
- A final local Markdown link scan checked 154 links in the README, parent REQ/HLD, Slice 5 REQ/plan, and C1–C3 records. Two expected future outputs, C4 and C5 completion records, do not yet exist; all other checked links resolved. A targeted scan of those documents found no matches for private host-path or key patterns; this is scoped, not a claim that all private data anywhere in the repository was exhaustively excluded. The plan's C3 checkbox is checked and C4, C5 and Phase C remain open; `git diff --check` passed for the tracked C3 paths.

## Verification

At `0.4.18`, with ExifTool available:

```text
uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider \
  tests/unit/test_slice5_config.py tests/unit/test_cli.py \
  tests/unit/test_resources.py tests/integration/test_slice5_compatibility_cli.py
142 passed in 25.65s
```

`ruff check .` passed; `ruff format --check .` reported `266 files already formatted`; `uv lock --check` passed; and `image-clarus --version` reported `image-clarus 0.4.18`. The full suite of **2,287 passed** belongs to C2 at `0.4.17`, not this documentation change. Fresh Python-version matrix, full regression, packaging and installed-artifact checks remain assigned to C4.

## Subsequent progress

C4 subsequently completed fresh full-suite, quality, packaging, installed-artifact, reachability, privacy, and documentation checks at `0.4.19`; see [IMPL-C4-COMPLETED.md](IMPL-C4-COMPLETED.md) for exact results, failed pre-fix runs, artifact identities, and limitations. This later result does not change C3's `0.4.18` test attribution or imply completion of C5, Phase C, or Slice 5.

## Acceptance

- [x] README/sample and parent docs accurately describe verified controls, scope, compatibility and limitations with default `1` and no claim of additional stage workers.
- [x] Sample validation, provider-free documented command checks, local links and privacy checks have actual outcomes; no live calls or private inputs were used.
- [x] Historical evidence and REQ acceptance status are preserved; new implementation claims cite the appropriate Slice 5 records.
- [x] `IMPL-C3-COMPLETED.md` is created and linked in Outputs with file inventory, checks/version and scope disposition.
