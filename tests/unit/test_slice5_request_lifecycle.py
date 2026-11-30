"""Direct lifecycle tests for bounded provider request ownership (Slice 5 B3)."""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast

import pytest

from image_clarus import batch_execution
from image_clarus.batch_execution import ChildProvider
from image_clarus.provider_frame import encode_frame
from image_clarus.stage_protocol import ProviderResult, Request


def _request(*, request_id=("image.jpg", "desc", 0, "nonce"), timeout: float = 1):
    return Request(
        request_id,
        "image",
        {
            "provider": {
                "base_url": "http://127.0.0.1:9/v1",
                "timeout_seconds": timeout,
            },
            "model": {"provider": "local", "model_id": "synthetic"},
            "arguments": {
                "prompt": "synthetic",
                "image_bytes": b"image",
                "suffix": ".jpg",
            },
        },
        "continuation",
    )


class _PipeChild:
    """Popen-shaped pipe fixture with real, independently owned pipe FDs."""

    def __init__(self, reply, *, stall=False):
        child_input, parent_input = os.pipe()
        parent_output, child_output = os.pipe()
        self.stdin = os.fdopen(parent_input, "wb", buffering=0)
        self.stdout = os.fdopen(parent_output, "rb", buffering=0)
        self._child_input = os.fdopen(child_input, "rb", buffering=0)
        self._child_output = os.fdopen(child_output, "wb", buffering=0)
        self.returncode = None
        self.killed = False
        self.waited = False
        self.received = bytearray()
        self._reply = reply
        self._stall = stall
        self._release = threading.Event()
        self._peer = threading.Thread(target=self._serve, daemon=True)
        self._peer.start()

    def _serve(self):
        try:
            while chunk := self._child_input.read(65536):
                self.received.extend(chunk)
            if self._stall:
                self._release.wait(3)
            elif self._reply is not None:
                try:
                    self._child_output.write(self._reply)
                    self._child_output.flush()
                except OSError:
                    pass  # Parent cancelled and closed its pipe.
        finally:
            self._child_input.close()
            self._child_output.close()

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9
        self._release.set()

    def wait(self, timeout=None):
        self.waited = True
        self.returncode = -9 if self.killed else 0
        return self.returncode


def _reply_frame(value):
    return encode_frame(value)


def _exercise_pipe_reply(monkeypatch, reply, *, timeout=1, stall=False):
    child = _PipeChild(reply, stall=stall)
    monkeypatch.setattr(batch_execution.subprocess, "Popen", lambda *_a, **_k: child)
    provider = ChildProvider()
    provider._startup_allowance = 0.05
    result = provider.call(_request(timeout=timeout))
    child._peer.join(timeout=2)
    assert not child._peer.is_alive()
    assert child.waited
    assert child.stdin.closed and child.stdout.closed
    assert provider.cleanup_complete
    return result


def test_child_provider_reports_clean_protocol_error_category(monkeypatch):
    request = _request()
    result = _exercise_pipe_reply(
        monkeypatch, _reply_frame({"category": "network_timeout"})
    )
    assert result == ProviderResult(
        request.request_id, error_category="network_timeout"
    )


def test_child_provider_maps_malformed_frame_to_provider_unavailable(monkeypatch):
    result = _exercise_pipe_reply(monkeypatch, b"\x00\x00\x00\x01?")
    assert result.error_category == "provider_unavailable"


@pytest.mark.parametrize("reply", [None, b"\x00\x00\x00\x04x"])
def test_child_provider_maps_missing_or_short_frame_to_provider_unavailable(
    monkeypatch, reply
):
    result = _exercise_pipe_reply(monkeypatch, reply)
    assert result.error_category == "provider_unavailable"


def test_child_provider_maps_stalled_response_to_timeout_after_cleanup(monkeypatch):
    result = _exercise_pipe_reply(monkeypatch, None, timeout=0.05, stall=True)

    assert result.error_category == "network_timeout"


def test_child_provider_spawn_failure_is_request_local_and_clean(monkeypatch):
    def fail_spawn(*_args, **_kwargs):
        raise OSError("synthetic spawn failure")

    monkeypatch.setattr(batch_execution.subprocess, "Popen", fail_spawn)
    provider = ChildProvider()
    request = _request()

    result = provider.call(request)

    assert result == ProviderResult(
        request.request_id, error_category="provider_unavailable"
    )
    assert provider.cleanup_complete


def test_child_provider_retains_unclean_ownership_after_failed_reap(monkeypatch):
    class Unreapable(_PipeChild):
        def wait(self, timeout=None):
            self.waited = True
            raise batch_execution.subprocess.TimeoutExpired("child", timeout)

    child = Unreapable(_reply_frame({"content": "ok"}))
    monkeypatch.setattr(batch_execution.subprocess, "Popen", lambda *_a, **_k: child)
    provider = ChildProvider()
    result = provider.call(_request())

    assert result.error_category == "provider_unavailable"
    assert child.killed and child.waited
    assert not provider.cleanup_complete


def test_child_provider_cancel_after_spawn_reaps_registered_child(monkeypatch):
    spawned = threading.Event()
    release = threading.Event()

    class CancelledProvider(ChildProvider):
        def _is_cancelled(self):
            if not spawned.is_set():
                return False
            return release.is_set()

    class DelayedSpawn(_PipeChild):
        pass

    child_box = {}

    def delayed_popen(*_args, **_kwargs):
        child = DelayedSpawn(_reply_frame({"content": "late"}))
        child_box["child"] = child
        spawned.set()
        assert release.wait(3)
        return child

    monkeypatch.setattr(batch_execution.subprocess, "Popen", delayed_popen)
    provider = CancelledProvider()
    result_box = {}
    thread = threading.Thread(
        target=lambda: result_box.setdefault("result", provider.call(_request())),
        daemon=True,
    )
    thread.start()
    assert spawned.wait(2)
    release.set()
    thread.join(timeout=5)

    assert not thread.is_alive()
    assert result_box["result"].error_category == "interrupted"
    assert child_box["child"].killed and child_box["child"].waited
    assert provider.cleanup_complete


def test_child_provider_runs_real_worker_and_preserves_binary_request(tmp_path):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(
                json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            )
            content = json.dumps(
                {
                    "choices": [
                        {
                            "message": {"role": "assistant", "content": "child reply"},
                            "finish_reason": "stop",
                            "index": 0,
                        }
                    ]
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    try:
        request_id = (str(tmp_path / "binary.jpg"), "desc", 0, "real-child")
        request = Request(
            request_id,
            "image",
            {
                "provider": {
                    "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                    "api_key": "synthetic-key",
                    "timeout_seconds": 3,
                },
                "model": {"provider": "local", "model_id": "synthetic-model"},
                "arguments": {
                    "prompt": "Describe synthetic bytes.",
                    "image_bytes": b"\x00binary-image\xff",
                    "suffix": ".jpg",
                    "effort": None,
                },
            },
            None,
        )
        provider = ChildProvider()
        provider._startup_allowance = 2

        result = provider.call(request)

        assert result == ProviderResult(request_id, content="child reply")
        assert len(received) == 1
        serialized_request = json.dumps(received[0])
        assert "data:image/jpeg;base64," in serialized_request
        assert "child reply" == result.content
        assert provider.cleanup_complete
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2)


class _ControlledProvider(ChildProvider):
    """Transport double with independent response and cleanup barriers."""

    def __init__(self, *, result=None, cleanup_barrier=None, broken_cleanup=False):
        super().__init__()
        self.entered = threading.Event()
        self.return_response = threading.Event()
        self.cleanup_entered = threading.Event()
        self.cleanup_barrier = cleanup_barrier
        self.broken_cleanup = broken_cleanup
        self._clean = True
        self.result = result
        self.terminated = 0

    @property
    def cleanup_complete(self):
        return self._clean and not self.broken_cleanup

    def call(self, request):
        self._clean = False
        self.entered.set()
        assert self.return_response.wait(3), "test did not release provider response"
        return self.result or ProviderResult(request.request_id, content="ok")

    def mark_clean(self):
        self._clean = True

    def terminate(self):
        self.terminated += 1
        self.cleanup_entered.set()
        if self.cleanup_barrier is not None:
            assert self.cleanup_barrier.wait(3), "test did not release cleanup"
        self._clean = True


def _ledger(limits):
    return batch_execution._RequestLedger(limits, threading.Condition())


def _reserve(ledger, key, request, provider):
    pending = ledger.reserve(key, request)
    if pending is not None:
        pending.provider = provider
    return pending


def _submission(image_id, stage="desc", attempt=0):
    request_id = (f"image-{image_id}", stage, attempt, f"nonce-{image_id}-{attempt}")
    request = _request(request_id=request_id)
    continuation = (image_id, stage, 0)
    return (continuation, request_id), request


@pytest.mark.parametrize("capacity", [1, 2, 3])
def test_ledger_enforces_capacity_and_refills_once(capacity):
    ledger = _ledger({"desc": capacity})
    pending = []
    for image_id in range(capacity):
        key, request = _submission(image_id)
        reserved = _reserve(ledger, key, request, _ControlledProvider())
        assert reserved is not None
        pending.append(reserved)
    key, request = _submission(capacity)

    assert ledger.occupied["desc"] == capacity
    assert _reserve(ledger, key, request, _ControlledProvider()) is None
    assert not ledger.has_capacity("desc")

    item = pending[0]
    item.result = ProviderResult(item.request.request_id, content="first")
    item.cleanup_complete = True
    cast(Any, item.provider).mark_clean()
    item.done.set()
    assert ledger.poll_ready("desc") == (item,)
    assert ledger.occupied["desc"] == capacity - 1
    assert ledger.poll_ready("desc") == (item,)
    assert ledger.occupied["desc"] == capacity - 1

    refill_key, refill_request = _submission(capacity + 1)
    assert (
        _reserve(ledger, refill_key, refill_request, _ControlledProvider()) is not None
    )
    assert ledger.occupied["desc"] == capacity


def test_ledger_keeps_stage_capacity_independent_even_with_shared_provider():
    ledger = _ledger({"desc": 2, "json": 1})
    shared = _ControlledProvider()
    reserved = []
    for image_id in range(2):
        key, request = _submission(image_id, "desc")
        reserved.append(_reserve(ledger, key, request, shared))
    key, request = _submission(2, "json")
    json_pending = _reserve(ledger, key, request, shared)

    assert all(reserved)
    assert json_pending is not None
    assert ledger.occupied == {"desc": 2, "json": 1}
    assert _reserve(ledger, *_submission(3, "desc"), shared) is None
    assert _reserve(ledger, *_submission(4, "json"), shared) is None


def test_retry_reacquires_slot_after_cleaned_attempt_is_retired():
    ledger = _ledger({"desc": 1})
    first_key, first_request = _submission(0, attempt=0)
    first_provider = _ControlledProvider()
    first = _reserve(ledger, first_key, first_request, first_provider)
    assert first is not None
    ledger.launch(first)
    assert first_provider.entered.wait(2)
    first_provider.return_response.set()
    assert first.done.wait(2)
    assert first_provider.cleanup_entered.wait(2)
    # Completion/cleanup notification may precede the transport thread's final
    # return. Readiness follows A2: the actor must not accept or release this
    # attempt until the registered thread has exited.
    assert first.thread is not None
    first.thread.join(timeout=2)
    assert not first.thread.is_alive()

    assert ledger.poll_ready("desc") == (first,)
    assert ledger.accept(first) == ProviderResult(
        first_request.request_id, content="ok"
    )
    assert ledger.accept(first) is None
    ledger.retire(first)
    retry_key, retry_request = _submission(0, attempt=1)
    retry = _reserve(ledger, retry_key, retry_request, _ControlledProvider())

    assert retry is not None
    assert retry.request.request_id[-1] == "nonce-0-1"
    assert ledger.occupied["desc"] == 1


def test_capacity_is_retained_until_transport_cleanup_and_join_finish():
    ledger = _ledger({"desc": 1})
    cleanup_release = threading.Event()
    key, request = _submission(0)
    provider = _ControlledProvider(cleanup_barrier=cleanup_release)
    pending = _reserve(ledger, key, request, provider)
    assert pending is not None
    ledger.launch(pending)
    assert provider.entered.wait(2)
    provider.return_response.set()
    assert provider.cleanup_entered.wait(2)

    second_key, second_request = _submission(1)
    assert ledger.occupied["desc"] == 1
    assert _reserve(ledger, second_key, second_request, _ControlledProvider()) is None
    assert not pending.done.is_set()
    cleanup_release.set()
    assert pending.done.wait(2)
    assert pending.thread is not None
    pending.thread.join(timeout=2)
    assert not pending.thread.is_alive()

    assert ledger.poll_ready("desc") == (pending,)
    assert pending.thread is not None and not pending.thread.is_alive()
    assert provider.cleanup_complete
    assert ledger.occupied["desc"] == 0
    assert (
        _reserve(ledger, second_key, second_request, _ControlledProvider()) is not None
    )


def test_pipe_wait_rechecks_cancellation_after_unready_poll(monkeypatch):
    import time
    from types import SimpleNamespace

    stop = SimpleNamespace(signum=None)
    provider = ChildProvider(stop)
    provider._deadline = time.monotonic() + 10
    waits = []

    def select_after_stop(readers, writers, errors, timeout):
        waits.append(timeout)
        stop.signum = 15
        # A second call would be ready, exposing a missing cancellation check.
        return (readers if len(waits) > 1 else [], [], [])

    monkeypatch.setattr(batch_execution.select, "select", select_after_stop)
    assert not provider._wait(object(), writing=False)
    assert len(waits) == 1
    assert 0 < waits[0] <= batch_execution.CHILD_CANCEL_POLL_SECONDS


@pytest.mark.skipif(os.name == "nt", reason="real select-on-pipe path is POSIX-only")
def test_shutdown_cancels_real_transport_while_pipe_writer_holds_pipe(
    tmp_path, monkeypatch
):
    """Cancellation must wake select even while a writer still owns stdout."""
    import subprocess
    import sys
    import time
    from types import SimpleNamespace

    ledger = _ledger({"desc": 1})
    ready_file = tmp_path / "pipe-child-ready"
    script = "import sys,time; sys.stdin.buffer.read(); open(sys.argv[1],'w').write('ready'); time.sleep(30)"
    real_popen = subprocess.Popen
    real_select = batch_execution.select.select
    read_wait_entered = threading.Event()

    def observe_select(readers, writers, errors, timeout=None):
        if readers:
            read_wait_entered.set()
        return real_select(readers, writers, errors, timeout)

    monkeypatch.setattr(batch_execution.select, "select", observe_select)

    class HeldPipeProcess:
        def __init__(self, process, read_fd, write_fd):
            self._process = process
            self.stdin = process.stdin
            self.stdout = os.fdopen(read_fd, "rb", buffering=0)
            # This independent writer keeps select from observing EOF after the
            # real child is killed. It remains open through the shutdown checks.
            self.held_writer = os.fdopen(write_fd, "wb", buffering=0)

        @property
        def returncode(self):
            return self._process.returncode

        def poll(self):
            return self._process.poll()

        def kill(self):
            return self._process.kill()

        def wait(self, timeout=None):
            return self._process.wait(timeout=timeout)

    child_box = {}

    def spawn_pipe_holder(*_args, **kwargs):
        read_fd, write_fd = os.pipe()
        kwargs["stdout"] = write_fd
        try:
            process = real_popen(
                [sys.executable, "-c", script, str(ready_file)], **kwargs
            )
        except BaseException:
            os.close(read_fd)
            os.close(write_fd)
            raise
        child = HeldPipeProcess(process, read_fd, write_fd)
        child_box["child"] = child
        return child

    monkeypatch.setattr(batch_execution.subprocess, "Popen", spawn_pipe_holder)
    monkeypatch.setattr(batch_execution, "CHILD_REAP_ALLOWANCE_SECONDS", 0.2)
    key, _ = _submission(0)
    request = _request(request_id=key[1], timeout=10)
    stop = SimpleNamespace(signum=None)
    provider = ChildProvider(stop, cancelled=lambda: ledger.closed)
    provider._startup_allowance = 0
    pending = _reserve(ledger, key, request, provider)
    assert pending is not None
    ledger.launch(pending)
    pipe_reader = None
    try:
        deadline = time.monotonic() + 3
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready_file.exists(), "real child did not start and hold stdout"
        child = child_box["child"]
        assert child.poll() is None
        pipe_reader = os.dup(child.stdout.fileno())
        assert pending.thread is not None and pending.thread.is_alive()
        assert read_wait_entered.wait(1), "transport never entered its real pipe wait"
        assert ledger.occupied["desc"] == 1

        stop.signum = 15  # Inject the handled stop token, not an OS signal.
        ledger.close()
        cleanup_done = threading.Event()
        cleanup_errors = []

        def cancel_and_join():
            try:
                ledger.cancel_and_join(pending)
            except BaseException as exc:  # noqa: BLE001 - surfaced after teardown
                cleanup_errors.append(exc)
            finally:
                cleanup_done.set()

        cleanup = threading.Thread(target=cancel_and_join, daemon=True)
        cleanup.start()
        # The duplicate reader lets us verify the pipe is still empty/open after
        # the direct child is killed; the test still holds its write end.
        deadline = time.monotonic() + 1
        while child.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert child.poll() is not None, "shutdown did not stop the direct child"
        assert real_select([pipe_reader], [], [], 0)[0] == []
        assert not child.held_writer.closed
        assert ledger.occupied["desc"] == 1
        assert cleanup_done.wait(0.5), "stop did not wake transport select"
        assert not pending.thread.is_alive()
        assert ledger.occupied["desc"] == 1  # poll_ready owns slot release
    finally:
        child = child_box.get("child")
        if child is not None and not child.held_writer.closed:
            child.held_writer.close()
        if pipe_reader is not None:
            os.close(pipe_reader)
        provider.terminate()
        if "cleanup" in locals():
            cleanup.join(timeout=7)
        if pending.thread is not None:
            pending.thread.join(timeout=7)

    assert cleanup_done.is_set(), (
        "cancellation did not join transport after pipe release"
    )
    assert not cleanup_errors, cleanup_errors
    assert pending.thread is not None and not pending.thread.is_alive()
    assert child.poll() is not None
    assert ledger.poll_ready("desc") == (pending,)
    assert ledger.occupied["desc"] == 0
    ledger.retire(pending)


def test_close_wins_reserved_before_launch_without_starting_transport():
    ledger = _ledger({"desc": 1})
    key, request = _submission(0)
    provider = _ControlledProvider()
    pending = _reserve(ledger, key, request, provider)
    assert pending is not None
    ledger.close()

    ledger.launch(pending)

    assert pending.done.is_set()
    assert pending.thread is None
    assert pending.result == ProviderResult(
        request.request_id, error_category="interrupted"
    )
    assert ledger.poll_ready("desc") == (pending,)
    assert ledger.accept(pending) is None
    assert provider.entered.is_set() is False
    ledger.retire(pending)


def test_close_during_delayed_spawn_reaps_child_registered_after_snapshot(monkeypatch):
    ledger = _ledger({"desc": 1})
    spawn_entered = threading.Event()
    release_spawn = threading.Event()
    child = _PipeChild(_reply_frame({"content": "must not be accepted"}))

    def delayed_spawn(*_args, **_kwargs):
        spawn_entered.set()
        assert release_spawn.wait(3)
        return child

    monkeypatch.setattr(batch_execution.subprocess, "Popen", delayed_spawn)
    key, request = _submission(0)
    provider = ChildProvider(cancelled=lambda: ledger.closed)
    pending = _reserve(ledger, key, request, provider)
    assert pending is not None
    ledger.launch(pending)
    assert spawn_entered.wait(2)

    assert ledger.close() == (pending,)
    cleanup = threading.Thread(
        target=ledger.cancel_and_join, args=(pending,), daemon=True
    )
    cleanup.start()
    assert cleanup.is_alive()  # Cleanup owns the reserved transport during Popen.
    release_spawn.set()
    cleanup.join(timeout=5)

    assert not cleanup.is_alive()
    assert pending.done.is_set()
    assert pending.result == ProviderResult(
        request.request_id, error_category="interrupted"
    )
    assert child.killed and child.waited
    assert provider.cleanup_complete
    assert ledger.poll_ready("desc") == (pending,)
    ledger.retire(pending)


@pytest.mark.parametrize("error_type", [RuntimeError, OSError])
def test_thread_start_failure_is_request_local_and_releases_after_clean_poll(
    monkeypatch,
    error_type,
):
    ledger = _ledger({"desc": 1})
    key, request = _submission(0)
    provider = _ControlledProvider()
    pending = _reserve(ledger, key, request, provider)
    assert pending is not None

    def fail_start(_thread):
        raise error_type("synthetic start failure")

    monkeypatch.setattr(threading.Thread, "start", fail_start)
    ledger.launch(pending)

    assert pending.result == ProviderResult(
        request.request_id, error_category="provider_unavailable"
    )
    assert pending.done.is_set()
    assert ledger.poll_ready("desc") == (pending,)
    assert ledger.occupied["desc"] == 0
    assert ledger.accept(pending) == pending.result


def test_helper_registration_and_start_are_atomic_with_termination(monkeypatch):
    start_paused = threading.Event()
    allow_start = threading.Event()
    terminate_entered = threading.Event()
    terminate_finished = threading.Event()

    class BlockingInput:
        closed = False

        def __init__(self, killed):
            self.killed = killed

        def write(self, data):
            assert self.killed.wait(3)
            return len(data)

        def flush(self):
            pass

        def close(self):
            self.closed = True

    class BlockingOutput:
        closed = False

        def read(self, _count):
            return b""

        def close(self):
            self.closed = True

    class Process:
        def __init__(self):
            self.killed = threading.Event()
            self.stdin = BlockingInput(self.killed)
            self.stdout = BlockingOutput()
            self.returncode = None

        def poll(self):
            return self.returncode

        def kill(self):
            self.killed.set()
            self.returncode = -9

        def wait(self, timeout=None):
            return self.returncode

    provider = ChildProvider()
    process = Process()
    cast(Any, provider)._process = process
    provider._deadline = batch_execution.monotonic() + 4
    original_start = threading.Thread.start

    def paused_start(thread):
        if thread.name == "image-clarus-pipe-exchange":
            start_paused.set()
            assert allow_start.wait(3)
        return original_start(thread)

    monkeypatch.setattr(threading.Thread, "start", paused_start)
    exchange_result = {}
    exchange = threading.Thread(
        target=lambda: exchange_result.setdefault(
            "frame", provider._exchange_threaded(process, b"frame")
        ),
        daemon=True,
    )
    exchange.start()
    assert start_paused.wait(2)

    def terminate():
        terminate_entered.set()
        provider.terminate()
        terminate_finished.set()

    cleanup = threading.Thread(target=terminate, daemon=True)
    cleanup.start()
    assert terminate_entered.wait(2)
    assert not terminate_finished.wait(0.05)
    allow_start.set()
    exchange.join(timeout=5)
    cleanup.join(timeout=5)

    assert not exchange.is_alive() and not cleanup.is_alive()
    assert exchange_result["frame"] is None
    assert terminate_finished.is_set()
    assert provider.cleanup_complete


def test_live_helper_retains_ledger_slot_until_external_join(monkeypatch):
    """A completed exchange remains owned until its helper thread exits."""

    class Input:
        closed = False

        def write(self, _data):
            return None

        def flush(self):
            return None

        def close(self):
            self.closed = True

    class Output:
        closed = False

        def read(self, _count):
            return b""

        def close(self):
            self.closed = True

    class Process:
        def __init__(self):
            self.stdin = Input()
            self.stdout = Output()
            self.returncode = 0

        def poll(self):
            return self.returncode

        def kill(self):
            self.returncode = -9

        def wait(self, timeout=None):
            return self.returncode

    release_exit = threading.Event()
    helper_target_returned = threading.Event()
    original_run = threading.Thread.run
    monkeypatch.setattr(batch_execution, "CHILD_REAP_ALLOWANCE_SECONDS", 0.05)

    def pause_after_target(thread):
        original_run(thread)
        if thread.name == "image-clarus-pipe-exchange":
            helper_target_returned.set()
            assert release_exit.wait(3), "test did not release helper exit"

    monkeypatch.setattr(threading.Thread, "run", pause_after_target)
    monkeypatch.setattr(
        batch_execution.subprocess, "Popen", lambda *_args, **_kwargs: Process()
    )
    provider = ChildProvider()
    provider._portable_io = lambda: False
    provider._startup_allowance = 0.05
    ledger = _ledger({"desc": 1})
    key, request = _submission(0)
    pending = _reserve(ledger, key, request, provider)
    assert pending is not None

    try:
        ledger.launch(pending)
        assert helper_target_returned.wait(2), "exchange helper did not reach exit hold"
        helper = next(
            thread
            for thread in tuple(provider._helper_threads)
            if thread.name == "image-clarus-pipe-exchange"
        )
        assert helper.is_alive()

        # The exchange target returned, but its Thread is alive. The transport
        # cleanup join must keep the ledger reservation until it can confirm exit.
        assert not pending.done.wait(0.05)
        assert ledger.occupied["desc"] == 1
        assert _reserve(ledger, *_submission(1), ChildProvider()) is None
    finally:
        release_exit.set()

    assert pending.done.wait(2), "transport did not publish cleanup state after join"
    assert pending.thread is not None
    pending.thread.join(timeout=2)
    assert not pending.thread.is_alive()
    assert not helper.is_alive()
    assert ledger.poll_ready("desc") == (pending,)
    assert ledger.occupied["desc"] == 0
    assert provider.cleanup_complete


@pytest.mark.parametrize("error_type", [RuntimeError, OSError])
def test_helper_start_failure_does_not_register_unjoinable_thread(
    monkeypatch, error_type
):
    provider = ChildProvider()
    provider._deadline = batch_execution.monotonic() + 1
    process = type(
        "Process",
        (),
        {"stdin": object(), "stdout": object()},
    )()

    def fail_start(_thread):
        raise error_type("synthetic helper start failure")

    monkeypatch.setattr(threading.Thread, "start", fail_start)
    assert provider._exchange_threaded(process, b"frame") is None
    assert not provider._helper_threads
    assert provider.cleanup_complete


def test_incomplete_cleanup_is_fatal_and_never_releases_capacity():
    ledger = _ledger({"desc": 1})
    key, request = _submission(0)
    provider = _ControlledProvider(broken_cleanup=True)
    pending = _reserve(ledger, key, request, provider)
    assert pending is not None
    ledger.launch(pending)
    assert provider.entered.wait(2)
    provider.return_response.set()
    assert pending.done.wait(2)
    assert pending.thread is not None
    pending.thread.join(timeout=2)
    assert not pending.thread.is_alive()

    with pytest.raises(RuntimeError, match="cleanup incomplete"):
        ledger.poll_ready("desc")

    assert ledger.occupied["desc"] == 1
    assert ledger.pending[key] is pending
    assert pending.thread is not None and not pending.thread.is_alive()


class _SyntheticTransportBaseException(BaseException):
    pass


def test_baseexception_from_call_is_fatal_not_a_request_result():
    ledger = _ledger({"desc": 1})
    key, request = _submission(0)

    class FatalCall(_ControlledProvider):
        def call(self, request):
            self.entered.set()
            raise _SyntheticTransportBaseException("synthetic private detail")

    provider = FatalCall()
    pending = _reserve(ledger, key, request, provider)
    assert pending is not None
    ledger.launch(pending)

    assert pending.done.wait(2), "fatal transport did not notify its waiter"
    assert pending.thread is not None
    pending.thread.join(timeout=2)
    assert not pending.thread.is_alive()
    assert pending.result is None
    assert pending.fatal_error == "provider transport failed"
    assert "synthetic private detail" not in pending.fatal_error
    assert pending.cleanup_complete
    with pytest.raises(RuntimeError, match="cleanup incomplete"):
        ledger.poll_ready("desc")
    assert ledger.occupied["desc"] == 1
    assert ledger.pending[key] is pending


def test_baseexception_from_terminate_notifies_waiter_and_retains_slot():
    ledger = _ledger({"desc": 1})
    key, request = _submission(0)

    class FatalCleanup(_ControlledProvider):
        def call(self, request):
            self._clean = False
            self.entered.set()
            return ProviderResult(request.request_id, content="transport reply")

        def terminate(self):
            self.cleanup_entered.set()
            raise _SyntheticTransportBaseException("synthetic cleanup detail")

    provider = FatalCleanup()
    pending = _reserve(ledger, key, request, provider)
    assert pending is not None
    ledger.launch(pending)

    assert pending.done.wait(2), "cleanup failure stranded its waiter"
    assert pending.thread is not None
    pending.thread.join(timeout=2)
    assert not pending.thread.is_alive()
    assert pending.result == ProviderResult(
        request.request_id, content="transport reply"
    )
    assert pending.fatal_error == "provider cleanup failed"
    assert "synthetic cleanup detail" not in pending.fatal_error
    assert not pending.cleanup_complete
    with pytest.raises(RuntimeError, match="cleanup incomplete"):
        ledger.poll_ready("desc")
    assert ledger.occupied["desc"] == 1
    assert ledger.pending[key] is pending


def test_duplicate_stale_and_mismatched_live_requests_have_distinct_disposition():
    ledger = _ledger({"desc": 1})
    key, request = _submission(0)
    pending = _reserve(ledger, key, request, _ControlledProvider())
    assert pending is not None
    with pytest.raises(RuntimeError, match="duplicate"):
        _reserve(ledger, key, request, _ControlledProvider())
    pending.result = ProviderResult(request.request_id, content="ok")
    pending.cleanup_complete = True
    cast(Any, pending.provider).mark_clean()
    pending.done.set()
    ledger.poll_ready("desc")
    result = ledger.accept(pending)
    assert result is not None and result.content == "ok"
    ledger.retire(pending)

    assert ledger.accept(pending) is None
    assert ledger.occupied["desc"] == 0

    live_key, live_request = _submission(1)
    live = _reserve(ledger, live_key, live_request, _ControlledProvider())
    assert live is not None
    live.result = ProviderResult(("wrong", "desc", 0, "wrong"), content="bad")
    live.cleanup_complete = True
    cast(Any, live.provider).mark_clean()
    live.done.set()
    ledger.poll_ready("desc")
    with pytest.raises(RuntimeError, match="identity mismatch"):
        ledger.accept(live)


def test_poll_ready_does_not_wait_for_transport_thread_after_done(monkeypatch):
    ledger = _ledger({"desc": 1})
    done_set = threading.Event()
    allow_transport_exit = threading.Event()

    class HeldDone:
        def set(self):
            done_set.set()
            assert allow_transport_exit.wait(3), "test did not release transport thread"

        def is_set(self):
            return done_set.is_set()

    key, request = _submission(0)
    provider = _ControlledProvider()
    pending = _reserve(ledger, key, request, provider)
    assert pending is not None
    pending.done = HeldDone()
    ledger.launch(pending)
    assert provider.entered.wait(2)
    provider.return_response.set()
    try:
        assert done_set.wait(2)
        # The completion flag is visible, but the registered transport is still
        # executing its final return from Event.set(). Polling must not join it.
        assert pending.thread is not None and pending.thread.is_alive()
        assert ledger.poll_ready("desc") == ()
        assert ledger.occupied["desc"] == 1
        assert _reserve(ledger, *_submission(1), _ControlledProvider()) is None
    finally:
        allow_transport_exit.set()

    assert pending.thread is not None
    pending.thread.join(timeout=2)
    assert not pending.thread.is_alive()
    assert ledger.poll_ready("desc") == (pending,)
    assert ledger.occupied["desc"] == 0
    assert provider.cleanup_complete


def test_coordinator_shutdown_cleanup_does_not_hold_its_condition(
    tmp_path, monkeypatch
):
    """Shutdown transport cleanup runs outside the real coordinator lock."""
    from types import SimpleNamespace

    from image_clarus.artifacts import ArtifactService
    from image_clarus.batch_plan import PlanningInput, build_plan
    from image_clarus.results import StageResult
    from image_clarus.stage_protocol import Terminal, WorkRequired

    image = tmp_path / "shutdown.jpg"
    image.write_bytes(b"synthetic-image")
    stage_entered = threading.Event()
    provider_entered = threading.Event()
    cleanup_entered = threading.Event()
    release_cleanup = threading.Event()
    release_provider = threading.Event()
    captured = {}

    request_id = (str(image), "desc", 0, "shutdown-pending")
    request = Request(
        request_id,
        "synthetic",
        {"provider": {}, "model": {}, "arguments": {}},
        "continuation",
    )

    class BlockingCleanupProvider(ChildProvider):
        def call(self, request):
            assert request.request_id == request_id
            provider_entered.set()
            assert release_provider.wait(3), "test did not release pending provider"
            return ProviderResult(request_id, content="synthetic response")

        def terminate(self):
            coordinator = getattr(self._cancelled, "__self__", None)
            assert coordinator is not None
            captured["coordinator"] = coordinator
            cleanup_entered.set()
            assert release_cleanup.wait(3), "test did not release shutdown cleanup"
            release_provider.set()
            super().terminate()

    monkeypatch.setattr(batch_execution, "ChildProvider", BlockingCleanupProvider)
    config = {
        "state": {"directory": None, "accumulate_categories": True},
        "pipeline": {"missing_prerequisite": "fail", "on_stage_failure": "continue"},
        "stages": {"desc": {"regenerate": False}},
    }

    def inspect(_image, *_args, **_kwargs):
        stage_entered.set()
        return WorkRequired("desc", _image, object())

    def advance(_context, provider_result):
        if provider_result is None:
            return request
        assert provider_result == ProviderResult(
            request_id, content="synthetic response"
        )
        return Terminal(StageResult("desc", "completed"))

    stage = SimpleNamespace(
        name="desc",
        uses_llm=True,
        skip_if_valid_output_exists=False,
        predicted_output_exists=lambda _image: False,
        inspect=inspect,
        start_or_resume=advance,
    )
    plan = build_plan(
        [PlanningInput(str(image), (str(image), str(tmp_path.resolve()), "file"))],
        config,
        selected=("desc",),
        stages=(stage,),
    )
    stop = SimpleNamespace(signum=None)
    result_box = {}
    worker = threading.Thread(
        target=lambda: result_box.setdefault(
            "result",
            batch_execution.run_concurrent(
                plan,
                config,
                SimpleNamespace(artifacts=ArtifactService(), provider_factory=None),
                cwd=tmp_path,
                stop=stop,
                inspect_stage=inspect,
                execute_stage=advance,
                drain_timeout=2,
            ),
        ),
        daemon=True,
    )
    worker.start()
    try:
        assert stage_entered.wait(2)
        assert provider_entered.wait(2), "provider request never became pending"
        coordinator_ready = threading.Event()

        def request_shutdown():
            # Stop only after the real actor has submitted a live request.
            stop.signum = 15
            coordinator_ready.set()

        request_shutdown()
        assert coordinator_ready.wait(1)
        assert cleanup_entered.wait(2)
        coordinator = captured["coordinator"]
        pending = tuple(coordinator._request_ledger.pending.values())
        assert len(pending) == 1 and not pending[0].done.is_set(), pending
        assert pending[0].thread is not None and pending[0].thread.is_alive()
        acquired = coordinator._condition.acquire(timeout=0.5)
        assert acquired, (
            "shutdown cleanup is blocking while holding coordinator condition"
        )
        coordinator._condition.release()
    finally:
        release_cleanup.set()
        worker.join(timeout=5)

    assert not worker.is_alive(), "coordinator did not finish after cleanup release"
    assert "result" in result_box
