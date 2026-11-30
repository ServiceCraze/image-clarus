"""Real-CLI failure/accounting scenarios for Slice 5 C2.

Provider traffic and images are synthetic and loopback-only. The actor and
coordinator fault cases use explicitly labeled child-process instrumentation.
"""

from __future__ import annotations

import base64
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from test_single_image_pipeline import METADATA, ROOT, png

from image_clarus.batch_plan import Admission

WAIT = 10


class FailureProvider:
    """Loopback OpenAI-compatible endpoint with one controlled HTTP failure."""

    def __init__(self):
        self.lock = threading.Lock()
        self.requests = []
        self.errors = []
        self.failed = threading.Event()
        self.release_failure = threading.Event()
        self.release_peer = threading.Event()
        self.peer_arrived = threading.Event()
        self.failure_arrived = threading.Event()
        self.pending_pair_arrived = threading.Event()
        self.pending_pair_completed = threading.Event()
        self.completed_requests = []
        self.hold_both = False
        self.fail_image: str | None = "image-0"

        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                image = "unknown"
                stage = "unknown"
                try:
                    body = json.loads(
                        self.rfile.read(int(self.headers["Content-Length"]))
                    )
                    stage = "json" if "response_format" in body else "desc"
                    part = body["messages"][1]["content"][0]
                    if stage == "desc":
                        raw = base64.b64decode(
                            part["image_url"]["url"].split(",", 1)[1]
                        )
                        image = f"image-{raw[-1]}"
                    else:
                        image = json.loads(part["text"])["description"]
                    with owner.lock:
                        owner.requests.append((stage, image))
                        if stage == "desc" and {
                            item
                            for request_stage, item in owner.requests
                            if request_stage == "desc"
                        } >= {"image-0", "image-1"}:
                            owner.pending_pair_arrived.set()
                    if (
                        stage == "desc"
                        and owner.hold_both
                        and not owner.release_peer.wait(WAIT + 5)
                    ):
                        raise TimeoutError("synthetic pending-pair release timed out")
                    if stage == "desc" and image == owner.fail_image:
                        owner.failure_arrived.set()
                        if not owner.release_failure.wait(WAIT + 5):
                            raise TimeoutError("synthetic failure release timed out")
                        payload = b'{"error":{"message":"synthetic provider failure"}}'
                        self.send_response(503)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                        owner.failed.set()
                        return
                    if stage == "desc" and image == "image-1":
                        owner.peer_arrived.set()
                        if not owner.release_peer.wait(WAIT + 5):
                            raise TimeoutError("synthetic peer release timed out")
                        content = "image-1"
                    else:
                        content = (
                            image
                            if stage == "desc"
                            else json.dumps({**METADATA, "title": image})
                        )
                    payload = json.dumps(
                        {
                            "choices": [
                                {
                                    "index": 0,
                                    "finish_reason": "stop",
                                    "message": {
                                        "role": "assistant",
                                        "content": content,
                                    },
                                }
                            ]
                        }
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except (
                    BrokenPipeError,
                    ConnectionResetError,
                    OSError,
                    ValueError,
                    KeyError,
                    IndexError,
                    TimeoutError,
                ) as exc:
                    owner.errors.append(repr(exc))
                finally:
                    with owner.lock:
                        owner.completed_requests.append((stage, image))
                        if len(owner.completed_requests) >= 2:
                            owner.pending_pair_completed.set()

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.release_failure.set()
        self.release_peer.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        assert not self.thread.is_alive(), "loopback provider thread leaked"


def _cli(
    tmp_path,
    provider,
    *,
    policy="stop",
    injection=None,
    trace_path=None,
    provider_timeout=60,
    image_count=2,
):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    config = tmp_path / "config.yaml"
    config.write_text(
        f"providers:\n  local:\n    base_url: http://127.0.0.1:{provider.server.server_port}/v1\n"
        f"    timeout_seconds: {provider_timeout}\n"
        "models:\n  shared:\n    provider: local\n    model_id: fictional-model\n"
        "stages:\n  desc:\n    model: shared\n    max_concurrent_requests: 2\n"
        "  json:\n    model: shared\n    max_concurrent_requests: 2\n"
        f"pipeline:\n  on_stage_failure: {policy}\n"
    )
    env = os.environ.copy()
    extra = []
    if injection:
        probe = tmp_path / "fault-probe"
        probe.mkdir()
        (probe / "sitecustomize.py").write_text(injection)
        extra.append(str(probe))
    if trace_path is not None:
        env["CLARUS_C2_TRACE"] = str(trace_path)
    env.update(
        HOME=str(home),
        PYTHONPATH=os.pathsep.join([*extra, str(ROOT / "src")]),
        NO_PROXY="*",
        no_proxy="*",
    )
    paths = []
    for index in range(image_count):
        path = tmp_path / f"image-{index}.png"
        path.write_bytes(png() + bytes([index]))
        paths.append(path)
    # The failed description remains valid persisted input for continue policy.
    Path(str(paths[0]) + ".desc.txt").write_text("image-0", encoding="utf-8")
    command = [
        sys.executable,
        "-m",
        "image_clarus",
        "process",
        *map(str, paths),
        "--config",
        str(config),
        "--stages",
        "desc,json",
        "--regenerate",
        "--verbose",
    ]
    return subprocess.Popen(
        command,
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=(os.name == "posix"),
    ), paths


def _wait_for_path(path, message, timeout=WAIT):
    deadline = time.monotonic() + timeout
    while not path.exists() and time.monotonic() < deadline:
        threading.Event().wait(0.01)
    assert path.exists(), message


def _cleanup(process, provider):
    try:
        if process.poll() is None:
            if os.name == "posix":
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                process.kill()
        process.communicate(timeout=10)
    finally:
        provider.close()


@pytest.mark.parametrize("policy", ["continue", "stop", "abort"])
def test_request_local_http_failure_obeys_policy_without_corrupting_accounting(
    tmp_path, policy
):
    provider = FailureProvider()
    injection = None
    dispatch_closed = tmp_path / "abort-dispatch-closed"
    if policy == "abort":
        # Child-only observation seam: acknowledge only after the production
        # coordinator has completed its abort dispatch-close transition.
        injection = f"""from pathlib import Path
from image_clarus.batch_execution import _ConcurrentCoordinator
_original_close_dispatch = _ConcurrentCoordinator._close_dispatch
def _observe_close_dispatch(self, cause):
    result = _original_close_dispatch(self, cause)
    if cause == "stage_failure":
        Path({str(dispatch_closed)!r}).touch()
    return result
_ConcurrentCoordinator._close_dispatch = _observe_close_dispatch
"""
    process, paths = _cli(tmp_path, provider, policy=policy, injection=injection)
    try:
        assert provider.failure_arrived.wait(WAIT), (
            "failure request did not reach the controlled response barrier"
        )
        assert provider.peer_arrived.wait(WAIT), (
            "second request was not concurrently pending"
        )
        # Both HTTP requests are outstanding before the first request fails.
        provider.release_failure.set()
        assert provider.failed.wait(WAIT), "controlled HTTP failure was not returned"
        if policy == "abort":
            deadline = time.monotonic() + WAIT
            while not dispatch_closed.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert dispatch_closed.exists(), (
                "abort did not close CLI dispatch after the 503 response"
            )
        provider.release_peer.set()
        stdout, stderr = process.communicate(timeout=30)
        assert process.returncode == 1, (stdout, stderr)
        assert stderr == "", stderr
        assert "status=failed reason=provider_unavailable" in stdout, stdout
        assert "progress accounted=4/4" in stdout, stdout
        expected_requests = {"continue": 4, "stop": 3, "abort": 2}[policy]
        assert (
            f"requests={expected_requests} first_requests={expected_requests} retries=0"
            in stdout
        ), stdout
        requests = Counter(provider.requests)
        assert requests[("desc", "image-0")] == 1
        assert requests[("desc", "image-1")] == 1
        if policy == "continue":
            assert requests[("json", "image-0")] == 1
            assert requests[("json", "image-1")] == 1
            assert Path(str(paths[0]) + ".desc.json").is_file()
        elif policy == "stop":
            assert requests[("json", "image-0")] == 0
            assert requests[("json", "image-1")] == 1
            assert not Path(str(paths[0]) + ".desc.json").exists()
        if policy == "abort":
            assert requests[("json", "image-0")] == 0
            assert "aborted" in stdout.lower() or "batch_aborted" in stdout
            assert provider.pending_pair_completed.wait(WAIT), (
                "both loopback handlers did not finish after the peer release"
            )
            assert Counter(provider.completed_requests) == Counter(
                [("desc", "image-0"), ("desc", "image-1")]
            )
            assert all("BrokenPipeError" in error for error in provider.errors), (
                provider.errors
            )
        else:
            assert provider.errors == [], provider.errors
        assert "actual stage=desc" in stdout
        assert "actual stage=json" in stdout
        assert all(
            path.read_bytes() == png() + bytes([i]) for i, path in enumerate(paths)
        )
        if policy != "abort":
            assert provider.errors == [], provider.errors
    finally:
        _cleanup(process, provider)


def _child_fault_injection(tmp_path, fault, release_path):
    """Replace provider-worker argv in the CLI child with a wire-fault child.

    This keeps a real disposable subprocess and the production parent transport,
    framing, deadline, cleanup, and coordinator. Only the child response is synthetic;
    it is not evidence that the unmodified provider_worker produced the fault.
    """
    child_code = f"""import os, sys, time
from pathlib import Path
from image_clarus.provider_worker import _transport, read_request
from image_clarus.provider_frame import encode_frame
request = read_request(sys.stdin.buffer)
args = request["payload"]["arguments"]
image = args.get("image_bytes")
if image is None or image[-1] != 0:
    sys.stdout.buffer.write(encode_frame(_transport(request)))
    sys.stdout.buffer.flush()
    raise SystemExit(0)
if {fault!r} != "timeout":
    deadline = time.monotonic() + 15
    while not Path({str(release_path)!r}).exists() and time.monotonic() < deadline:
        time.sleep(0.01)
if {fault!r} == "exit":
    os._exit(23)
if {fault!r} == "missing":
    raise SystemExit(0)
if {fault!r} == "malformed":
    sys.stdout.buffer.write(b"\\x00\\x00\\x00\\x01?")
    sys.stdout.buffer.flush()
    raise SystemExit(0)
if {fault!r} == "invalid":
    sys.stdout.buffer.write(encode_frame({{"category": 7}}))
    sys.stdout.buffer.flush()
    raise SystemExit(0)
if {fault!r} == "timeout":
    time.sleep(30)
"""
    # Parent-only seam: change the child executable for provider requests and
    # bound startup time for the synthetic child-fault cases.
    return f"""import subprocess
from image_clarus.batch_execution import ChildProvider
_original_popen = subprocess.Popen
_child_code = {child_code!r}
def _fault_popen(args, *pargs, **kwargs):
    if isinstance(args, (list, tuple)) and "image_clarus.provider_worker" in args:
        args = [args[0], "-c", _child_code]
    return _original_popen(args, *pargs, **kwargs)
subprocess.Popen = _fault_popen
_original_init = ChildProvider.__init__
def _short_init(self, *args, **kwargs):
    _original_init(self, *args, **kwargs)
    self._startup_allowance = 0.15
ChildProvider.__init__ = _short_init
_original_call = ChildProvider.call
def _target_deadline(self, request):
    arguments = request.private_payload.get("arguments")
    image = arguments.get("image_bytes") if isinstance(arguments, dict) else None
    if image is not None and image[-1] == 0 and {fault!r} == "timeout":
        request.private_payload["provider"]["timeout_seconds"] = 0.5
    return _original_call(self, request)
ChildProvider.call = _target_deadline
"""


@pytest.mark.parametrize("policy", ["continue", "stop", "abort"])
@pytest.mark.parametrize(
    "fault", ["exit", "malformed", "missing", "timeout", "invalid"]
)
def test_provider_child_request_fault_obeys_policy_with_peer_pending(
    tmp_path, policy, fault
):
    """A synthetic wire-fault child exercises real parent cleanup and policy."""
    provider = FailureProvider()
    provider.fail_image = None
    release_path = tmp_path / "release-child-fault"
    dispatch_closed = tmp_path / "child-fault-dispatch-closed"
    stage_failed = tmp_path / "child-fault-stage-failed"
    injection = _child_fault_injection(tmp_path, fault, release_path)
    if policy == "abort":
        # Acknowledge only after the coordinator has completed dispatch closure.
        injection += f"""from pathlib import Path
from image_clarus.batch_execution import _ConcurrentCoordinator
_original_close_dispatch = _ConcurrentCoordinator._close_dispatch
def _observe_close_dispatch(self, cause):
    result = _original_close_dispatch(self, cause)
    Path({str(dispatch_closed)!r}).touch()
    return result
_ConcurrentCoordinator._close_dispatch = _observe_close_dispatch
"""
    else:
        # Continue/stop proceed after the failed stage is observable, not a delay.
        injection += f"""from pathlib import Path
from image_clarus.batch_execution import _Emitter
_original_emit_stage_failure = _Emitter.emit
def _observe_stage_failure(self, kind, **values):
    if kind == "stage_terminal" and values.get("disposition") == "failed":
        Path({str(stage_failed)!r}).touch()
    return _original_emit_stage_failure(self, kind, **values)
_Emitter.emit = _observe_stage_failure
"""
    process, paths = _cli(
        tmp_path,
        provider,
        policy=policy,
        injection=injection,
        provider_timeout=10,
    )
    try:
        assert provider.peer_arrived.wait(WAIT), (
            "unfaulted provider request did not reach its held HTTP response; "
            "multiple-pending condition was not established"
        )
        # image-1 is now verifiably held in real loopback HTTP while image-0's
        # disposable child is still pending or is about to return its fault.
        if fault == "timeout":
            assert not process.poll(), "CLI exited before the held request timed out"
        else:
            # This is the action barrier: let the synthetic child return its fault.
            release_path.touch()
        # Do not release the peer until the relevant coordinator/stage barrier.
        # Abort requires confirmed dispatch closure; continue/stop require an
        # observable failed stage while preserving their distinct policies.
        if policy == "abort":
            _wait_for_path(
                dispatch_closed,
                "abort did not close dispatch after the provider-child fault",
            )
        else:
            _wait_for_path(
                stage_failed,
                f"{policy} did not expose the provider-child stage failure",
            )
        provider.release_peer.set()
        stdout, stderr = process.communicate(timeout=35)
        assert process.returncode == 1, (fault, policy, stdout, stderr)
        assert stderr == "", stderr
        category = "network_timeout" if fault == "timeout" else "provider_unavailable"
        assert f"status=failed reason={category}" in stdout, stdout
        assert "progress accounted=4/4" in stdout, stdout
        expected_attempts = {"continue": 4, "stop": 3, "abort": 2}[policy]
        assert (
            f"requests={expected_attempts} first_requests={expected_attempts} retries=0"
            in stdout
        ), stdout
        requests = Counter(provider.requests)
        assert requests[("desc", "image-1")] == 1
        assert requests[("desc", "image-0")] == 0
        if policy == "continue":
            assert requests[("json", "image-0")] == 1
            assert requests[("json", "image-1")] == 1
            assert Path(str(paths[0]) + ".desc.json").is_file()
        elif policy == "stop":
            assert requests[("json", "image-0")] == 0
            assert requests[("json", "image-1")] == 1
            assert not Path(str(paths[0]) + ".desc.json").exists()
        else:
            assert requests[("json", "image-0")] == 0
            assert "batch_aborted" in stdout or "aborted" in stdout.lower()
        assert "actual stage=desc" in stdout
        assert "actual stage=json" in stdout
        assert all(
            path.read_bytes() == png() + bytes([i]) for i, path in enumerate(paths)
        )
        if policy == "abort":
            # Abort may reap the still-held peer child; the loopback handler then
            # observes the expected client disconnect when its response is released.
            assert all("BrokenPipeError" in error for error in provider.errors), (
                provider.errors
            )
        else:
            assert provider.errors == [], provider.errors
    finally:
        provider.release_peer.set()
        _cleanup(process, provider)


@pytest.mark.parametrize("policy", ["continue", "stop", "abort"])
@pytest.mark.parametrize("fault", ["actor", "coordinator"])
def test_fatal_actor_or_coordinator_fault_aborts_under_every_policy(
    tmp_path, policy, fault
):
    provider = FailureProvider()
    provider.fail_image = None
    provider.hold_both = True
    release_path = tmp_path / "release-fault-after-two-loopback-requests"
    fault_path = tmp_path / "fault-fired"
    trace_path = tmp_path / "fault-events.jsonl"
    dispatch_closed = tmp_path / "fault-dispatch-closed"
    if fault == "actor":
        # Child-only instrumentation faults after an actor turn, once the test
        # has observed two distinct requests held by the loopback HTTP server.
        injection = f"""import json, os
from pathlib import Path
from image_clarus.batch_execution import _ConcurrentCoordinator
_original_turn = _ConcurrentCoordinator._actor_turn
_faulted = False
def _fault_turn(self, index):
    global _faulted
    result = _original_turn(self, index)
    if index == 0 and not _faulted and Path({str(release_path)!r}).exists():
        _faulted = True
        Path({str(fault_path)!r}).touch()
        raise RuntimeError("synthetic actor death after pending loopback pair")
    return result
_ConcurrentCoordinator._actor_turn = _fault_turn
"""
    else:
        # Child-only coordinator fault at its poll boundary after the same
        # externally verified two-request loopback rendezvous.
        injection = f"""from pathlib import Path
from image_clarus.batch_execution import _RequestLedger
_original_poll = _RequestLedger.poll_ready
_faulted = False
def _fault_poll(self, stage_name):
    global _faulted
    if stage_name == "desc" and not _faulted and Path({str(release_path)!r}).exists():
        _faulted = True
        Path({str(fault_path)!r}).touch()
        raise RuntimeError("synthetic coordinator invariant failure after pending loopback pair")
    return _original_poll(self, stage_name)
_RequestLedger.poll_ready = _fault_poll
"""
    injection += """import json, os
from pathlib import Path
from image_clarus.batch_execution import _Emitter
_original_emit = _Emitter.emit
def _trace_emit(self, kind, **values):
    if kind == "stage_terminal":
        with Path(os.environ["CLARUS_C2_TRACE"]).open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"kind": kind, **values}, default=str) + "\\n")
    return _original_emit(self, kind, **values)
_Emitter.emit = _trace_emit
"""
    injection += f"""from pathlib import Path
from image_clarus.batch_execution import _ConcurrentCoordinator
_original_close_dispatch = _ConcurrentCoordinator._close_dispatch
def _observe_close_dispatch(self, cause):
    result = _original_close_dispatch(self, cause)
    Path({str(dispatch_closed)!r}).touch()
    return result
_ConcurrentCoordinator._close_dispatch = _observe_close_dispatch
"""
    process, paths = _cli(
        tmp_path,
        provider,
        policy=policy,
        injection=injection,
        trace_path=trace_path,
        image_count=3,
    )
    try:
        assert provider.pending_pair_arrived.wait(WAIT), (
            "two distinct description requests did not reach loopback"
        )
        # Both actual HTTP handlers remain blocked, so both requests are pending
        # when the injected fault becomes eligible.
        release_path.touch()
        _wait_for_path(
            fault_path,
            "injected fault did not fire while both requests were pending",
        )
        # The fault marker is only the action barrier. Do not release the held
        # provider responses until the child confirms dispatch has closed.
        _wait_for_path(
            dispatch_closed,
            "fatal actor/coordinator fault did not close dispatch",
        )
        provider.release_peer.set()
        stdout, stderr = process.communicate(timeout=30)
        assert process.returncode == 1, (process.returncode, stdout, stderr)
        assert stderr == "", stderr
        assert provider.pending_pair_completed.wait(WAIT), (
            "both pending loopback handlers did not finish after fault cleanup"
        )
        assert Counter(provider.completed_requests) == Counter(
            [("desc", "image-0"), ("desc", "image-1")]
        )
        assert all(item != "image-2" for _, item in provider.requests), (
            provider.requests
        )
        assert all("BrokenPipeError" in error for error in provider.errors), (
            provider.errors
        )
        assert "progress accounted=6/6" in stdout, stdout
        assert "batch_aborted" in stdout or "not_attempted" in stdout, stdout
        assert "synthetic actor death" not in stdout + stderr
        assert "synthetic coordinator invariant failure" not in stdout + stderr
        terminals = [json.loads(line) for line in trace_path.read_text().splitlines()]
        assert len(terminals) == 6, terminals
        assert Counter((row["image_id"], row["stage"]) for row in terminals) == Counter(
            (image_id, stage) for image_id in range(3) for stage in ("desc", "json")
        ), terminals
        # Provider-pending description work had started and is interrupted by
        # fatal abort; later JSON work never started and is batch-aborted.
        by_image = {
            image_id: {
                row["stage"]: row for row in terminals if row["image_id"] == image_id
            }
            for image_id in range(3)
        }
        assert all(
            by_image[image_id]["desc"]["disposition"] == "interrupted"
            and by_image[image_id]["desc"]["reason_code"] == "interrupted"
            and by_image[image_id]["desc"]["publication_confirmed"] is False
            for image_id in (0, 1, 2)
        ), terminals
        assert all(
            row["disposition"] == "not_attempted"
            and row["reason_code"] == "batch_aborted"
            and row["publication_confirmed"] is False
            for row in (stages["json"] for stages in by_image.values())
        ), terminals
        assert all(
            path.read_bytes() == png() + bytes([i]) for i, path in enumerate(paths)
        )
    finally:
        provider.release_peer.set()
        _cleanup(process, provider)


def test_dispatch_close_settles_genuinely_queued_jobs_as_not_attempted(tmp_path):
    """Queued images never entered an actor when fatal dispatch closure wins."""
    from types import SimpleNamespace

    from image_clarus.batch_execution import (
        PublicationGate,
        _ConcurrentCoordinator,
        _Emitter,
    )
    from image_clarus.state.storage import MemoryStoragePool

    stage = SimpleNamespace(name="desc", uses_llm=False)
    origin = ("selection", str(tmp_path), "file")
    rows = [
        (str(tmp_path / f"image-{index}.png"), origin, 1, 0, Admission.ADMITTED, 0)
        for index in range(2)
    ]
    plan = SimpleNamespace(rows=rows, stages=(stage,))
    coordinator = _ConcurrentCoordinator(
        plan=plan,
        emitter=_Emitter(None),
        stop=None,
        config={},
        cwd=tmp_path,
        memory_pool=MemoryStoragePool(),
        policy="abort",
        gate=PublicationGate(),
        base_services=SimpleNamespace(),
        read_envelope=lambda _data: None,
        override=None,
    )

    coordinator.seed()
    assert list(coordinator._queues["desc"]) == [0, 1]
    coordinator._close_dispatch("internal_error")
    for thread in tuple(coordinator._finalizer_threads):
        thread.join()

    assert not coordinator._queues["desc"]
    assert set(coordinator._finalized) == {0, 1}
    assert all(
        result.stages[0].disposition == "not_attempted"
        and result.stages[0].reason_code == "batch_aborted"
        for result in coordinator._finalized.values()
    )


def test_stale_and_duplicate_completion_delivery_is_ignored_and_summary_reconciles(
    tmp_path,
):
    provider = FailureProvider()
    provider.fail_image = None
    provider.release_peer.set()
    trace_path = tmp_path / "identity-trace.jsonl"
    injection = """import copy, json, os
from pathlib import Path
from image_clarus.batch_execution import _Emitter, _RequestLedger
_original_emit = _Emitter.emit
def _trace_emit(self, kind, **values):
    if kind == 'stage_terminal':
        with Path(os.environ['CLARUS_C2_TRACE']).open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'event': kind, **values}, default=str) + '\\n')
    return _original_emit(self, kind, **values)
_Emitter.emit = _trace_emit
_original_accept = _RequestLedger.accept
_seen = set()
def _instrumented_accept(self, pending):
    if pending.key not in _seen:
        _seen.add(pending.key)
        continuation, request_id = pending.key
        stale = copy.copy(pending)
        stale.key = ((continuation[0], continuation[1], continuation[2] + 1), request_id)
        stale_result = _original_accept(self, stale)
        accepted = _original_accept(self, pending)
        duplicate = _original_accept(self, pending)
        with Path(os.environ['CLARUS_C2_TRACE']).open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'stale_ignored': stale_result is None, 'accepted': accepted is not None, 'duplicate_ignored': duplicate is None}) + '\\n')
        return accepted
    return _original_accept(self, pending)
_RequestLedger.accept = _instrumented_accept
"""
    process, paths = _cli(
        tmp_path,
        provider,
        policy="continue",
        injection=injection,
        trace_path=trace_path,
    )
    try:
        stdout, stderr = process.communicate(timeout=30)
        assert process.returncode == 0, (stdout, stderr)
        assert stderr == "", stderr
        assert "summary images=2 admitted=2 no_work=0 excluded=0" in stdout
        assert "requests=4 first_requests=4 retries=0" in stdout
        assert "progress accounted=4/4" in stdout
        trace_rows = [json.loads(line) for line in trace_path.read_text().splitlines()]
        observations = [row for row in trace_rows if "stale_ignored" in row]
        terminals = [row for row in trace_rows if row.get("event") == "stage_terminal"]
        assert len(observations) == 4, observations
        assert all(
            row
            == {
                "stale_ignored": True,
                "accepted": True,
                "duplicate_ignored": True,
            }
            for row in observations
        )
        assert len(terminals) == 4, terminals
        assert Counter((row["image_id"], row["stage"]) for row in terminals) == Counter(
            (image_id, stage) for image_id in range(2) for stage in ("desc", "json")
        ), terminals
        assert all(
            row["disposition"] == "completed" and row["publication_confirmed"] is True
            for row in terminals
        ), terminals
        assert Counter(
            (row["stage"], row["disposition"], row["publication_confirmed"])
            for row in terminals
        ) == Counter({("desc", "completed", True): 2, ("json", "completed", True): 2})
        assert Counter(provider.requests) == Counter(
            [
                ("desc", "image-0"),
                ("desc", "image-1"),
                ("json", "image-0"),
                ("json", "image-1"),
            ]
        )
        assert all(Path(str(path) + ".desc.json").is_file() for path in paths)
        assert all(
            path.read_bytes() == png() + bytes([i]) for i, path in enumerate(paths)
        )
        assert provider.errors == [], provider.errors
    finally:
        _cleanup(process, provider)
