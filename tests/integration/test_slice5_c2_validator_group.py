"""Slice 5 concurrent requests plus a protected real validator child.

The CLI, provider workers, and schema validator are real processes. Provider
traffic and image bytes are synthetic and loopback-only; sitecustomize adds
barriers and records process identity without substituting validation or signals.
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

ROOT = Path(__file__).resolve().parents[2]
WAIT = 15


class HeldProvider:
    """Loopback provider returning one response and holding two others."""

    def __init__(self, held: set[str]):
        self.held = held
        self.lock = threading.Lock()
        self.requests: list[str] = []
        self.entered: dict[str, threading.Event] = {}
        self.release: dict[str, threading.Event] = {}
        self.errors: list[str] = []
        self.active_handlers = 0
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                with owner.lock:
                    owner.active_handlers += 1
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
                    if identity not in owner.held:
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
                                        "content": "synthetic generated description",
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
                    # CLI cancellation intentionally closes held transports.
                    pass
                except (OSError, ValueError, KeyError, IndexError, TimeoutError) as exc:
                    owner.errors.append(repr(exc))
                finally:
                    with owner.lock:
                        owner.active_handlers -= 1

            def log_message(self, format, *args):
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
        assert not self.thread.is_alive(), "loopback provider thread leaked"
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with self.lock:
                if self.active_handlers == 0:
                    break
            time.sleep(0.01)
        with self.lock:
            assert self.active_handlers == 0, "loopback request handler leaked"


def _wait(predicate, process, message, timeout=WAIT):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        if process.poll() is not None:
            break
        time.sleep(0.01)
    pytest.fail(f"{message}; CLI exit={process.poll()}")


def _wait_pid_reaped(pid: int, process: subprocess.Popen, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
        time.sleep(0.02)
    pytest.fail(f"owned child {pid} remained alive or unreaped after CLI exit")


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups required")
@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_repeated_group_signals_drain_validator_with_other_requests_pending(
    tmp_path, signum
):
    """Repeated group signals cannot kill validation or strand pending requests."""
    marker = tmp_path / "validator-entered"
    received = tmp_path / "received-signals"
    release_validator = tmp_path / "release-validator"
    child_log = tmp_path / "provider-child-pids"
    held_images = {"image-1", "image-2"}
    provider = HeldProvider(held_images)

    injection = f"""import os, signal, subprocess, time
from pathlib import Path
from image_clarus import schema_worker
from image_clarus.artifacts import ArtifactService
real_signal = signal.signal
def install(sig, handler):
    if callable(handler) and handler.__name__ == "request":
        def observed(received, frame):
            handler(received, frame)
            with Path({str(received)!r}).open("a") as stream:
                stream.write(str(received) + "\\n")
        return real_signal(sig, observed)
    return real_signal(sig, handler)
signal.signal = install

real_popen = subprocess.Popen
def tracked_popen(args, *positional, **kwargs):
    child = real_popen(args, *positional, **kwargs)
    if isinstance(args, (list, tuple)) and args[-2:] == ["-m", "image_clarus.provider_worker"]:
        with Path({str(child_log)!r}).open("a") as stream:
            stream.write(str(child.pid) + "\\n")
    return child
subprocess.Popen = tracked_popen

original_validate = ArtifactService._validate
def validate(self, validator, data, category):
    if self._last_point.get() == "output_validate":
        def with_real_validator(value):
            result = schema_worker.validate(
                '{{"type":"object","title":"slice5-protected-validator"}}',
                {{}}, timeout=10,
            )
            return result == {{"status": "ok"}} and validator(value)
        return original_validate(self, with_real_validator, data, category)
    return original_validate(self, validator, data, category)
ArtifactService._validate = validate

from jsonschema import Draft202012Validator
original_errors = Draft202012Validator.iter_errors
def errors(self, instance, *args, **kwargs):
    if self.schema == {{"type":"object","title":"slice5-protected-validator"}} and instance == {{}}:
        Path({str(marker)!r}).write_text(str(os.getpid()) + " " + str(os.getpgrp()))
        deadline = time.monotonic() + 20
        while not Path({str(release_validator)!r}).exists():
            if time.monotonic() >= deadline:
                raise RuntimeError("validator barrier timed out")
            time.sleep(0.01)
    return original_errors(self, instance, *args, **kwargs)
Draft202012Validator.iter_errors = errors
"""
    (tmp_path / "sitecustomize.py").write_text(injection)

    images = []
    sources = {}
    for index in range(3):
        image = tmp_path / f"image-{index}.png"
        sources[image] = b"synthetic image bytes\x00" + bytes([index])
        image.write_bytes(sources[image])
        images.append(image)
    target = Path(str(images[0]) + ".desc.txt")
    target.write_bytes(b"old description")
    config = tmp_path / "config.yaml"
    config.write_text(
        f"providers:\n  local:\n    base_url: http://127.0.0.1:{provider.port}/v1\n"
        "models:\n  local-model:\n    provider: local\n    model_id: synthetic-only\n"
        "stages:\n  desc:\n    model: local-model\n    max_concurrent_requests: 3\n"
        "pipeline:\n  backup_retention: retain\n"
    )
    env = dict(
        os.environ,
        HOME=str(tmp_path / "home"),
        NO_PROXY="*",
        no_proxy="*",
        PYTHONPATH=os.pathsep.join((str(tmp_path), str(ROOT / "src"))),
    )
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "image_clarus",
            "process",
            *(str(image) for image in images),
            "--config",
            str(config),
            "--stages=desc",
            "--regenerate",
        ],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    validator_pid = None
    child_pids = []
    try:
        for identity in ("image-0", *sorted(held_images)):
            assert provider.entered.setdefault(identity, threading.Event()).wait(
                WAIT
            ), f"provider request did not arrive for {identity}"
        _wait(marker.exists, process, "real validator did not enter")
        validator_pid, validator_group = map(int, marker.read_text().split())
        assert validator_pid != process.pid
        assert validator_group == validator_pid
        assert validator_group != process.pid
        assert os.getpgid(validator_pid) == validator_group

        # The first response is in real validation while two other provider
        # responses remain outstanding at the actual loopback HTTP boundary.
        with provider.lock:
            assert Counter(provider.requests) == Counter(
                ["image-0", "image-1", "image-2"]
            ), provider.requests
        assert not provider.release["image-1"].is_set()
        assert not provider.release["image-2"].is_set()
        child_pids = [int(line) for line in child_log.read_text().splitlines()]
        assert len(child_pids) == 3, child_pids
        assert len(set(child_pids)) == 3

        for count in (1, 2):
            os.killpg(process.pid, signum)
            _wait(
                lambda count=count: (
                    received.exists()
                    and len(received.read_text().splitlines()) >= count
                ),
                process,
                "CLI did not handle repeated process-group signal",
                timeout=5,
            )
            assert process.poll() is None, "protected write exited before drain"
            os.kill(validator_pid, 0)
            assert not provider.release["image-1"].is_set()
            assert not provider.release["image-2"].is_set()
            assert target.read_bytes() == b"old description"

        release_validator.touch()
        stdout, stderr = process.communicate(timeout=35)
        assert process.returncode == 128 + signum, (stdout, stderr)
        assert received.read_text().splitlines() == [str(signum), str(signum)]
        assert "completed=1" in stdout and "interrupted=2" in stdout, stdout
        assert target.read_bytes() == b"synthetic generated description"
        assert Path(str(target) + ".bak").read_bytes() == b"old description"
        for image in images[1:]:
            assert not Path(str(image) + ".desc.txt").exists()
        assert all(image.read_bytes() == data for image, data in sources.items())
        assert len(provider.requests) == 3, provider.requests
        assert not provider.release["image-1"].is_set()
        assert not provider.release["image-2"].is_set()
        assert not list(tmp_path.glob(".*.image-clarus-*.tmp"))
        assert provider.errors == [], provider.errors
        for pid in (*child_pids, validator_pid):
            _wait_pid_reaped(pid, process)
        validator_pid = None
    finally:
        release_validator.touch()
        for gate in provider.release.values():
            gate.set()
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=10)
        if validator_pid is not None:
            try:
                os.kill(validator_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        provider.close()
