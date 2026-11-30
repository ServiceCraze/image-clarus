"""Repeated request-local failures through one real Slice 5 CLI run.

The provider is a synthetic loopback HTTP server. CLI fault observation is
child-only instrumentation; neither production files nor code are modified.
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
from test_single_image_pipeline import METADATA, ROOT, png

WAIT = 12
FAILED_IMAGES = {"image-0", "image-1"}
IMAGE_IDS = {f"image-{index}" for index in range(4)}


class RepeatedFailureProvider:
    """Loopback provider holding two request-local HTTP failures together."""

    def __init__(self):
        self.lock = threading.Lock()
        self.requests: list[tuple[str, str]] = []
        self.failed_arrivals: set[str] = set()
        self.both_failed_requests_arrived = threading.Event()
        self.release_failures = threading.Event()
        self.completed: list[tuple[str, str]] = []
        self.errors: list[str] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                stage, image = "unknown", "unknown"
                try:
                    body = json.loads(
                        self.rfile.read(int(self.headers["Content-Length"]))
                    )
                    stage = "json" if "response_format" in body else "desc"
                    part = body["messages"][1]["content"][0]
                    if stage == "desc":
                        data_url = part["image_url"]["url"]
                        image = (
                            f"image-{base64.b64decode(data_url.split(',', 1)[1])[-1]}"
                        )
                    else:
                        image = json.loads(part["text"])["description"]
                    with owner.lock:
                        owner.requests.append((stage, image))
                        if stage == "desc" and image in FAILED_IMAGES:
                            owner.failed_arrivals.add(image)
                            if owner.failed_arrivals == FAILED_IMAGES:
                                owner.both_failed_requests_arrived.set()
                    if stage == "desc" and image in FAILED_IMAGES:
                        if not owner.release_failures.wait(WAIT + 5):
                            raise TimeoutError(
                                "failure response barrier was not released"
                            )
                        payload = (
                            b'{"error":{"message":"synthetic request-local failure"}}'
                        )
                        self.send_response(503)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                        return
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
                except (BrokenPipeError, ConnectionResetError):
                    pass
                except (OSError, ValueError, KeyError, IndexError, TimeoutError) as exc:
                    owner.errors.append(repr(exc))
                finally:
                    with owner.lock:
                        owner.completed.append((stage, image))

            def log_message(self, format, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.release_failures.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        assert not self.thread.is_alive(), "loopback provider thread leaked"


def _start_cli(tmp_path: Path, provider: RepeatedFailureProvider, policy: str):
    home = tmp_path / "home"
    home.mkdir()
    config = tmp_path / "config.yaml"
    config.write_text(
        f"providers:\n  local:\n    base_url: http://127.0.0.1:{provider.server.server_port}/v1\n"
        "models:\n  shared:\n    provider: local\n    model_id: fictional-model\n"
        "stages:\n  desc:\n    model: shared\n    max_concurrent_requests: 2\n"
        "  json:\n    model: shared\n    max_concurrent_requests: 2\n"
        f"pipeline:\n  on_stage_failure: {policy}\n"
    )
    trace_path = tmp_path / "terminal-events.jsonl"
    injection_dir = tmp_path / "cli-instrumentation"
    injection_dir.mkdir()
    (injection_dir / "sitecustomize.py").write_text(
        "import json, os\nfrom pathlib import Path\n"
        "from image_clarus.batch_execution import _Emitter\n"
        "_emit = _Emitter.emit\n"
        "def trace(self, kind, **values):\n"
        "    if kind == 'stage_terminal':\n"
        "        with Path(os.environ['CLARUS_C2_TRACE']).open('a', encoding='utf-8') as stream:\n"
        "            stream.write(json.dumps({'kind': kind, **values}, default=str) + '\\n')\n"
        "    return _emit(self, kind, **values)\n"
        "_Emitter.emit = trace\n"
    )

    paths = []
    originals = {}
    for index in range(4):
        image = tmp_path / f"image-{index}.png"
        originals[image] = png() + bytes([index])
        image.write_bytes(originals[image])
        # Persisted descriptions ensure JSON has valid input even after a failed
        # description request under the continue policy.
        Path(str(image) + ".desc.txt").write_text(f"image-{index}", encoding="utf-8")
        paths.append(image)

    env = dict(
        os.environ,
        HOME=str(home),
        PYTHONPATH=os.pathsep.join([str(injection_dir), str(ROOT / "src")]),
        CLARUS_C2_TRACE=str(trace_path),
        NO_PROXY="*",
        no_proxy="*",
    )
    process = subprocess.Popen(
        [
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
        ],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=(os.name == "posix"),
    )
    return process, paths, originals, trace_path


def _terminate(process: subprocess.Popen[str], provider: RepeatedFailureProvider):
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


@pytest.mark.parametrize("policy", ["continue", "stop"])
def test_repeated_request_local_failures_do_not_escalate_policy(tmp_path, policy):
    provider = RepeatedFailureProvider()
    process, paths, originals, trace_path = _start_cli(tmp_path, provider, policy)
    try:
        assert provider.both_failed_requests_arrived.wait(WAIT), (
            "both distinct request-local failures were not simultaneously pending"
        )
        # Both real HTTP requests are held before either 503 is returned.
        with provider.lock:
            assert Counter(provider.requests) == Counter(
                [("desc", "image-0"), ("desc", "image-1")]
            )
        provider.release_failures.set()
        stdout, stderr = process.communicate(timeout=40)
        assert process.returncode == 1, (stdout, stderr)
        assert stderr == "", stderr
        assert "status=failed reason=provider_unavailable" in stdout, stdout
        assert "progress accounted=8/8" in stdout, stdout
        expected_requests = 8 if policy == "continue" else 6
        assert (
            f"requests={expected_requests} first_requests={expected_requests} retries=0"
            in stdout
        ), stdout

        requested = Counter(provider.requests)
        assert requested[("desc", "image-0")] == 1
        assert requested[("desc", "image-1")] == 1
        assert requested[("desc", "image-2")] == 1
        assert requested[("desc", "image-3")] == 1
        if policy == "continue":
            assert all(requested[("json", image)] == 1 for image in IMAGE_IDS)
        else:
            assert requested[("json", "image-0")] == 0
            assert requested[("json", "image-1")] == 0
            assert requested[("json", "image-2")] == 1
            assert requested[("json", "image-3")] == 1

        terminals = [
            json.loads(line)
            for line in trace_path.read_text(encoding="utf-8").splitlines()
        ]
        expected_terminals = {
            (image_index, stage)
            for image_index in range(4)
            for stage in ("desc", "json")
        }
        assert len(terminals) == 8, terminals
        assert Counter((row["image_id"], row["stage"]) for row in terminals) == Counter(
            expected_terminals
        ), terminals
        by_identity = {(row["image_id"], row["stage"]): row for row in terminals}
        for image_index in (0, 1):
            failed = by_identity[(image_index, "desc")]
            assert failed["disposition"] == "failed", failed
            assert failed["error_category"] == "provider_unavailable", failed
            json_terminal = by_identity[(image_index, "json")]
            if policy == "continue":
                assert json_terminal["disposition"] == "completed", json_terminal
            else:
                assert json_terminal["disposition"] == "not_attempted", json_terminal
                assert json_terminal["reason_code"] == "stage_not_run_after_failure", (
                    json_terminal
                )
        for image_index in (2, 3):
            assert by_identity[(image_index, "desc")]["disposition"] == "completed"
            assert by_identity[(image_index, "json")]["disposition"] == "completed"

        assert all(image.read_bytes() == originals[image] for image in paths), (
            "input image bytes changed"
        )
        assert provider.errors == [], provider.errors
        with provider.lock:
            assert Counter(provider.completed) == Counter(provider.requests)
    finally:
        _terminate(process, provider)
