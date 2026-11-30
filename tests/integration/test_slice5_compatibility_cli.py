"""Slice 5 CLI compatibility boundaries using fictional images/providers."""

import json
import os
import subprocess
import sys
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from test_xmp_cli_b5 import METADATA, assert_source, envelope, png
from test_xmp_cli_b5 import rig as _xmp_rig


@pytest.fixture
def rig(tmp_path):
    """Use this module's explicit XMP rig, isolated from same-named fixtures."""
    yield from _xmp_rig._fixture_function(tmp_path)


@pytest.fixture
def real_exiftool():
    import shutil

    executable = shutil.which("exiftool")
    if executable is None:
        pytest.skip("real ExifTool unavailable on PATH")
    return Path(executable)


def _config(path, *, xmp_limit=None, desc_limit=None):
    lines = ["stages:"]
    for stage, value in (("xmp", xmp_limit), ("desc", desc_limit)):
        if value is not None:
            lines.extend((f"  {stage}:", f"    max_concurrent_requests: {value}"))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _cleanup_process_and_server(process, server, server_thread, release):
    """Attempt all cleanup steps and surface every failure."""
    errors = []

    def attempt(action):
        try:
            action()
        except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as exc:
            errors.append(exc)

    attempt(release.set)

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


def test_cli_yaml_and_set_precedence_and_invalid_values(rig, real_exiftool, tmp_path):
    config = _config(tmp_path / "limits.yaml", xmp_limit=0)
    rig.structured.write_text(json.dumps(envelope()), encoding="utf-8")

    # An ordered --set leaf replaces an invalid YAML value before validation.
    out, err = rig.finish(
        rig.start(
            "--stages",
            "xmp",
            "--set",
            "stages.xmp.max_concurrent_requests=3",
            config=config,
            path=os.pathsep.join((str(real_exiftool.parent), "/usr/bin")),
        )
    )
    assert out.startswith("xmp: completed") and err == ""
    assert not rig.requests
    assert_source(rig)

    # The later override is authoritative and is rejected at the real CLI boundary.
    _config(config, xmp_limit=3)
    proc = rig.start(
        "--stages",
        "xmp",
        "--set",
        "stages.xmp.max_concurrent_requests=true",
        config=config,
        path=os.pathsep.join((str(real_exiftool.parent), "/usr/bin")),
    )
    out, err = rig.finish(proc, 2)
    assert out == ""
    assert "stages.xmp.max_concurrent_requests" in err
    assert "expected a positive integer" in err
    assert "true" not in err
    assert_source(rig)


def test_yaml_limit_is_accepted_by_actual_xmp_only_run(rig, real_exiftool, tmp_path):
    config = _config(tmp_path / "xmp-only.yaml", xmp_limit=17)
    rig.structured.write_text(json.dumps(envelope()), encoding="utf-8")

    out, err = rig.finish(
        rig.start(
            "--stages",
            "xmp",
            config=config,
            path=os.pathsep.join((str(real_exiftool.parent), "/usr/bin")),
        )
    )
    assert out.startswith("xmp: completed") and err == ""
    assert rig.xmp.is_file()
    assert rig.structured.read_text(encoding="utf-8") == json.dumps(envelope())
    assert rig.requests == []
    assert_source(rig)


def test_default_and_explicit_one_keep_single_image_cli_behavior(rig):
    for args in ((), ("--set", "stages.desc.max_concurrent_requests=1")):
        proc = rig.start("--stages", "desc", *args)
        out, err = rig.finish(proc)
        assert out.startswith("desc: completed — output=")
        assert out.rstrip().endswith('synthetic.png.desc.txt"')
        assert err == ""
        assert rig.desc.read_text(encoding="utf-8") == "A fictional blue square.\n"
        assert rig.structured.exists() is False
        assert rig.xmp.exists() is False
        assert rig.image.read_bytes() == rig.original
        rig.desc.unlink()
    assert [stage for stage, _ in rig.requests] == ["desc", "desc"]


def test_sequential_mode_ignores_high_valid_limit_for_one_image(rig):
    proc = rig.start(
        "--stages",
        "desc",
        "--no-inter-stage-concurrency",
        "--set",
        "stages.desc.max_concurrent_requests=19",
    )
    out, err = rig.finish(proc)
    assert out.startswith("desc: completed") and err == ""
    assert [stage for stage, _ in rig.requests] == ["desc"]
    assert rig.desc.exists()
    assert not rig.structured.exists() and not rig.xmp.exists()
    assert rig.image.read_bytes() == rig.original


def test_empty_and_dry_run_do_not_require_xmp_runtime_or_write(rig, tmp_path):
    empty = tmp_path / "empty-input"
    empty.mkdir()
    env = os.environ.copy()
    env.update(
        HOME=str(tmp_path / "empty-home"),
        PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"),
        PATH=str(rig.empty_path),
    )
    Path(env["HOME"]).mkdir()

    empty_result = subprocess.run(
        [
            sys.executable,
            "-m",
            "image_clarus",
            "process",
            str(empty),
            "--config",
            str(rig.no_model_cfg),
            "--stages",
            "xmp",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert empty_result.returncode == 0, (empty_result.stdout, empty_result.stderr)
    assert "progress accounted=0/0 (no work)" in empty_result.stdout
    assert empty_result.stderr == ""

    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    proc = rig.start(
        "--stages",
        "xmp",
        "--dry-run",
        "--set",
        "stages.xmp.max_concurrent_requests=23",
        config=rig.no_model_cfg,
        path=rig.empty_path,
    )
    out, err = rig.finish(proc)
    assert "plan complete images=1" in out
    assert "runtime_dependencies=not_checked" in out
    assert err == ""
    assert not rig.requests
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
    assert_source(rig)


@pytest.mark.parametrize(
    "explicit_limit", [False, True], ids=["omitted-default", "explicit-one"]
)
def test_default_single_request_cap_with_multiple_eligible_images(
    tmp_path, explicit_limit
):
    import base64

    images = tmp_path / "eligible"
    images.mkdir()
    originals = {}
    for i, name in enumerate("ab"):
        image = images / f"{name}.png"
        originals[image] = png() + bytes([i])
        image.write_bytes(originals[image])
    requests, active, peak = [], 0, 0
    lock = threading.Lock()
    first, second, release = threading.Event(), threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            nonlocal active, peak
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            raw = base64.b64decode(
                body["messages"][1]["content"][0]["image_url"]["url"].split(",", 1)[1]
            )
            image = "ab"[raw[-1]]
            with lock:
                requests.append(image)
                active += 1
                peak = max(peak, active)
                (first if len(requests) == 1 else second).set()
            if len(requests) == 1:
                release.wait(15)
            payload = json.dumps(
                {
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {
                                "role": "assistant",
                                "content": f"fictional-{image}",
                            },
                        }
                    ]
                }
            ).encode()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except OSError:
                pass
            finally:
                with lock:
                    active -= 1

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = False
    limit_line = "    max_concurrent_requests: 1\n" if explicit_limit else ""
    config = tmp_path / "config.yaml"
    config.write_text(
        f"providers:\n  local:\n    base_url: http://127.0.0.1:{server.server_port}/v1\n"
        "models:\n  vision:\n    provider: local\n    model_id: fictional\n"
        "stages:\n  desc:\n    model: vision\n" + limit_line,
        encoding="utf-8",
    )
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    home = tmp_path / "home"
    home.mkdir()
    env = os.environ.copy()
    env.update(
        HOME=str(home),
        PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"),
        NO_PROXY="*",
        no_proxy="*",
    )
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "image_clarus",
            "process",
            str(images),
            "--config",
            str(config),
            "--stages",
            "desc",
            "--max-work-files",
            "2",
        ],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    stdout = stderr = ""
    try:
        assert first.wait(15), "no eligible request reached the server"
        assert not second.wait(0.4), "request cap exceeded while first request was held"
        with lock:
            assert active == peak == 1
        release.set()
        stdout, stderr = process.communicate(timeout=30)
    finally:
        _cleanup_process_and_server(process, server, server_thread, release)
    assert process.returncode == 0, (stdout, stderr)
    assert not server_thread.is_alive()
    assert Counter(requests) == Counter("ab") and peak == 1
    assert all(
        Path(str(p) + ".desc.txt").read_text() == f"fictional-{p.stem}"
        for p in originals
    )
    assert all(p.read_bytes() == data for p, data in originals.items())


def test_sequential_high_limits_serialize_eligible_images_and_stages(tmp_path):
    images = tmp_path / "sequential"
    images.mkdir()
    originals = {}
    for i, name in enumerate("ab"):
        image = images / f"{name}.png"
        originals[image] = png() + bytes([i])
        image.write_bytes(originals[image])
    requests, active, peak = [], 0, 0
    lock = threading.Lock()
    first, release = threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            nonlocal active, peak
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            stage = "json" if "response_format" in body else "desc"
            with lock:
                requests.append(stage)
                active += 1
                peak = max(peak, active)
                if len(requests) == 1:
                    first.set()
            if len(requests) == 1:
                release.wait(15)
            content = (
                json.dumps(METADATA) if stage == "json" else "fictional description"
            )
            payload = json.dumps(
                {
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": content},
                        }
                    ]
                }
            ).encode()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except OSError:
                pass
            finally:
                with lock:
                    active -= 1

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = False
    config = tmp_path / "sequential.yaml"
    config.write_text(
        f"providers:\n  local:\n    base_url: http://127.0.0.1:{server.server_port}/v1\n"
        "models:\n  vision:\n    provider: local\n    model_id: fictional\n"
        "  text:\n    provider: local\n    model_id: fictional\n"
        "stages:\n  desc:\n    model: vision\n    max_concurrent_requests: 19\n"
        "  json:\n    model: text\n    max_concurrent_requests: 23\n",
        encoding="utf-8",
    )
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    home = tmp_path / "home"
    home.mkdir()
    env = os.environ.copy()
    env.update(
        HOME=str(home),
        PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"),
        NO_PROXY="*",
        no_proxy="*",
    )
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "image_clarus",
            "process",
            str(images),
            "--config",
            str(config),
            "--stages",
            "desc,json",
            "--max-work-files",
            "2",
            "--no-inter-stage-concurrency",
        ],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    stdout = stderr = ""
    try:
        assert first.wait(15), "first sequential request did not arrive"
        time.sleep(0.4)
        with lock:
            assert len(requests) == 1 and active == peak == 1, requests
        release.set()
        stdout, stderr = process.communicate(timeout=45)
    finally:
        _cleanup_process_and_server(process, server, server_thread, release)
    assert process.returncode == 0, (stdout, stderr)
    assert not server_thread.is_alive()
    assert len(requests) == 4 and set(requests) == {"desc", "json"}, requests
    assert peak == 1
    assert all(
        Path(str(p) + ".desc.txt").is_file() and Path(str(p) + ".desc.json").is_file()
        for p in originals
    )
    assert all(p.read_bytes() == data for p, data in originals.items())
