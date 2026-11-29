# Step A2 — Freeze lifecycle safety and implementation readiness (COMPLETED)

**Date:** 2026-11-27

**Status:** Complete and ready for review. Phase A design is complete; implementation and separate review acceptance are not claimed.

**Scope deviations:** None.

**Delivery version:** `0.4.6`. This is a design/documentation delivery with synchronized package metadata, not an implementation of configurable request concurrency.

**Authority:** [Slice 5 requirements](REQ-slice-5.md), [implementation plan](IMPL-PLAN-slice-5.md), [A1 frozen driver/configuration contract](IMPL-A1-COMPLETED.md), [parent requirements](../REQ-image-clarus.md), and [architecture](../HLD-image-clarus.md). The Slice 4 records linked by the plan remain version-attributed historical evidence.

## 1. Summary and selected approach

Retain one long-lived actor per selected stage, disposable provider children, the existing private frame protocol and the A1 `StageDriver` API. Add a request ledger in the existing coordination module; actors resume individual drivers using ready completions rather than nesting a whole-image provider wait. There is no provider/model-global scheduler, new transport dependency, new public interface or new failure/retry policy.

The request slot ends only after local transport cleanup is confirmed and its transport thread has exited and been joined. A received frame alone is insufficient. An unconsumed clean response retains its driver/identity/result but no request slot. This conservative boundary prevents replacement requests from overlapping unreaped local work. It does not reserve capacity for the lifetime of an image or for actor validation/publication.

All names below marked **selected addition** describe future implementation, not existing source. The disposable contract probe is a model of these decisions, not production or real child-process proof.

### Alternatives disposition

| Choice | Disposition and reason |
| --- | --- |
| Increase the existing stage counter but retain nested `_await()` | Rejected: the actor still cannot dispatch another image while waiting, so this does not deliver same-stage overlap. |
| More stage workers or transport-thread continuation execution | Rejected: violates serial stage decisions/publication and single-actor ownership. |
| Replace child isolation with an asynchronous HTTP scheduler | Not selected: unnecessary transport redesign, weakens the inherited local termination boundary and expands this slice. |
| Release at frame arrival or before transport/helper cleanup | Rejected: allows a free slot to hide an owned child/helper or still-starting transport. |
| Hold the slot until actor validation/publication or image finalization | Rejected: couples request capacity to stage work and can strand retries behind completed requests. |
| Request ledger plus bounded actor-lane round robin | Selected: uses current module boundaries, allows B-before-A completion and has deterministic ownership/fairness checks. |

## 2. Baseline findings and compatibility boundary

The inspected production path is `_ConcurrentCoordinator._run_thread()` → `_process()` → `_run_stage()` → synchronous `drive()` with `_submit()`/`_await()`. `_submit()` already creates a transport thread and `ChildProvider`; `_await()` runs confirmations, not additional same-stage inference. The current `_stage_requests`/`_pending`/`_children` layout assumes one current request per stage. These are replacement targets, not an additional supported scheduling API.

`ChildProvider.call()` already preserves timeout/frame categories, sends credentials only through private stdin framing, registers then rechecks cancellation after spawn, and invokes `terminate()` before returning. `terminate()` currently detaches `_process` before reap and uses `_unreaped` for failed reap/helper join. That boolean alone is not a cleanup-completion certificate. B3 must retain failed cleanup handles and surface an infrastructure failure; a `provider_unavailable` result cannot authorize slot reuse while resources remain live. A process-start exception with no process is a request-local failure, not inherently an actor failure.

`PublicationGate.begin()/stop()` already serialize publication admission; `GatedArtifacts.write()/recover()` drain admitted mutations. Keep that boundary separate from accepting a provider result. An inspection can itself recover an artifact, so the same gate applies before recovery, not just final `Publish`.

`BatchReporter` reconciles sanitized request nonces with image/stage/generation/attempt/retry fields and requires matching request-start/result sets. Preserve that reducer contract. `_finalize_locked()` currently performs state work while holding the coordinator condition; B4 separates a once-only finalization claim from that blocking work so an unrelated finalizer cannot block shutdown or result registration. This is a lifecycle-boundary change, not a change to category eligibility or storage semantics.

## 3. Exact ownership, collections and interfaces

All additions in this section live in `src/image_clarus/batch_execution.py`; A1's driver and publication helper remain in `src/image_clarus/stage_protocol.py`. No new production module or dependency is selected.

### Identities and retained objects

- `ContinuationKey = tuple[int, str, int]`: image ID, registered stage name, plan generation. Preserve A1's one live driver for that key and at most one outstanding attempt per driver.
- `RequestKey = tuple[ContinuationKey, tuple]`: continuation key plus the **full** stage-issued opaque request ID. Do not substitute its public nonce, the stage name alone or the image path alone. `_request_metadata()` remains the reporting-only projection.
- Extend existing `_PendingRequest` to retain `key`, exact `request`, owning `ChildProvider`, `thread` or explicit not-started state, transport completion/result, cleanup outcome, cancellation flag, capacity-release latch and request-result-report latch. It contains no callable that executes stage policy on a transport thread. Stage contexts stay with the actor's driver.
- The ledger owns `pending: dict[RequestKey, _PendingRequest]`, `occupied: dict[str, int]`, `live_attempt: dict[ContinuationKey, RequestKey]`, `completed: dict[str, deque[RequestKey]]`, and retained transport/child handles. Retain each request until its observation/retirement and cleanup obligations are satisfied; releasing capacity does not erase the response.
- Each actor owns `drivers: dict[ContinuationKey, StageDriver]`, `response_ready: deque[RequestKey]`, `request_ready: deque[ContinuationKey]`, and `deferred_work: deque[ContinuationKey]`. The existing coordinator ingress deque owns uninspected/confirmation candidates. Queue-membership sets prevent duplicate enqueue. Actor-only collections are not mutated by transport threads.
- Existing per-image `_jobs`, `_owners`, `_active`, `_services`, `_finalized` remain authoritative. A suspended image is active/owned, not queued downstream. Add a coordinator `_finalizing` claim set for exactly-once service finalization. The actor identity is distinct from all these per-image identities.

### Selected addition: `_RequestLedger`

```python
class _RequestLedger:
    def __init__(
        self, limits: Mapping[str, int], condition: threading.Condition, *, stop=None
    ): ...
    def has_capacity(self, stage_name: str) -> bool: ...
    def reserve(
        self, key: ContinuationKey, request: Request
    ) -> _PendingRequest | None: ...
    def launch(self, pending: _PendingRequest) -> None: ...
    def poll_ready(self, stage_name: str) -> tuple[_PendingRequest, ...]: ...
    def accept(self, pending: _PendingRequest) -> ProviderResult | None: ...
    def close(self) -> tuple[_PendingRequest, ...]: ...
    def cancel_and_join(self, pending: _PendingRequest) -> None: ...
    def retire(self, pending: _PendingRequest) -> None: ...
    def drain(self) -> None: ...
```

These are internal methods, not a new provider interface. They use the coordinator's shared reentrant condition for short metadata transactions; `stop` is the existing token, not a new cancellation source. `limits` contains selected LLM stages only, derived generically from `uses_llm` and resolved settings; XMP or any other non-LLM stage gets no request ledger entry. Sequential and explicit single-image routes do not use the concurrent ledger. A default-one concurrent batch still has one actor per stage and inter-stage overlap.

| Method | Exact behavior |
| --- | --- |
| `has_capacity` | Advisory locked check, never permission by itself. Unknown stage is an invariant error. |
| `reserve` | The coordinator first validates live generation/owner under the shared condition and calls this method in that same reentrant critical section. The ledger checks dispatch/raw stop state, duplicate key/live attempt and stage ceiling; increments occupancy and registers the attempt **before** any child/thread launch. Return `None` only for closed dispatch or exhausted capacity. Duplicate/invalid live ownership is a sanitized invariant exception, not capacity exhaustion. A retry gets a new attempt key and must reserve again. |
| `launch` | Called once after the actor invokes `driver.request_started(pending.request)`. If closure won after reservation, do not launch; record a clean synthetic interrupted transport completion for that admitted attempt. Otherwise register the transport thread before starting it, with start/joinability serialized under the condition. Thread-start failure records a clean request-local `provider_unavailable` completion. No stage callbacks run here. |
| `poll_ready` | Observe completed transports for this stage. Outside the condition, join only threads already known not alive; confirm child/helper cleanup, then atomically release capacity once and append each completion to the actor's response lane once. No callback, driver resume or publication. A completed transport with failed cleanup raises a sanitized fatal invariant/cleanup error and retains its handles/slot for cleanup, rather than masquerading as a normal reusable slot. |
| `accept` | On the actor thread, the coordinator first checks owner/generation under the shared condition, then calls this method in that same critical section. The ledger checks dispatch/raw stop state, matching live attempt and unconsumed clean result, and claims consumption once, retaining the accepted result for possible supervisor accounting. Return the exact matching result; return `None` for closure, previously consumed delivery or a stale external envelope. An inconsistent live registry is fatal, not a silently dropped live obligation. No stage code executes under the lock. |
| `close` | Idempotently close reservation and acceptance, flag all live requests cancelled, snapshot handles and notify all actors; the coordinator calls this in its atomic dispatch-close transition. No blocking child operation. The returned snapshot is not an exhaustive final cleanup list: delayed registration remains owned. |
| `cancel_and_join` | Outside the coordinator condition, cancel the request, terminate/reap its child, wait for the registered transport and pipe helpers, and recheck for a child registered after cancellation. Exactly-once cleanup ownership serializes concurrent cleanup callers. Keep handles until success; failure escalates to fatal cleanup, not a released token. |
| `retire` | Remove an attempt only after capacity release, result accounting and actor/supervisor settlement; remove its live-attempt entry only if it still names that attempt. Repeated retirement of the same already-retired attempt is harmless; cannot erase another attempt. |
| `drain` | After dispatch closure, repeatedly snapshot the retained registry, cancel/join outside the condition, accept no new launch, and settle clean completions until no registered or starting transport/child/helper remains. Joinability registration prevents a snapshot from joining a thread before `start()`. Never rely on one initial child snapshot. |

`ChildProvider` gains the selected read-only `cleanup_complete: bool` property. It becomes true only when no owned process, pipe helper or cleanup-in-progress remains and no reap/join failure remains unresolved. Preserve handles on a failed cleanup attempt; serialize termination ownership so a second caller cannot mistake a temporarily detached handle for completion. Do not acquire the coordinator condition while holding a provider's lock; cancellation checks and handle snapshots must not create that reverse lock edge. `cleanup_complete` is read outside the coordinator condition and its completed outcome is copied into ledger metadata. No `kill`, `wait`, stream close, thread join, stage/observer callback, state operation or artifact operation runs while holding the coordinator condition. Starting a previously registered thread is the sole short launch operation permitted in that metadata critical section; its target does no stage work.

The transport entry point catches ordinary transport exceptions into the existing sanitized request-local category, records its completion in `finally`, and notifies the condition. Unexpected `BaseException`, an invalid registry transition or incomplete local cleanup records a fatal transport-infrastructure fact; it is not converted into successful cancellation. A thread publishes completion immediately before exiting; actors use a short timed condition recheck (existing `0.01`-second cadence is suitable) as well as notifications so notification-before-thread-exit cannot strand a response. Polling cadence is not a product latency promise.

### Actor/coordinator handoff additions

```python
# Methods on the existing _ConcurrentCoordinator; all selected additions.
def _actor_turn(self, stage_index: int) -> bool: ...
def _record_request_result(
    self, pending: _PendingRequest, result: ProviderResult
) -> None: ...
def _settle_owned(self, stage_index: int) -> None: ...
```

`_actor_turn()` performs at most one eligible lane turn described in §5 and returns whether it did work. `_record_request_result()` claims the pending attempt's report latch under the condition and emits the existing sanitized result fact once outside it; actor callbacks and supervisor cancellation both use it. `_settle_owned()` settles all the stage's active/suspended/deferred images after closure, not merely the last local `job`. Normal live actors own their settlement. The supervisor takes over only after an actor exits/dies and is joined; it never runs that actor's stage logic or races a live admitted publication.

Keep `_submit()` and `_await()` as production adapters in B3 for the current one-request caller. B3 `_submit()` reserves/launches through the ledger and returns that exact pending handle; B3 `_await()` polls/accepts it while preserving existing confirmation servicing. The new higher-limit helper is exercised directly, with no runtime feature flag. In B4 the concurrent path uses `StageDriver` and ledger methods directly, eliminating the nested concurrent `_await()` path once its remaining callers are gone. Supported synchronous `drive()` hooks survive as A1 specifies; they are not the obsolete concurrent wait path.

## 4. Capacity and attempt transition matrix

`0 <= occupied[stage] <= configured_limit[stage]` always. In addition, actual locally starting/running/unclean provider invocations cannot exceed occupied capacity. Different stage counters never share a provider/model bucket. An admitted dispatch attempt is not another image admission.

| Transition | Slot | Required disposition |
| --- | --- | --- |
| Queued inspection, `WorkRequired`, request merely prepared | None | No request-start event and no provider launch. Retain exact context. |
| Successful reservation | Acquire once | Register key/owner first; actor calls A1 `request_started()` exactly once immediately before the admitted dispatch attempt. |
| Stop before reservation | None | No request event; settle stage according to whether stage work started. |
| Stop after reservation, before thread or child start | Still occupied until clean completion | Emit the admitted attempt's start and one interrupted result even if no child starts. A1 observers remain actor-owned. No replacement launch after closure. |
| Thread start fails; spawn fails without creating a child; request encoding/configuration fails | Release at clean completion poll | Preserve request-local category, one result, no retry invented by the ledger. |
| Valid/error response or malformed/missing frame, deadline/HTTP failure | Hold through terminate/reap/helper/transport completion | Release once after cleanup, then actor accepts result and drives existing stage policy. Cleanup failure overrides the request-local path with fatal cleanup. |
| Clean response waiting for actor | Already released | Retain response and driver/identity; no stage advancement before acceptance. |
| Actor validates result and emits a retry | Previous slot remains released | Enqueue new request at the tail of `request_ready`; acquire anew. Preserve attempt/nonce, snapshots and validation-feedback history. |
| A different image fills a released slot before retry is ready | Retry has no slot | Retry waits in the same FIFO as other prepared attempts; no preemption, reservation for the image or capacity bypass. |
| Duplicate completion notification/cancel/retire | No second decrement | Ignore duplicate delivery of the same settled attempt; malformed live registry state is fatal. |
| Actor dies with several occupied attempts | No speculative release | Supervisor closes all dispatch, cancels/joins requests, records outstanding results and settles every owned image after actor exit. |
| Cleanup not confirmed | Remains occupied and owned | Fatal infrastructure path, no reuse and no clean shutdown assertion. |

A1 `request_started()` is called after reservation and before launch, including start failures. If the observer itself raises, the attempt remains registered and the actor dies into the fatal cleanup path. The supervisor reconciles any start fact actually emitted; it must not fabricate a second start or replay a failed observer. An exceptional observer/emitter corruption is reported as internal accounting failure rather than falsely claiming a fully reconciled summary.

After normal acceptance, the actor records the result through the A1 observer, advances the driver, then retires the completed attempt before scheduling a new reservation for that driver's next request. A retry can be prepared while the previous result is being handled, but cannot reserve while its predecessor remains the live attempt. If advancing fails, the supervisor owns retirement and preserves any result already accepted/reported.

## 5. Actor arbitration and wakeups

Use three actor lanes, round-robin, with **one boundary turn per lane** and a retained next-lane cursor:

1. **Responses:** accept one clean matching ready response and call its driver `advance(result)` on this actor. Route the returned `Request`, `Publish` or `Terminal` to its next boundary. Do not block behind the oldest submitted request. A `Publish` is performed on this actor through the existing gated artifact service and its exact acknowledgement is consumed before the actor runs another image's stage work.
2. **Prepared requests:** reserve/announce/launch the oldest eligible `request_ready` attempt if capacity exists. New attempts and retries join the same FIFO; no retry priority or image-lifetime slot.
3. **Ingress/work:** inspect one fresh candidate or advance one deferred `WorkRequired`. Alternate fresh and eligible deferred sources when both exist. Fresh inspections/confirmations remain eligible at full request capacity; if they require work, retain the exact `WorkRequired` once in `deferred_work`, not another raw inspection entry. Deferred LLM transformation is eligible only with advisory free capacity; once it emits a request it joins the prepared FIFO and still must reserve. Non-LLM stage work is serial and does not consult capacity.

After a lane turn, advance the cursor even if more of that lane remains. Skip ineligible/empty lanes without repeatedly consuming one candidate. Drain transport notifications into the response lane before selection. If no lane is eligible, wait on the shared condition with a timed shutdown/completion recheck; never spin on a full-capacity deferred item. Notify on reservation release/completion, new ingress, stage forwarding, close/stop and actor exit/failure.

For continuously eligible lanes, each gets a turn within three performed lane turns; within ingress, alternating sources prevents deferred work or confirmations monopolizing it. Each FIFO entry has finitely many predecessors and new entries append behind it. This is a turn-based non-starvation argument conditional on existing stage/OS operations returning, not an absolute time bound or a saturation guarantee. A stage's synchronous validation or protected write may delay its next turn; no additional stage thread is introduced to conceal that delay. The inherited eight-confirmation nested-wait rule is superseded by this bounded lane arbitration in B4; remove its constant only if the production-use audit finds no remaining consumer.

## 6. Stop, result, publication and finalization ownership

The coordinator's condition serializes request reservation, result-consumption claims, dispatch closure, actor ownership changes and finalization claims. Publication admission has its own short gate lock. Closure calls `gate.stop()` before making the closed state visible to further dispatch, while holding the condition; gate code never acquires that condition, and no child cleanup happens in either critical section. Raw `StopToken` checks also refuse new operations before coordinator observation catches up.

| State when stop/abort wins | Owner and required outcome |
| --- | --- |
| Uninspected coordinator ingress/confirmation obligation | Close dispatch; settle unstarted stages without running inspection. On configured/fatal abort use `not_attempted` / `batch_aborted`; handled signals retain inherited interrupted settlement. |
| Deferred `WorkRequired` or prepared but unreserved request | Stage actor retains the driver until settlement. No new dispatch; active stage becomes interrupted, later stages are not attempted on abort. No invented request event. |
| Reserved/spawning/provider pending | Ledger retains all handles through delayed registration, cancellation, reap and join. The admitted attempt receives one result; active stage is interrupted unless a real terminal outcome already exists. |
| Clean response ready, not accepted | Stop wins consumption claim; do not resume or validate. Record interrupted result for the cancelled attempt and retire after cleanup. No publication. |
| Response accepted immediately before stop | Acceptance does not authorize dispatch of a retry or publication. Actor checks stop at the next boundary; preserve a known real failure/terminal result, otherwise interrupt. An accepted request result remains its true result, not a second cancellation result. |
| Actor running stage preparation/validation | No concurrent supervisor stage execution. Check closure on return to the next protocol boundary; use existing subprocess timeout/cleanup and no new writes. No claim that arbitrary synchronous Python/OS work is preempted. |
| Publication/recovery ready, admission not won | Gate refuses; no mutation begins. Preserve existing `PublicationRefused` reduction, not an invented successful acknowledgement. |
| Publication/recovery admitted before closure | Existing transaction drains on its owner; preserve real success/failure and exactly one acknowledgement/terminal result. Do not overwrite it with an interrupted placeholder. |
| Stage terminal, image not finalizing | Preserve authoritative terminal outcome; settle remaining selected stages and finalize once. Never start a downstream stage after closure. |
| Image finalizing | One `_finalizing` claim prevents duplication. Finish already-entered state transaction/cleanup under existing state stop semantics; no new optional accumulation after a handled signal. Emit one finalization and close state once. |
| Actor exits unexpectedly | Fatal batch abort regardless of policy. Join actor first, preserve recorded real outcomes, then supervisor settles all its owned images/requests and closes services. Never rely on a single local `job` variable to find suspended images. |

### Cleanup sequence and lock discipline

1. Observe handled signal or fatal/configured abort and atomically close publication admission, ledger reservation/acceptance and coordinator dispatch. Notify all actors. Closure is idempotent; a fatal cause is never downgraded to request-local continuation.
2. Snapshot owned attempts under the condition, then cancel/terminate outside it. Registration-before-launch and register-then-recheck after `Popen` cover a child created after the first snapshot. A delayed spawn retains both its slot and transport owner until the returned child is registered, cancelled and reaped.
3. Live actors finish admitted mutations and settle every driver they own. Actor death transfers settlement only after join. Record cancelled request results centrally without calling stage continuations from the supervisor or transport threads.
4. Drain the complete retained transport registry, not a single child snapshot. Join transport threads and all provider pipe helpers, confirm reap, release clean slots once and retire settled attempts. Drain the publication gate and join actors; recheck registries afterward because late registration may have occurred during the first drain.
5. Complete per-image finalization once. Only then build final ordered results and report the existing exit precedence. A cancellation request, empty actor queue or zero occupancy alone is not shutdown completion.

Existing per-call/reap allowances remain hang guards and diagnostics, not permission to abandon a live resource. A failed cleanup is fatal and retains the handle for escalation/recheck; never clear it merely to make the registry empty. OS process creation/reaping is not generally interruptible and an unrecoverable OS failure cannot be given a hard elapsed-time guarantee. Report that failure explicitly; do not claim clean completion or remote cancellation. This slice adds no cancellation-latency SLA and cannot prove termination of remote server computation.

### Per-image state lifetime

Services stay attached to the image across all suspended turns and selected stages. `_finalize()` claims the image and snapshots stable outcomes/services under the condition, performs existing `accumulate_categories()` and state close outside it, and commits `_finish_locked()`/`image_finalized` once in a `finally`-protected lifecycle. All callers of `_finalize_locked()` must migrate to claim-then-run finalization; do not perform external I/O from a helper whose caller still holds the condition. Queued settlement collects finalization work under the lock and executes it after releasing the lock.

Retain existing eligible persisted-JSON accumulation after the **last selected stage**, including valid skipped JSON, its enabled default, visible nonblocking diagnostics and no primary-result rewrite on optional state failure. Do not accumulate merely because an intermediate JSON request completed. Handled signals suppress new optional accumulation; an already-entered state transaction follows existing stop/rollback rules. Cross-image visibility remains timing-dependent. No global category snapshot/barrier is added.

## 7. Failure and event contract

| Condition | Reduction |
| --- | --- |
| HTTP/provider error, timeout, bad/missing frame, clean child exit failure | Existing sanitized request-local category and stage result. `continue` may run later selected stages for that image using valid persisted inputs; `stop` suppresses that image's later stages; unrelated images remain eligible under both. |
| Stage-owned validation-feedback retry | Existing retry policy/snapshot; new request key and slot reacquisition, no new image admission. Exhausted validation follows existing failure policy. |
| Request-local failure with configured `abort` | Preserve failed image's true result; stop new dispatch/publication and settle other active/queued work through §6. |
| Dead actor, unexpected stage/observer exception, live ledger invariant violation, unreaped owned resource | Fatal batch abort under every policy. Preserve real protected outcomes and fail visibly; never relabel as ordinary provider failure to continue. |
| Duplicate/late/stale external completion | No second callback, event, continuation, decrement, publication or terminal outcome. A conflicting live ownership registry is a separate fatal defect, not an external stale-envelope success. |
| Handled signal alongside another failure | Preserve existing signal exit precedence and partial factual outcomes; do not erase earlier completed/failed results. |
| Optional state error | Existing sanitized diagnostic, nonblocking primary result; state lifetime still closes once. |

Event schema and report format do not change. Preserve `ExecutionEvent`, `_Emitter`, `_request_metadata()` and `BatchReporter` ownership:

- `stage_evaluated` occurs once at the first authoritative inspection. Rechecks/driver turns do not evaluate the stage twice.
- `transform_started` comes only from the A1 per-driver once-only callback at each stage's existing semantic point, not request count or slot reservation.
- `provider_request_started` corresponds to each successfully reserved/admitted dispatch attempt. A merely prepared request has none. Start/spawn failure after reservation still has one start/result pair. `StageDriver.request_started()` remains the method name; it is not the event identifier.
- `provider_request_result` is emitted once via `_record_request_result()`, using the same nonce/image/stage/generation/attempt/retry identity as its start. Normal driver result observers and shutdown-supervisor settlement share the same report latch. For a result accepted before closure, preserve its actual category/content eligibility; for a cancelled unaccepted attempt emit the existing interrupted category, never the late unaccepted success.
- Normal `StageDriver.advance()` invokes the A1 result observer only on the actor. Shutdown may settle a started request without resuming its driver; the centralized report path emits the required result without invoking stage code. Never call `advance()` just to balance a cancelled counter.
- `stage_terminal` is one authoritative disposition per selected image/stage, including failures, interruptions and not-attempted outcomes; `image_finalized` is once per image. Forward only after a real terminal result allows it.
- Preserve distinct admitted/actual LLM-image and corrective-image sets, evaluated/transformed counts, validation retry counts, planned denominators, channels, redaction and exit precedence. B5 checks reducers independently rather than changing counters to hide missing facts.

## 8. Code-ready handoffs and evidence ownership

All test names here are **selected future obligations**, not already-existing tests or executed Slice 5 application evidence. New files named below were checked for conflicts before selection. Existing compatibility suites remain listed in the plan.

| Step | Exact production boundary and required tests | Independently completable boundary |
| --- | --- | --- |
| B1 | A1 `config.py` common default/validator; `tests/unit/test_slice5_config.py` | Resolve/reject configuration only, no request scheduler prerequisite. |
| B2 | A1 `StageDriver`/`perform_publication()` and synchronous `drive()`; `tests/unit/test_stage_protocol.py` | Manually interleave independent contexts and retain current scheduler behavior; no ledger required to prove driver suspension. |
| B3 | `_RequestLedger`, extended `_PendingRequest`, `ChildProvider.cleanup_complete`, retain/reap/join fixes; existing `_submit()`/`_await()` use ledger; `tests/unit/test_slice5_request_lifecycle.py` | Direct helper limits above one plus current production one-request adapter. No actor-loop/configured CLI overlap required. |
| B4 | `_actor_turn()`, actor queues/driver maps, `_record_request_result()`, `_settle_owned()`, all closure/finalization call sites, complete shutdown; `tests/unit/test_slice5_actors.py` | Full configured actor overlap/shutdown and structural event latches implemented here. C2 adds real-process verification, not missing lifecycle code. |
| B5 | Existing event/reducer/CLI boundaries plus `tests/unit/test_slice5_accounting.py` | Independently exercise emitter and reducer with B4 outcomes; fix accounting wiring, no deferred shutdown implementation. |
| C1 | `tests/integration/test_slice5_concurrency_cli.py`, `test_slice5_compatibility_cli.py` | Real CLI/loopback HTTP barriers and artifact readback; no live models. |
| C2 | `tests/integration/test_slice5_failures.py`, `test_slice5_shutdown.py` | Real child/frame/signal/resume boundaries plus clearly labeled actor/coordinator fault injection. |
| C3 | README/sample config/current architecture against C1/C2 results | Document demonstrated behavior, not unimplemented design. |
| C4 | Full regressions/quality/package/resource checks in plan | Build/install from implemented/documented tree; preserve prior version evidence. |
| C5 | Preceding records and requirement crosswalk | Reconcile observed evidence and limits; its own record is output, not a prerequisite. |

### Deterministic scenario ledger

| ID | Required stimulus and observable assertion | First implementation evidence | Integrated verification |
| --- | --- | --- | --- |
| L01 | Capacity `1`, `2`, `3`; reject one additional reservation; clean release/refill once; same provider used by two stages does not merge counters | B3 request-lifecycle unit file | C1 concurrency CLI file |
| L02 | Valid/error/bad-frame/timeout/start failure and cancellation; completion not reusable until child/helpers/transport clean; repeated notification does not decrement again | B3 request-lifecycle file plus inherited child tests | C2 failures/shutdown files |
| L03 | Pause before thread start and inside child `Popen`; close; release barrier; child eventually registered/reaped and thread joined, no post-close replacement | B3 request-lifecycle file | C2 shutdown file, labeled delayed-spawn instrumentation |
| L04 | A held, B clean before A; actor accepts/publishes B while A still held; source/result identities do not cross | B4 actors file; B2 driver identity file | C1 concurrency CLI file |
| L05 | JSON retry emitted while another image fills last slot; retry queues behind older prepared attempt and reacquires only after clean release; snapshots unchanged | B2 protocol plus B3 lifecycle/B4 actors files | C1 concurrency CLI file |
| L06 | Continuously ready responses, prepared attempts and confirmations; bounded lane trace and alternating fresh/deferred sources all progress; full-capacity confirmations still run | B4 actors file | C1 compatibility CLI file plus actor instrumentation |
| L07 | Stop before/after result claim; stop before/after publication gate; admitted protected write's actual result preserved, unadmitted write absent | B4 actors file, inherited gate tests | C2 shutdown file with real SIGINT/SIGTERM and protected barriers |
| L08 | Multiple pending/deferred/queued images, actor death and corrupt live owner under every policy; supervisor settles every token after actor exit; all services close once | B4 actors file | C2 failures/shutdown files, explicit fault-injection label |
| L09 | HTTP failure/timeout/frame error repeatedly under `continue`, `stop`, `abort`; later selected-stage and unrelated-image eligibility preserved as appropriate | B4 actors file | C2 failures file |
| L10 | Duplicate/stale/wrong-generation and late result; no second resume/event/slot release/publication/terminal; live internal inconsistency fatal | B2 protocol/B3 lifecycle/B4 actors files | B5 accounting file and C2 failures file |
| L11 | Start failure, retry and cancelled-unaccepted result events reconcile start/result identity sets; preserve distinct-image/correction/progress and transform counts | B4 event ownership; B5 accounting file | C1/C2 CLI files and final summaries |
| L12 | State survives suspend/forward; final accumulation waits for last selected stage; skipped JSON eligible; handled signal suppresses new accumulation; optional failure visible/nonblocking | B4 actors file plus existing state/lifetime tests | C2 shutdown/resume file |
| L13 | Generic non-LLM ignore, selected subsets, default/explicit one, sequential and single image, empty and dry-run; no new provider/state I/O | B1 config, B4 actors, B5 accounting/routing files | C1 compatibility CLI file with real ExifTool where required |
| L14 | Fresh independent CLI resumes sidecars, no valid-output regeneration, source bytes/backups retained; cleanup after partial body/group signals | Inherited artifact/state boundaries plus B4 shutdown | C2 shutdown file, C4 full regressions |

### Requirements and plan evidence crosswalk

| Requirement | Implementation owner | Plan evidence rows and verification owner |
| --- | --- | --- |
| S5-01 | B1, generic execution applicability in B4 | E01/E08: B1 focused config, C1 CLI/non-LLM/sequential, B5 dry-run |
| S5-02 | B3 independent ledger/capacity, B4 actor overlap, B5 facts | E02/E03/E04/E05: B3/B4 focused, C1 provider barriers/retries; C2 stale/duplicate rejection |
| S5-03 | B2 independent drivers, B3 transport-only threads, B4 sole actor/lanes | E03/E04/E06/E10: B2/B4 focused, C1 actor-side serialization/early forwarding, C2 shutdown |
| S5-04 | B4 planning/ordering/service compatibility, B5 CLI facts | E05/E06/E07/E08/E11: C1 admission/subsets/sequential, C2 state/resume |
| S5-05 | B3 retention/cleanup, B4 complete shutdown/policies, B5 accounting | E09/E10/E11: B3/B4 focused, C2 real failure/signal/process cleanup/resume |
| S5-06 | B4 event ownership/latches, B5 reducers/channels/exits | E04/E07/E08/E09/E10/E11/E12: B5 focused, C1/C2 CLI summaries, C4 regressions |
| S5-07 | B1–B5 preserve compatibility at their boundaries | E01–E13: C1/C2 observed scenarios, E13 C3/C4/C5 documentation/full/install/resource/final reconciliation |

Every observable acceptance area in REQ §4 maps to those rows: configuration E01/E08; same-stage overlap E02; independent stages E03; out-of-order E04; retry/admission E05/E07; failure/shutdown E09–E11; compatibility E06/E08/E12/E13. E06 owns authoritative early forwarding, not inferred from HTTP overlap alone. All thirteen plan evidence rows E01–E13 retain their full observation, implementation and final-evidence owners in the plan. The implementation plan's §6 remains the detailed evidence authority; this table does not replace its scenarios or reduce its scope.

## 9. Reference/orphan and dependency audit

**Audit scope:** current `_run_stage()`/`drive()` call sites; `_run_thread()`/`_process()`/`_confirm()`/`_submit()`/`_await()`; pending/child/thread registries; `_offer()`/closure/finalization; provider workers/framing; reporting; stage/service consumers and tests. This delivery changes no feature source or test and removes no production code.

B2 preserves supported synchronous callers through the shared A1 driver and removes duplicate driver policy only after tracing callers. B3 replaces request tracking behind production adapters, not a test-only second scheduler. B4 removes the superseded nested concurrent wait/confirmation machinery and single-stage-slot maps after migrating all production consumers; update tests encoding the old restriction, retain real default-one and public synchronous tests. Existing adapters with real supported consumers are not orphans. No orphan-retention exception is approved or introduced.

Keep generic coordination depending on registry/protocol/result contracts, provider transport depending on framed payloads, reporting consuming execution facts, and CLI assembling services. `stage_protocol.py` must not import `batch_execution.py`/CLI/reporting or stage implementations. The ledger remains in `batch_execution.py`; transport threads never import/run stage modules to drive continuations. No dependency cycle is proposed by these additions. This is a design-boundary finding, not a claim of a fresh whole-repository static-cycle scan or runtime proof; B2–B4 must audit their actual changed imports and production references.

## 10. Readiness, evidence and limits

**Readiness decision:** A1's driver/configuration API and this record resolve the Phase A decisions. B1–B5 can execute in displayed order at the boundaries above; no step requires a later code change to satisfy its own acceptance. C1/C2 supply broader observed evidence, not deferred implementation. No significant design TBD, new Product Owner behavior decision or approved scope deviation remains. Minor local naming/representation choices must preserve these interfaces and invariants; a necessary substantive change must be reported and reconciled rather than silently changing the contract.

**Files Created/Updated/Removed:**

- Created: `docs/slice-5/IMPL-A2-COMPLETED.md`.
- Updated: `docs/slice-5/IMPL-PLAN-slice-5.md`, `docs/slice-5/REQ-slice-5.md`, `README.md`, `pyproject.toml`, `uv.lock`; `docs/slice-5/IMPL-A1-COMPLETED.md` has code-fence formatting only, with its contract and historical evidence unchanged.
- Removed: None.
- Feature source, repository tests and prompt/schema/sample configuration: unchanged by A2. No Git mutation is part of this delivery.

### Verification record

Verification results are recorded after execution below. Commands use repository-relative paths and `$PROBE_DIR` for a disposable location outside the checkout. The probe is not a shipped module or repository test. No current-version full suite, real configured same-stage overlap, Windows execution, performance benchmark, live provider call or remote-cancellation proof is claimed by this design step.

Executed on Linux with Python `3.13.15` and application `0.4.6`:

| Command/check | Observed result and boundary |
| --- | --- |
| `uv sync --locked --extra dev` | Passed; installed the updated editable package at `0.4.6`. The cache-to-checkout hardlink warning used the normal copy fallback, not a failed installation. |
| `uv lock --check` | Passed; manifest and lock agree. |
| `uv run --no-sync --locked image-clarus --version` | `image-clarus 0.4.6`. |
| `uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider tests/unit/test_batch_concurrency.py tests/unit/test_c2_failure_request_accounting.py tests/unit/test_batch_execution.py tests/unit/test_b6_cli_reporting.py tests/unit/test_state_accumulation.py tests/unit/test_cli.py -k 'not description_prompt_from_installed_wheel'` | **190 passed**. These are inherited focused regressions, not new Slice 5 concurrency implementation proof. Installed-wheel coverage is not claimed. |
| `uv run --no-sync --locked --extra dev pytest -q -p no:cacheprovider "$PROBE_DIR/test_lifecycle_contract.py"` | **8 passed**, independently rerun by the parent after delegated creation. Pure lifecycle/ledger/arbitration/supervisor contract models plus the existing real `PublicationGate`; no actual transport/child cleanup or configured actor implementation is proved. |
| `uv run --no-sync --locked --extra dev ruff check .` | Passed: `All checks passed!`. |
| `uv run --no-sync --locked --extra dev ruff format --check .` | Passed: `240 files already formatted`, including documentation Python fences. |
| Disposable documentation checker | Passed: 12 exact summary/detail headings; A1's 4 and A2's 5 exact mirrored acceptance rows; phase/status agreement; 13 pending evidence rows, 7 requirement mappings and 14 prospective lifecycle scenarios; 66 local Markdown link occurrences, with only the 10 unchecked future completion targets absent; exact seven-file inventory and manifest/lock `0.4.6`. |
| `git diff HEAD --check` and `git diff --no-index --check /dev/null docs/slice-5/IMPL-A2-COMPLETED.md` | Passed without whitespace diagnostics. Source/tests/assets unchanged. The bounded public-value scan covered changed Markdown for local home/mount paths and named private infrastructure; it is not a universal privacy proof. |

The first format check reported Python-fence formatting in the A1/A2 records and therefore stopped the chained command before pytest. Only those fences were reformatted; the subsequent lint/format run and 190-test run above passed. The disposable documentation checker initially used an overly specific acceptance-heading parser; its corrected parser passed against both records. Neither failed check is represented as a passing execution. A1's historical test results remain attributed to its original version.

The completed read-only cleanup/reporting inventory corroborated the baseline boundaries in §2: actor cancellation return is not transport completion; delayed spawn remains owned through transport joins; `_unreaped` alone is not a cleanup certificate; and every reported request start needs one matching result identity. These findings are addressed by the selected ledger/release/settlement contracts, not claimed as implemented fixes. Schema validation and ExifTool retain their separate synchronous timeout/finally cleanup paths rather than entering the provider ledger; their existing process-group and protected-publication boundaries remain inherited constraints. The inventory ran no tests and made no repository edits. It also confirmed the existing cleanup, gate and reporting test anchors listed in the plan; it is evidence inventory, not separate design acceptance.

### Acceptance

- [x] All acquire/release, retry, fairness, late-result and identity outcomes have concrete decisions and deterministic scenarios.
- [x] Stop/result/publication admission, actor death and spawn/reap/helper races cover multiple pending requests without unsafe publication or lost tokens.
- [x] Reporting, state lifetime and dependency-direction contracts agree with A1 and inherited requirements; all implementation steps are code-ready and independently completable in displayed order.
- [x] Every S5 requirement and acceptance/evidence row has an implementation and verification owner; no significant TBD or unapproved behavior change remains at Phase A exit.
- [x] `IMPL-A2-COMPLETED.md` is created, linked in Outputs, and records the complete design/readiness decision and file/evidence/scope inventory without claiming runtime proof.
