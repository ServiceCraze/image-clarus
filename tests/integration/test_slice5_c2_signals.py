"""Slice 5 concurrent CLI signals, transport ownership, and fresh rescan.

The CLI and disposable provider-worker children are real processes. Provider
traffic is synthetic and confined to loopback. Filesystem barriers instrument
child creation only; they do not replace the provider transport or signal handler.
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from test_single_image_pipeline import png

ROOT = Path(__file__).resolve().parents[2]
WAIT = 15
pytestmark = pytest.mark.skipif(
    os.name != "posix", reason="POSIX signal/process semantics"
)


class HeldProvider:
    """Local synthetic OpenAI-compatible endpoint with per-image response gates."""

    def __init__(self):
        self.lock = threading.Lock()
        self.requests: list[str] = []
        self.holds: set[str] = set()
        self.entered: dict[str, threading.Event] = {}
        self.release: dict[str, threading.Event] = {}
        self.errors: list[str] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                try:
                    request = json.loads(
                        self.rfile.read(int(self.headers["Content-Length"]))
                    )
                    data_url = request["messages"][1]["content"][0]["image_url"]["url"]
                    image = base64.b64decode(data_url.split(",", 1)[1])
                    identity = f"image-{image[-1]}"
                    with owner.lock:
                        owner.requests.append(identity)
                    owner.entered.setdefault(identity, threading.Event()).set()
                    gate = owner.release.setdefault(identity, threading.Event())
                    if identity not in owner.holds:
                        gate.set()
                    if not gate.wait(WAIT + 15):
                        raise TimeoutError(f"test did not release {identity}")
                    body = json.dumps(
                        {
                            "choices": [
                                {
                                    "index": 0,
                                    "finish_reason": "stop",
                                    "message": {
                                        "role": "assistant",
                                        "content": f"Synthetic description for {identity}.",
                                    },
                                }
                            ]
                        }
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                except (TimeoutError, KeyError, ValueError, OSError) as exc:
                    owner.errors.append(repr(exc))

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def port(self):
        return self.server.server_port

    def close(self):
        for gate in self.release.values():
            gate.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        assert not self.thread.is_alive(), "loopback server thread leaked"


def _config(path: Path, port: int, limit: int = 2):
    path.write_text(
        f"providers:\n  local:\n    base_url: http://127.0.0.1:{port}/v1\n"
        "models:\n  local-model:\n    provider: local\n    model_id: synthetic-only\n"
        "stages:\n  desc:\n"
        f"    model: local-model\n    max_concurrent_requests: {limit}\n"
    )


def _images(root: Path, count: int):
    result = []
    for index in range(count):
        path = root / f"image-{index}.png"
        path.write_bytes(png() + bytes([index]))
        result.append(path)
    return result


def _env(root: Path, *, inject_sitecustomize: bool = False):
    paths = [str(ROOT / "src")]
    if inject_sitecustomize:
        paths.insert(0, str(root))
    return {
        **os.environ,
        "HOME": str(root / "home"),
        "NO_PROXY": "*",
        "no_proxy": "*",
        "PYTHONPATH": os.pathsep.join(paths),
    }


def _cli(images, config, *, verbose=True):
    command = [
        sys.executable,
        "-m",
        "image_clarus",
        "process",
        str(images[0].parent),
        "--config",
        str(config),
        "--stages",
        "desc",
    ]
    if verbose:
        command.append("--verbose")
    return command


def _wait_pid_gone(pid: int, process: subprocess.Popen, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            # A terminated, unreaped PID is not acceptable ownership cleanup.
        time.sleep(0.02)
    pytest.fail(f"provider child {pid} remained alive or unreaped after CLI exit")


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("delivery", ["process", "process_group"])
def test_signal_cancels_all_held_requests_then_fresh_cli_resumes(
    tmp_path, signum, delivery
):
    """Two real pending workers are cancelled; a new CLI reuses completed work."""
    provider = HeldProvider()
    images_dir = tmp_path / "images"
    images_dir.mkdir()
    images = _images(images_dir, 4)
    config = tmp_path / "config.yaml"
    _config(config, provider.port, limit=2)
    provider.holds.update({"image-1", "image-2"})

    # Observe actual disposable worker PIDs at their Popen boundary. These are
    # child workers, not server-side request IDs or synthetic ownership tokens.
    pid_log = tmp_path / "worker-pids"
    received = tmp_path / "handled-signals"
    (tmp_path / "sitecustomize.py").write_text(
        f"""import os, signal, subprocess
from pathlib import Path
_real_popen = subprocess.Popen
_real_signal = signal.signal

def observe_handler(signum, handler):
    if callable(handler) and handler.__name__ == 'request':
        def observed(received_signal, frame):
            try:
                handler(received_signal, frame)
            finally:
                with Path({str(received)!r}).open('a') as stream:
                    stream.write(str(received_signal) + chr(10))
        return _real_signal(signum, observed)
    return _real_signal(signum, handler)
signal.signal = observe_handler

def tracked_popen(args, *positional, **kwargs):
    child = _real_popen(args, *positional, **kwargs)
    if isinstance(args, (list, tuple)) and args[-2:] == ['-m', 'image_clarus.provider_worker']:
        with Path(os.environ['CLARUS_WORKER_PID_LOG']).open('a') as stream:
            stream.write(f'{{child.pid}} {{os.getpgid(child.pid)}}' + chr(10))
    return child
subprocess.Popen = tracked_popen
"""
    )
    env = _env(tmp_path, inject_sitecustomize=True)
    env["CLARUS_WORKER_PID_LOG"] = str(pid_log)
    process = subprocess.Popen(
        _cli(images, config),
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        # image-0 completes first; image-1 and image-2 then occupy both slots.
        assert provider.entered.setdefault("image-0", threading.Event()).wait(WAIT)
        for identity in ("image-1", "image-2"):
            assert provider.entered.setdefault(identity, threading.Event()).wait(WAIT)
        completed = Path(str(images[0]) + ".desc.txt")
        deadline = time.monotonic() + WAIT
        while not completed.exists() and time.monotonic() < deadline:
            assert process.poll() is None
            time.sleep(0.02)
        assert completed.read_text() == "Synthetic description for image-0."
        assert not provider.release["image-1"].is_set()
        assert not provider.release["image-2"].is_set()
        worker_groups = [
            tuple(map(int, line.split())) for line in pid_log.read_text().splitlines()
        ]
        pids = [pid for pid, _group in worker_groups]
        assert len(pids) == 3, pids
        assert all(group == pid for pid, group in worker_groups)
        assert all(group != process.pid for _pid, group in worker_groups)

        if delivery == "process_group":
            os.killpg(process.pid, signum)
        else:
            process.send_signal(signum)
        deadline = time.monotonic() + WAIT
        while (
            not received.exists()
            and process.poll() is None
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert received.exists(), "signal handler did not acknowledge stop"
        assert received.read_text().splitlines() == [str(signum)]
        stdout, stderr = process.communicate(timeout=WAIT)
        assert process.returncode == 128 + signum, (stdout, stderr)
        assert not provider.release["image-1"].is_set()
        assert not provider.release["image-2"].is_set()
        assert len(provider.requests) == 3, provider.requests
        assert "interrupted" in stdout.lower(), stdout
        assert "summary" in stdout.lower(), stdout
        assert provider.errors == [], provider.errors
        for pid in pids:
            _wait_pid_gone(pid, process)
        assert completed.read_text() == "Synthetic description for image-0."
        assert not Path(str(images[1]) + ".desc.txt").exists()
        assert not Path(str(images[2]) + ".desc.txt").exists()
        assert not Path(str(images[3]) + ".desc.txt").exists()
        assert all(
            path.read_bytes() == png() + bytes([i]) for i, path in enumerate(images)
        )

        # A new CLI process performs an ordinary rescan: retain the completed
        # artifact and process the remaining three without any checkpoint file.
        for gate in provider.release.values():
            gate.set()
        resumed = subprocess.run(
            _cli(images, config),
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert resumed.returncode == 0, (resumed.stdout, resumed.stderr)
        assert len(provider.requests) == 6, provider.requests
        assert provider.requests.count("image-0") == 1
        assert [path.read_text() for path in sorted(images_dir.glob("*.desc.txt"))] == [
            f"Synthetic description for image-{index}." for index in range(4)
        ]
        assert all(
            path.read_bytes() == png() + bytes([i]) for i, path in enumerate(images)
        )
    finally:
        for gate in provider.release.values():
            gate.set()
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=10)
        provider.close()


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_signal_cancels_multiple_requests_during_partial_response(tmp_path, signum):
    """A real signal cancels pending transports after a partial response body."""
    requests_lock = threading.Lock()
    requests: list[str] = []
    both_arrived = threading.Event()
    partial_sent = threading.Event()
    release_partial = threading.Event()
    received = tmp_path / "handled-signals"
    pid_log = tmp_path / "worker-pids"
    identities = {"image-0", "image-1"}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            data_url = request["messages"][1]["content"][0]["image_url"]["url"]
            raw = base64.b64decode(data_url.split(",", 1)[1])
            identity = f"image-{raw[-1]}"
            with requests_lock:
                requests.append(identity)
                if set(requests) >= identities:
                    both_arrived.set()

            if identity == "image-0":
                body = json.dumps(
                    {
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": "stop",
                                "message": {
                                    "role": "assistant",
                                    "content": "Synthetic partial-response result.",
                                },
                            }
                        ]
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body[: max(1, len(body) // 2)])
                self.wfile.flush()
                partial_sent.set()
                release_partial.wait(WAIT + 10)
            else:
                release_partial.wait(WAIT + 10)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    images_dir = tmp_path / "images"
    images_dir.mkdir()
    images = _images(images_dir, 3)
    config = tmp_path / "config.yaml"
    _config(config, server.server_port, limit=2)
    (tmp_path / "sitecustomize.py").write_text(
        f"""import os, signal, subprocess
from pathlib import Path
_real_popen = subprocess.Popen
_real_signal = signal.signal
def observe_handler(signum, handler):
    if callable(handler) and handler.__name__ == 'request':
        def observed(received_signal, frame):
            try:
                handler(received_signal, frame)
            finally:
                # This is an acknowledgement after request() has set stop and
                # either returned or raised _SignalInterrupt, not merely proof
                # that the OS entered this wrapper.
                with Path({str(received)!r}).open('a') as stream:
                    stream.write(str(received_signal) + chr(10))
        return _real_signal(signum, observed)
    return _real_signal(signum, handler)
signal.signal = observe_handler
def tracked_popen(args, *positional, **kwargs):
    child = _real_popen(args, *positional, **kwargs)
    if isinstance(args, (list, tuple)) and args[-2:] == ['-m', 'image_clarus.provider_worker']:
        with Path({str(pid_log)!r}).open('a') as stream:
            stream.write(f'{{child.pid}} {{os.getpgid(child.pid)}}' + chr(10))
    return child
subprocess.Popen = tracked_popen
"""
    )
    env = _env(tmp_path, inject_sitecustomize=True)
    process = subprocess.Popen(
        _cli(images, config),
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert both_arrived.wait(WAIT), (
            f"pending requests not both observed: {requests}"
        )
        assert partial_sent.wait(WAIT), (
            "provider did not transfer a partial response body"
        )
        assert not release_partial.is_set()
        with requests_lock:
            assert sorted(requests) == ["image-0", "image-1"], requests
        worker_rows = [
            tuple(map(int, line.split())) for line in pid_log.read_text().splitlines()
        ]
        worker_pids = [pid for pid, _group in worker_rows]
        assert len(worker_pids) == 2, worker_rows
        assert all(group == pid and group != process.pid for pid, group in worker_rows)

        process.send_signal(signum)
        deadline = time.monotonic() + WAIT
        while (
            not received.exists()
            and process.poll() is None
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert received.exists(), "signal was not delivered to the installed handler"
        assert received.read_text().splitlines() == [str(signum)]
        assert not release_partial.is_set()

        stdout, stderr = process.communicate(timeout=WAIT)
        assert process.returncode == 128 + signum, (stdout, stderr)
        assert "interrupted" in stdout.lower(), stdout
        assert len(requests) == 2, requests
        for pid in worker_pids:
            _wait_pid_gone(pid, process)
        assert all(not Path(str(path) + ".desc.txt").exists() for path in images)
        assert all(
            path.read_bytes() == png() + bytes([i]) for i, path in enumerate(images)
        )
    finally:
        release_partial.set()
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=10)
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)
        assert not server_thread.is_alive(), "loopback server thread leaked"


def test_signal_during_provider_child_creation_reaps_late_registered_child(tmp_path):
    """A real child returned after stop is registered, cancelled, and reaped."""
    provider = HeldProvider()
    image_dir = tmp_path / "images"
    image_dir.mkdir()
    images = _images(image_dir, 1)
    config = tmp_path / "config.yaml"
    _config(config, provider.port, limit=2)
    spawn_entered = tmp_path / "spawn-entered"
    spawn_release = tmp_path / "spawn-release"
    signal_seen = tmp_path / "signal-seen"
    pid_log = tmp_path / "worker-pids"
    (tmp_path / "sitecustomize.py").write_text(
        f"""import os, signal, subprocess, time
from pathlib import Path
_real_popen = subprocess.Popen
_real_signal = signal.signal

def track_signal(signum, handler):
    if callable(handler) and handler.__name__ == 'request':
        def observed(received, frame):
            handler(received, frame)
            Path({str(signal_seen)!r}).touch()
        return _real_signal(signum, observed)
    return _real_signal(signum, handler)
signal.signal = track_signal

def tracked_popen(args, *positional, **kwargs):
    is_worker = isinstance(args, (list, tuple)) and args[-2:] == ['-m', 'image_clarus.provider_worker']
    if is_worker:
        Path({str(spawn_entered)!r}).touch()
        deadline = time.monotonic() + 20
        while not Path({str(spawn_release)!r}).exists():
            if time.monotonic() >= deadline: raise RuntimeError('spawn test barrier timed out')
            time.sleep(.01)
    child = _real_popen(args, *positional, **kwargs)
    if is_worker:
        with Path(os.environ['CLARUS_WORKER_PID_LOG']).open('a') as stream:
            stream.write(f'{{child.pid}} {{os.getpgid(child.pid)}}' + chr(10))
    return child
subprocess.Popen = tracked_popen
"""
    )
    env = _env(tmp_path, inject_sitecustomize=True)
    env["CLARUS_WORKER_PID_LOG"] = str(pid_log)
    process = subprocess.Popen(
        _cli(images, config),
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + WAIT
        while (
            not spawn_entered.exists()
            and process.poll() is None
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert spawn_entered.exists(), (
            f"provider child spawn not reached; exit={process.poll()}"
        )
        process.send_signal(signal.SIGTERM)
        deadline = time.monotonic() + WAIT
        while (
            not signal_seen.exists()
            and process.poll() is None
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert signal_seen.exists(), (
            "CLI did not handle SIGTERM before delayed Popen release"
        )
        # Release actual Popen after the CLI has observed stop. ChildProvider's
        # register-then-recheck must own and terminate the late child.
        spawn_release.touch()
        stdout, stderr = process.communicate(timeout=WAIT)
        assert process.returncode == 143, (stdout, stderr)
        assert provider.requests == [], provider.requests
        worker_pid, worker_group = map(int, pid_log.read_text().split())
        assert worker_group == worker_pid
        assert worker_group != process.pid
        _wait_pid_gone(worker_pid, process)
        assert not Path(str(images[0]) + ".desc.txt").exists()
        assert images[0].read_bytes() == png() + b"\x00"
    finally:
        spawn_release.touch()
        for gate in provider.release.values():
            gate.set()
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=10)
        provider.close()
