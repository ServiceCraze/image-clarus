"""Real loopback HTTP provider faults through the production CLI/worker path.

Both failures are produced by HTTP responses/holds from a local server. The CLI
launches the unmodified provider worker; no child replacement is used.
"""

from __future__ import annotations

import base64
import json
import os
import signal
import subprocess
import sys
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from test_single_image_pipeline import METADATA, png

ROOT = Path(__file__).resolve().parents[2]
WAIT = 12


class LoopbackProvider:
    def __init__(self, fault: str):
        self.fault = fault
        self.lock = threading.Lock()
        self.requests: list[tuple[str, str]] = []
        self.target_entered = threading.Event()
        self.peer_entered = threading.Event()
        self.peer_release = threading.Event()
        self.target_release = threading.Event()
        self.errors: list[str] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                stage = "unknown"
                identity = "unknown"
                try:
                    request = json.loads(
                        self.rfile.read(int(self.headers["Content-Length"]))
                    )
                    stage = "json" if "response_format" in request else "desc"
                    part = request["messages"][1]["content"][0]
                    if stage == "desc":
                        image = base64.b64decode(
                            part["image_url"]["url"].split(",", 1)[1]
                        )
                        identity = f"image-{image[-1]}"
                    else:
                        description = json.loads(part["text"])["description"]
                        identity = description.removeprefix("description for ")
                    with owner.lock:
                        owner.requests.append((stage, identity))
                    if stage == "desc" and identity == "image-0":
                        owner.target_entered.set()
                        if owner.fault == "timeout":
                            # The CLI's short per-request timeout must expire while
                            # this genuine HTTP request remains unanswered.
                            owner.target_release.wait(WAIT + 5)
                        elif owner.fault == "invalid-json-response":
                            # Ensure the peer is already a held real HTTP request
                            # before returning the malformed-but-valid JSON body.
                            if not owner.peer_entered.wait(WAIT):
                                raise TimeoutError(
                                    "peer did not reach invalid-response barrier"
                                )
                            body = b'{"choices":[]}'  # valid JSON, invalid envelope
                            self._respond(200, body)
                            return
                    if stage == "desc" and identity == "image-1":
                        owner.peer_entered.set()
                        if not owner.peer_release.wait(WAIT + 5):
                            raise TimeoutError("held peer was not released")
                    if stage == "desc":
                        content = f"description for {identity}"
                    else:
                        content = json.dumps({**METADATA, "title": identity})
                    body = json.dumps(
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
                    self._respond(200, body)
                except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                    with owner.lock:
                        owner.errors.append(type(exc).__name__)
                except (TimeoutError, ValueError, KeyError, IndexError) as exc:
                    with owner.lock:
                        owner.errors.append(f"{type(exc).__name__}: {exc}")

            def _respond(self, status, body):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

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
        self.target_release.set()
        self.peer_release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        assert not self.thread.is_alive(), "loopback HTTP server thread leaked"


def _setup(tmp_path: Path, provider: LoopbackProvider, policy: str, injection=None):
    home = tmp_path / "home"
    home.mkdir()
    config = tmp_path / "config.yaml"
    config.write_text(
        f"providers:\n  local:\n    base_url: http://127.0.0.1:{provider.port}/v1\n"
        # A real HTTPX timeout, made short through ordinary provider config.
        "    timeout_seconds: 0.45\n"
        "models:\n  local-model:\n    provider: local\n    model_id: synthetic-only\n"
        "stages:\n  desc:\n    model: local-model\n    max_concurrent_requests: 2\n"
        "  json:\n    model: local-model\n    max_concurrent_requests: 2\n"
        f"pipeline:\n  on_stage_failure: {policy}\n",
        encoding="utf-8",
    )
    images = []
    for index in range(2):
        image = tmp_path / f"image-{index}.png"
        image.write_bytes(png() + bytes([index]))
        images.append(image)
    seam = tmp_path / "timeout-seam"
    seam.mkdir()
    (seam / "sitecustomize.py").write_text(
        """from image_clarus.batch_execution import ChildProvider
_call = ChildProvider.call
def _bounded_call(self, request):
    payload = request.private_payload
    arguments = payload.get('arguments', {})
    image = arguments.get('image_bytes') if isinstance(arguments, dict) else None
    if image is not None:
        payload['provider']['timeout_seconds'] = 0.45 if image[-1] == 0 else 10
    return _call(self, request)
ChildProvider.call = _bounded_call
"""
        + (injection or ""),
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "HOME": str(home),
        "NO_PROXY": "*",
        "no_proxy": "*",
        "PYTHONPATH": os.pathsep.join([str(seam), str(ROOT / "src")]),
    }
    command = [
        sys.executable,
        "-m",
        "image_clarus",
        "process",
        *map(str, images),
        "--config",
        str(config),
        "--stages",
        "desc,json",
        "--regenerate",
        "--verbose",
    ]
    process = subprocess.Popen(
        command,
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=(os.name == "posix"),
    )
    return process, images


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


@pytest.mark.parametrize("fault", ["timeout", "invalid-json-response"])
@pytest.mark.parametrize("policy", ["continue", "stop", "abort"])
def test_real_http_provider_fault_with_held_peer_obeys_policy(tmp_path, fault, policy):
    provider = LoopbackProvider(fault)
    dispatch_closed = tmp_path / "abort-dispatch-closed"
    injection = None
    if policy == "abort":
        # Child-only acknowledgement after production CLI dispatch closure. Do
        # not release the independent HTTP peer until this transition completes.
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
    process, images = _setup(tmp_path, provider, policy, injection=injection)
    try:
        assert provider.target_entered.wait(WAIT), (
            "target request never reached loopback"
        )
        assert provider.peer_entered.wait(WAIT), (
            "concurrent peer request never reached loopback"
        )
        if fault == "timeout":
            # Keep the independent peer's HTTP response held beyond the genuine
            # short client timeout. This is a bounded configured timeout, not a
            # patched child or a simulated timeout response.
            assert not provider.peer_release.is_set()
            assert not process.poll(), "CLI ended before peer release"
            assert not provider.peer_release.wait(0.7)
        if policy == "abort":
            for _ in range(WAIT * 100):
                if dispatch_closed.exists():
                    break
                threading.Event().wait(0.01)
            assert dispatch_closed.exists(), (
                "abort did not acknowledge CLI dispatch closure before peer release"
            )
        provider.peer_release.set()
        stdout, stderr = process.communicate(timeout=30)
        assert process.returncode == 1, (process.returncode, stdout, stderr)
        assert stderr == "", stderr
        category = "network_timeout" if fault == "timeout" else "provider_unavailable"
        assert f"status=failed reason={category}" in stdout, stdout
        assert "progress accounted=4/4" in stdout, stdout
        expected_requests = {"continue": 3, "stop": 3, "abort": 2}[policy]
        assert (
            f"requests={expected_requests} first_requests={expected_requests} retries=0"
            in stdout
        ), stdout
        seen = Counter(provider.requests)
        assert seen[("desc", "image-0")] == 1
        assert seen[("desc", "image-1")] == 1
        assert seen[("json", "image-0")] == 0
        if policy in {"continue", "stop"}:
            assert seen[("json", "image-1")] == 1
        else:
            assert seen[("json", "image-1")] == 0
            assert "batch_aborted" in stdout or "aborted" in stdout.lower()
        if policy == "continue":
            assert "stage=json status=skipped reason=missing_prerequisite" in stdout
        elif policy == "stop":
            assert (
                "stage=json status=not_attempted reason=stage_not_run_after_failure"
                in stdout
            )
        assert not Path(str(images[0]) + ".desc.json").exists()
        assert "actual stage=desc" in stdout
        assert "actual stage=json" in stdout
        assert all(
            path.read_bytes() == png() + bytes([i]) for i, path in enumerate(images)
        )
        assert not any("TimeoutError:" in error for error in provider.errors), (
            provider.errors
        )
    finally:
        _cleanup(process, provider)
