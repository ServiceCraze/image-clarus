"""C1 admission, correction, and request-budget checks at the real CLI boundary.

All provider traffic is synthetic and loopback-only. Barrier observations are
explicit test instrumentation; stage decisions and publication remain real.
"""

import base64
import json
import os
import subprocess
import sys
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from test_single_image_pipeline import METADATA, ROOT, png


def _run_cli(tmp_path, images, config, *args, plan_barrier=False):
    env = os.environ.copy()
    env.update(
        HOME=str(tmp_path / "home"),
        PYTHONPATH=str(ROOT / "src"),
        NO_PROXY="*",
        no_proxy="*",
    )
    if plan_barrier:
        barrier_dir = tmp_path / "cli-barrier"
        barrier_dir.mkdir()
        (barrier_dir / "sitecustomize.py").write_text(
            "import os, time\n"
            "from pathlib import Path\n"
            "from image_clarus import batch_execution\n"
            "_recover = batch_execution.GatedArtifacts.recover\n"
            "def _hold_confirmation(self, destination, *args, **kwargs):\n"
            "    if Path(destination).name in {'b.png.desc.txt', 'c.png.desc.txt', 'd.png.desc.txt'}:\n"
            "        Path(os.environ['CLARUS_CONFIRM_READY']).touch()\n"
            "        deadline = time.monotonic() + 20\n"
            "        while not Path(os.environ['CLARUS_CONFIRM_RELEASE']).exists():\n"
            "            if time.monotonic() >= deadline: raise TimeoutError('confirmation barrier timeout')\n"
            "            time.sleep(0.01)\n"
            "    return _recover(self, destination, *args, **kwargs)\n"
            "batch_execution.GatedArtifacts.recover = _hold_confirmation\n"
            "_run_concurrent = batch_execution.run_concurrent\n"
            "def _wait_after_plan(*args, **kwargs):\n"
            "    Path(os.environ['CLARUS_PLAN_READY']).touch()\n"
            "    deadline = time.monotonic() + 20\n"
            "    while not Path(os.environ['CLARUS_PLAN_RELEASE']).exists():\n"
            "        if time.monotonic() >= deadline: raise TimeoutError('plan barrier timeout')\n"
            "        time.sleep(0.01)\n"
            "    return _run_concurrent(*args, **kwargs)\n"
            "batch_execution.run_concurrent = _wait_after_plan\n"
        )
        env["PYTHONPATH"] = os.pathsep.join((str(barrier_dir), env["PYTHONPATH"]))
        env["CLARUS_PLAN_READY"] = str(barrier_dir / "ready")
        env["CLARUS_PLAN_RELEASE"] = str(barrier_dir / "release")
        env["CLARUS_CONFIRM_READY"] = str(barrier_dir / "confirm-ready")
        env["CLARUS_CONFIRM_RELEASE"] = str(barrier_dir / "confirm-release")
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "image_clarus",
            "process",
            str(images),
            "--config",
            str(config),
            *args,
        ],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _cleanup_cli(process, server, server_thread, *release_events, release_paths=()):
    """Attempt every release/close action and report all cleanup failures."""
    errors = []

    def attempt(action):
        try:
            action()
        except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as exc:
            errors.append(exc)

    for path in release_paths:
        attempt(path.touch)
    for event in release_events:
        attempt(event.set)

    def terminate_if_running():
        if process.poll() is None:
            process.terminate()

    attempt(terminate_if_running)
    try:
        process.communicate(timeout=3)
    except subprocess.TimeoutExpired:
        attempt(process.kill)
        try:
            process.communicate(timeout=10)
        except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as exc:
            errors.append(exc)
            attempt(lambda: process.wait(timeout=5))
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as exc:
        errors.append(exc)
        attempt(process.kill)
        try:
            process.communicate(timeout=10)
        except (
            OSError,
            RuntimeError,
            subprocess.SubprocessError,
            ValueError,
        ) as cleanup_exc:
            errors.append(cleanup_exc)
            attempt(lambda: process.wait(timeout=5))

    attempt(server.shutdown)
    attempt(server.server_close)
    attempt(lambda: server_thread.join(timeout=5))
    if server_thread.is_alive():
        errors.append(
            RuntimeError("loopback server thread remained alive after cleanup")
        )
    if errors:
        raise ExceptionGroup("CLI integration cleanup failed", errors)


def test_cli_admission_retry_runtime_skip_and_exclusion_at_limit_two(tmp_path):
    images = tmp_path / "images"
    images.mkdir()
    paths = [images / f"{name}.png" for name in "abc"]
    original = {}
    for index, path in enumerate(paths):
        original[path] = png() + bytes([index])
        path.write_bytes(original[path])

    lock = threading.Lock()
    requests = []
    active = Counter()
    peak = Counter()
    both_desc_arrived = threading.Event()
    release_desc = threading.Event()
    errors = []
    attempts = Counter()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            stage = "?"
            image = "?"
            try:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                stage = "json" if "response_format" in body else "desc"
                part = body["messages"][1]["content"][0]
                if stage == "desc":
                    raw = base64.b64decode(part["image_url"]["url"].split(",", 1)[1])
                    image = "abc"[raw[-1]]
                else:
                    payload = json.loads(part["text"])
                    image = payload["description"]
                with lock:
                    requests.append((stage, image, body))
                    active[stage] += 1
                    peak[stage] = max(peak[stage], active[stage])
                    if stage == "desc" and active[stage] == 2:
                        both_desc_arrived.set()
                    if stage == "json":
                        attempts[image] += 1
                if stage == "desc" and not release_desc.wait(15):
                    raise TimeoutError("desc barrier not released")
                if stage == "json" and image == "fictional-a" and attempts[image] == 1:
                    answer = json.dumps(
                        {**METADATA, "subjects": "not-a-list"}
                    )  # Schema failure triggers feedback retry.
                else:
                    answer = (
                        "fictional-" + image
                        if stage == "desc"
                        else json.dumps(METADATA)
                    )
                payload = json.dumps(
                    {
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": "stop",
                                "message": {"role": "assistant", "content": answer},
                            }
                        ]
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except (OSError, ValueError, KeyError, IndexError, TimeoutError) as exc:
                errors.append(repr(exc))
            finally:
                with lock:
                    if active[stage]:
                        active[stage] -= 1

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = False
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    config = tmp_path / "config.yaml"
    config.write_text(
        f"providers:\n  local:\n    base_url: http://127.0.0.1:{server.server_port}/v1\n"
        "models:\n  vision:\n    provider: local\n    model_id: fictional-vision\n"
        "  text:\n    provider: local\n    model_id: fictional-text\n"
        "stages:\n  desc:\n    model: vision\n    max_concurrent_requests: 2\n"
        "  json:\n    model: text\n    max_concurrent_requests: 2\n    validation_retries: 1\n"
        "pipeline:\n  on_stage_failure: continue\n"
    )
    process = _run_cli(
        tmp_path,
        images,
        config,
        "--stages",
        "desc,json",
        "--max-work-files",
        "2",
        "--verbose",
    )
    stdout = stderr = ""
    try:
        assert both_desc_arrived.wait(15), "two admitted desc requests did not overlap"
        # Instrumentation mutation is after the frozen plan and actual request entry.
        Path(str(paths[1]) + ".desc.txt").mkdir()
        release_desc.set()
        stdout, stderr = process.communicate(timeout=40)
    finally:
        _cleanup_cli(process, server, server_thread, release_desc)
    assert not server_thread.is_alive()
    assert process.returncode == 1, (stdout, stderr)
    assert not errors, errors
    assert peak["desc"] == 2 and peak["json"] == 1, (peak, requests)
    assert [stage for stage, _, _ in requests].count("desc") == 2
    assert [stage for stage, _, _ in requests].count("json") == 2, (
        stdout,
        stderr,
        requests,
    )
    assert {image for stage, image, _ in requests if stage == "desc"} == {"a", "b"}
    assert all(
        image == "fictional-a" for stage, image, _ in requests if stage == "json"
    )
    assert attempts["fictional-a"] == 2
    assert "budget_excluded" in stdout
    assert Path(str(paths[0]) + ".desc.txt").read_text() == "fictional-a"
    assert Path(str(paths[0]) + ".desc.json").is_file()
    assert not Path(str(paths[1]) + ".desc.json").exists()
    assert not Path(str(paths[2]) + ".desc.txt").exists()
    assert not Path(str(paths[2]) + ".desc.json").exists()
    assert all(path.read_bytes() == data for path, data in original.items())


def test_cli_concurrent_corrective_inference_exceeds_twice_budget_without_refilling(
    tmp_path,
):
    images = tmp_path / "corrections"
    images.mkdir()
    paths = [images / f"{name}.png" for name in "abcdz"]
    originals = {}
    for index, path in enumerate(paths):
        originals[path] = png() + bytes([index])
        path.write_bytes(originals[path])
    # z has no existing output and is excluded by the work budget; b/c/d have
    # predicted-existing descriptions that become missing after plan freeze.
    for path in paths[1:4]:
        Path(str(path) + ".desc.txt").write_text("synthetic existing description")

    requests = []
    lock = threading.Lock()
    active = 0
    peak = 0
    initial_arrived = threading.Event()
    correction_arrived = threading.Event()
    release_initial = threading.Event()
    two_corrections_arrived = threading.Event()
    release_corrections = threading.Event()
    errors = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            nonlocal active, peak
            try:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                raw = base64.b64decode(
                    body["messages"][1]["content"][0]["image_url"]["url"].split(",", 1)[
                        1
                    ]
                )
                image = "abcdz"[raw[-1]]
                with lock:
                    requests.append(image)
                    active += 1
                    peak = max(peak, active)
                    if image == "a":
                        initial_arrived.set()
                    else:
                        correction_arrived.set()
                        correction_count = sum(item != "a" for item in requests)
                        if correction_count >= 2:
                            two_corrections_arrived.set()
                barrier = release_initial if image == "a" else release_corrections
                if not barrier.wait(15):
                    raise TimeoutError("request barrier not released")
                payload = json.dumps(
                    {
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": "stop",
                                "message": {
                                    "role": "assistant",
                                    "content": "corrected-" + image,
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
            except (OSError, ValueError, KeyError, IndexError, TimeoutError) as exc:
                errors.append(repr(exc))
            finally:
                with lock:
                    if active:
                        active -= 1

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = False
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    config = tmp_path / "correction.yaml"
    config.write_text(
        f"providers:\n  local:\n    base_url: http://127.0.0.1:{server.server_port}/v1\n"
        "models:\n  vision:\n    provider: local\n    model_id: fictional-vision\n"
        "stages:\n  desc:\n    model: vision\n    max_concurrent_requests: 2\n"
    )
    process = _run_cli(
        tmp_path,
        images,
        config,
        "--stages",
        "desc",
        "--max-work-files",
        "1",
        "--verbose",
        plan_barrier=True,
    )
    stdout = stderr = ""
    release_plan = tmp_path / "cli-barrier" / "release"
    confirm_release = tmp_path / "cli-barrier" / "confirm-release"
    try:
        ready = tmp_path / "cli-barrier" / "ready"
        deadline = time.monotonic() + 15
        while not ready.exists() and process.poll() is None:
            assert time.monotonic() < deadline, "CLI did not reach frozen-plan barrier"
            time.sleep(0.01)
        assert ready.exists(), "CLI exited before frozen-plan barrier"
        # The plan is frozen; actor dispatch is paused at its bypass confirmation.
        release_plan.touch()
        assert initial_arrived.wait(15), "initial admitted request did not arrive"
        confirm_ready = tmp_path / "cli-barrier" / "confirm-ready"
        deadline = time.monotonic() + 15
        while not confirm_ready.exists() and process.poll() is None:
            assert time.monotonic() < deadline, (
                "bypass confirmation did not reach barrier"
            )
            time.sleep(0.01)
        assert confirm_ready.exists(), "CLI exited before bypass confirmation barrier"
        # A real request is held while post-plan sidecars change. The actual
        # stage's recovery/inspection resumes only after those changes.
        for path in paths[1:4]:
            Path(str(path) + ".desc.txt").unlink()
        confirm_release.touch()
        assert correction_arrived.wait(15), "first corrective request did not arrive"
        release_initial.set()
        corrections_overlapped = two_corrections_arrived.wait(15)
        if not corrections_overlapped:
            release_corrections.set()
            stdout, stderr = process.communicate(timeout=45)
        assert corrections_overlapped, (
            "two corrective requests did not overlap in concurrent mode",
            requests,
            stdout,
            stderr,
        )
        with lock:
            assert active == 2 and peak >= 2, (active, peak, requests)
            assert set(requests) >= {"a", "b", "c"}, requests
        release_corrections.set()
        stdout, stderr = process.communicate(timeout=45)
    finally:
        _cleanup_cli(
            process,
            server,
            server_thread,
            release_initial,
            release_corrections,
            release_paths=(release_plan, confirm_release),
        )
    assert not server_thread.is_alive()
    assert process.returncode == 0, (stdout, stderr)
    assert not errors, errors
    assert len(requests) == 4 and Counter(requests) == Counter("abcd"), requests
    assert peak == 2, peak
    assert "admitted=1" in stdout and "corrective_images=3" in stdout
    assert "excluded=1" in stdout
    assert not Path(str(paths[4]) + ".desc.txt").exists()
    assert all(
        Path(str(path) + ".desc.txt").read_text() == "corrected-" + path.stem
        for path in paths[:4]
    )
    assert all(path.read_bytes() == data for path, data in originals.items())
