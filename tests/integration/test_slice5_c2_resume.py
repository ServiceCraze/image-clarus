"""C2 concurrent interruption, safe publication, and fresh CLI resume.

All model traffic is synthetic and loopback-only. The signal and publication
barriers run in disposable CLI children; no production files are patched.
"""

import base64
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from test_single_image_pipeline import ROOT, png

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX signals required")


def _response(text):
    return json.dumps(
        {
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": text},
                }
            ]
        }
    ).encode()


def _run_child(tmp_path, image, config, *args, site_dir=None):
    pythonpath = [str(ROOT / "src")]
    if site_dir is not None:
        pythonpath.insert(0, str(site_dir))
    env = dict(
        os.environ,
        HOME=str(tmp_path / "home"),
        PYTHONPATH=os.pathsep.join(pythonpath),
        NO_PROXY="*",
        no_proxy="*",
    )
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "image_clarus",
            "process",
            str(image),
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


def _finish(process, timeout=35):
    return process.communicate(timeout=timeout)


def _stop_process(process):
    if process.poll() is None:
        process.kill()
    process.communicate(timeout=10)


def _close_server(server, thread):
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
    assert not thread.is_alive(), "loopback server did not stop"


def test_sigterm_with_multiple_requests_then_fresh_cli_resumes_only_missing_outputs(
    tmp_path,
):
    images = tmp_path / "images"
    images.mkdir()
    sources = {}
    for name in "abc":
        path = images / f"{name}.png"
        sources[path] = png() + name.encode()
        path.write_bytes(sources[path])

    lock = threading.Lock()
    requested = []
    held_arrivals = set()
    both_held = threading.Event()
    release_held = threading.Event()
    server_errors = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            try:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                encoded = body["messages"][1]["content"][0]["image_url"]["url"]
                raw = base64.b64decode(encoded.split(",", 1)[1])
                name = chr(raw[-1])
                with lock:
                    requested.append(name)
                    if name in {"b", "c"}:
                        held_arrivals.add(name)
                        if held_arrivals == {"b", "c"}:
                            both_held.set()
                if name in {"b", "c"} and not release_held.wait(25):
                    raise TimeoutError("held request release deadline")
                payload = _response(f"Fictional description {name}.")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                # The CLI intentionally cancels held transports on SIGTERM.
                pass
            except (OSError, ValueError, KeyError, IndexError, TimeoutError) as exc:
                server_errors.append(repr(exc))

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    config = tmp_path / "config.yaml"
    config.write_text(
        f"providers:\n  local:\n    base_url: http://127.0.0.1:{server.server_port}/v1\n"
        "models:\n  vision:\n    provider: local\n    model_id: fictional-vision\n"
        "stages:\n  desc:\n    model: vision\n    max_concurrent_requests: 2\n"
    )
    first_artifact = Path(str(images / "a.png") + ".desc.txt")
    held_artifacts = [Path(str(images / f"{name}.png") + ".desc.txt") for name in "bc"]
    process = _run_child(tmp_path, images, config, "--stages", "desc", "--verbose")
    first_output = None
    try:
        deadline = time.monotonic() + 25
        while not first_artifact.exists() and process.poll() is None:
            assert time.monotonic() < deadline, "first image was not published"
            time.sleep(0.01)
        assert first_artifact.exists(), "CLI exited before first publication"
        assert both_held.wait(20), "two other requests were not simultaneously held"
        with lock:
            assert set(requested) == {"a", "b", "c"}, requested
        process.send_signal(signal.SIGTERM)
        first_output = _finish(process, timeout=20)
        assert process.returncode == 128 + signal.SIGTERM, first_output
        assert not release_held.is_set(), (
            "held HTTP responses were released before exit"
        )
        assert first_artifact.read_text() == "Fictional description a."
        assert all(not path.exists() for path in held_artifacts)
        assert all(path.read_bytes() == data for path, data in sources.items())

        release_held.set()
        resumed = subprocess.run(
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
                "--verbose",
            ],
            cwd=tmp_path,
            env=dict(
                os.environ,
                HOME=str(tmp_path / "home"),
                PYTHONPATH=str(ROOT / "src"),
                NO_PROXY="*",
                no_proxy="*",
            ),
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
        assert resumed.returncode == 0, (resumed.stdout, resumed.stderr)
        assert "output_exists" in resumed.stdout
        assert all(
            path.read_text() == f"Fictional description {name}."
            for name, path in zip("bc", held_artifacts)
        )
        assert first_artifact.read_text() == "Fictional description a."
        assert all(path.read_bytes() == data for path, data in sources.items())
        with lock:
            assert requested.count("a") == 1, requested
            assert requested.count("b") == 2 and requested.count("c") == 2, requested
        assert not server_errors, server_errors
    finally:
        release_held.set()
        _stop_process(process)
        _close_server(server, server_thread)


def test_signal_before_json_publication_preserves_artifact_and_state_then_resume(
    tmp_path,
):
    repo = tmp_path / "repository"
    repo.mkdir()
    init = subprocess.run(
        [sys.executable, "-m", "image_clarus", "init"],
        cwd=repo,
        env=dict(os.environ, PYTHONPATH=str(ROOT / "src")),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert init.returncode == 0, (init.stdout, init.stderr)
    state = repo / ".image-clarus"
    database = state / "state.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO known_categories(path) VALUES (?)", ("existing/kept",)
        )

    images = tmp_path / "images"
    images.mkdir()
    image = images / "fictional.png"
    source = png() + b"z"
    image.write_bytes(source)
    artifact = Path(str(image) + ".desc.json")
    from test_xmp_cli_b5 import envelope

    prior_payload = envelope()
    prior_payload["metadata"] = dict(prior_payload["metadata"], title="Prior title")
    prior_bytes = json.dumps(prior_payload).encode()
    backup_payload = envelope()
    backup_payload["metadata"] = dict(backup_payload["metadata"], title="Backup title")
    backup_bytes = json.dumps(backup_payload).encode()
    artifact.write_bytes(prior_bytes)
    backup = Path(str(artifact) + ".bak")
    backup.write_bytes(backup_bytes)
    Path(str(image) + ".desc.txt").write_text("Fictional persisted description.\n")

    response = {
        "subjects": ["square"],
        "objects": [],
        "actions": [],
        "setting": {"type": "", "context": ""},
        "visual_characteristics": {
            "colors": ["blue"],
            "composition": "centered",
            "lighting": "",
            "visual_style": "",
        },
        "keywords": ["fictional"],
        "title": "Blue square",
        "caption": "Synthetic category example.",
        "tag_candidates": [["synthetic", "fresh"]],
    }
    requests = []
    server_errors = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            try:
                self.rfile.read(int(self.headers["Content-Length"]))
                requests.append(True)
                payload = _response(json.dumps(response))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except (OSError, ValueError) as exc:
                server_errors.append(repr(exc))

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    config = tmp_path / "config.yaml"
    config.write_text(
        f"providers:\n  local:\n    base_url: http://127.0.0.1:{server.server_port}/v1\n"
        "models:\n  text:\n    provider: local\n    model_id: fictional-text\n"
        "stages:\n  json:\n    model: text\n    max_concurrent_requests: 2\n"
        "pipeline:\n  backup_retention: retain\n"
    )
    entered = tmp_path / "publication-entered"
    release = tmp_path / "publication-release"
    gate_closed = tmp_path / "publication-gate-closed"
    site_dir = tmp_path / "injection"
    site_dir.mkdir()
    (site_dir / "sitecustomize.py").write_text(
        "import time\nfrom pathlib import Path\n"
        f"Path({str(tmp_path / 'site-loaded')!r}).touch()\n"
        "from image_clarus.batch_execution import GatedArtifacts\n"
        "from image_clarus.batch_execution import _ConcurrentCoordinator\n"
        "close_dispatch = _ConcurrentCoordinator._close_dispatch\n"
        "def observe_closed(self, cause):\n"
        "    close_dispatch(self, cause)\n"
        f"    if cause in ('signal', 'interrupted'): Path({str(gate_closed)!r}).touch()\n"
        "_ConcurrentCoordinator._close_dispatch = observe_closed\n"
        "original = GatedArtifacts.write\n"
        "def hold_before_admission(self, *args, **kwargs):\n"
        f"    Path({str(entered)!r}).touch()\n"
        "    deadline = time.monotonic() + 20\n"
        f"    while not Path({str(release)!r}).exists():\n"
        "        if time.monotonic() >= deadline: raise TimeoutError('publication barrier timeout')\n"
        "        time.sleep(0.01)\n"
        "    return original(self, *args, **kwargs)\n"
        "GatedArtifacts.write = hold_before_admission\n"
    )
    process = _run_child(
        tmp_path,
        images,
        config,
        "--stages",
        "json",
        "--state-dir",
        str(state),
        "--regenerate",
        site_dir=site_dir,
    )
    try:
        deadline = time.monotonic() + 25
        while not entered.exists() and process.poll() is None:
            assert time.monotonic() < deadline, (
                "provider result did not reach publication boundary"
            )
            time.sleep(0.01)
        if not entered.exists():
            stdout, stderr = process.communicate(timeout=5)
            pytest.fail(
                f"CLI exited before the publication boundary: {process.returncode}; "
                f"stdout={stdout!r}; stderr={stderr!r}; requests={requests!r}; "
                f"site_loaded={(tmp_path / 'site-loaded').exists()}"
            )
        assert len(requests) == 1
        process.send_signal(signal.SIGTERM)
        deadline = time.monotonic() + 10
        while not gate_closed.exists() and process.poll() is None:
            assert time.monotonic() < deadline, (
                "CLI did not close publication gate after SIGTERM"
            )
            time.sleep(0.01)
        assert gate_closed.exists(), (
            "CLI exited before observing closed publication gate"
        )
        release.touch()
        stdout, stderr = _finish(process, timeout=20)
        assert process.returncode == 128 + signal.SIGTERM, (stdout, stderr)
        assert artifact.read_bytes() == prior_bytes
        assert backup.read_bytes() == backup_bytes
        assert image.read_bytes() == source
        with sqlite3.connect(database, timeout=3) as connection:
            assert connection.execute(
                "SELECT path FROM known_categories ORDER BY path"
            ).fetchall() == [("existing/kept",)]

        resumed = subprocess.run(
            [
                sys.executable,
                "-m",
                "image_clarus",
                "process",
                str(images),
                "--config",
                str(config),
                "--stages",
                "json",
                "--state-dir",
                str(state),
                "--regenerate",
            ],
            cwd=tmp_path,
            env=dict(
                os.environ,
                HOME=str(tmp_path / "home"),
                PYTHONPATH=str(ROOT / "src"),
                NO_PROXY="*",
                no_proxy="*",
            ),
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
        assert resumed.returncode == 0, (resumed.stdout, resumed.stderr)
        payload = json.loads(artifact.read_bytes())
        assert payload["metadata"] == response
        assert backup.read_bytes() == prior_bytes
        with sqlite3.connect(database, timeout=3) as connection:
            categories = connection.execute(
                "SELECT path FROM known_categories ORDER BY path"
            ).fetchall()
        assert categories == [("existing/kept",), ("synthetic/fresh",)]
        assert image.read_bytes() == source
        assert len(requests) == 2
        assert not server_errors, server_errors
    finally:
        release.touch()
        _stop_process(process)
        _close_server(server, server_thread)


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_repeated_real_signals_drain_admitted_json_write_without_accumulating(
    tmp_path, signum
):
    """A write admitted before stop finishes once; optional state work does not."""
    repo = tmp_path / "repository"
    repo.mkdir()
    init = subprocess.run(
        [sys.executable, "-m", "image_clarus", "init"],
        cwd=repo,
        env=dict(os.environ, PYTHONPATH=str(ROOT / "src")),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert init.returncode == 0, (init.stdout, init.stderr)
    state = repo / ".image-clarus"
    database = state / "state.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO known_categories(path) VALUES (?)", ("existing/kept",)
        )

    images = tmp_path / "images"
    images.mkdir()
    image_paths = [images / "a.png", images / "b.png"]
    sources = {}
    for index, image in enumerate(image_paths):
        sources[image] = png() + bytes([ord("q") + index])
        image.write_bytes(sources[image])
        Path(str(image) + ".desc.txt").write_text(f"Synthetic description {index}.\n")
    artifact = Path(str(image_paths[0]) + ".desc.json")
    from test_xmp_cli_b5 import envelope

    prior = envelope()
    prior["metadata"] = dict(prior["metadata"], title="Prior title")
    prior_bytes = json.dumps(prior).encode()
    artifact.write_bytes(prior_bytes)
    backup = Path(str(artifact) + ".bak")
    backup_bytes = b"prior backup sentinel"
    backup.write_bytes(backup_bytes)

    generated = {
        "subjects": ["square"],
        "objects": [],
        "actions": [],
        "setting": {"type": "", "context": ""},
        "visual_characteristics": {
            "colors": ["blue"],
            "composition": "centered",
            "lighting": "",
            "visual_style": "",
        },
        "keywords": ["fictional"],
        "title": "New square",
        "caption": "Synthetic category example.",
        "tag_candidates": [["synthetic", "must-not-accumulate"]],
    }
    requests = []
    request_lock = threading.Lock()
    second_request_entered = threading.Event()
    release_second_request = threading.Event()
    server_errors = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            try:
                self.rfile.read(int(self.headers["Content-Length"]))
                with request_lock:
                    requests.append(True)
                    ordinal = len(requests)
                if ordinal == 2:
                    second_request_entered.set()
                    if not release_second_request.wait(25):
                        raise TimeoutError("second request was not released")
                payload = _response(json.dumps(generated))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except (OSError, ValueError) as exc:
                server_errors.append(repr(exc))

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    config = tmp_path / "config.yaml"
    config.write_text(
        f"providers:\n  local:\n    base_url: http://127.0.0.1:{server.server_port}/v1\n"
        "models:\n  text:\n    provider: local\n    model_id: fictional-text\n"
        "stages:\n  json:\n    model: text\n    max_concurrent_requests: 2\n"
        "pipeline:\n  backup_retention: retain\n"
    )
    entered = tmp_path / "admitted-write-entered"
    release = tmp_path / "admitted-write-release"
    observed_signals = tmp_path / "observed-signals"
    site_dir = tmp_path / "injection"
    site_dir.mkdir()
    (site_dir / "sitecustomize.py").write_text(
        "import time\nfrom pathlib import Path\n"
        "from image_clarus.pipeline import StopToken\n"
        "request_stop = StopToken.request\n"
        "def observe_signal(self, signum):\n"
        "    with open("
        + repr(str(observed_signals))
        + ", 'a') as stream: stream.write(str(signum) + '\\n')\n"
        "    return request_stop(self, signum)\n"
        "StopToken.request = observe_signal\n"
        "from image_clarus.artifacts import ArtifactService\n"
        "original = ArtifactService._point\n"
        "def hold_at_replace(self, name):\n"
        "    if name == 'destination_replace':\n"
        f"        Path({str(entered)!r}).touch()\n"
        "        deadline = time.monotonic() + 20\n"
        f"        while not Path({str(release)!r}).exists():\n"
        "            if time.monotonic() >= deadline: raise TimeoutError('write barrier timeout')\n"
        "            time.sleep(0.01)\n"
        "    return original(self, name)\n"
        "ArtifactService._point = hold_at_replace\n"
    )
    process = _run_child(
        tmp_path,
        images,
        config,
        "--stages",
        "json",
        "--state-dir",
        str(state),
        "--regenerate",
        "--verbose",
        site_dir=site_dir,
    )
    try:
        deadline = time.monotonic() + 25
        while not entered.exists() and process.poll() is None:
            assert time.monotonic() < deadline, "JSON did not enter admitted write"
            time.sleep(0.01)
        assert entered.exists(), "CLI exited before admitted write boundary"
        assert second_request_entered.wait(15), (
            "second provider request was not pending"
        )
        with request_lock:
            assert len(requests) == 2
        assert artifact.read_bytes() == prior_bytes
        process.send_signal(signum)
        time.sleep(0.05)
        assert process.poll() is None, "first signal abandoned the admitted write"
        process.send_signal(signum)
        time.sleep(0.05)
        assert process.poll() is None, "repeated signal abandoned the admitted write"
        deadline = time.monotonic() + 5
        while (
            not observed_signals.exists()
            or len(observed_signals.read_text().splitlines()) < 2
        ) and process.poll() is None:
            assert time.monotonic() < deadline, "CLI did not observe both real signals"
            time.sleep(0.01)
        assert observed_signals.exists(), "CLI did not record signal-handler activity"
        assert observed_signals.read_text().splitlines() == [str(signum), str(signum)]
        assert artifact.read_bytes() == prior_bytes

        release.touch()
        stdout, stderr = _finish(process, timeout=20)
        assert process.returncode == 128 + signum, (stdout, stderr)
        assert not release_second_request.is_set(), (
            "held response was released before CLI exit"
        )
        assert "status=completed" in stdout, stdout
        assert "completed=1" in stdout and "interrupted=1" in stdout, stdout
        assert artifact.read_bytes() != prior_bytes
        assert json.loads(artifact.read_bytes())["metadata"] == generated
        assert backup.read_bytes() == prior_bytes
        remaining_artifacts = [
            Path(str(path) + ".desc.json") for path in image_paths[1:]
        ]
        assert all(not path.exists() for path in remaining_artifacts)
        assert all(path.read_bytes() == data for path, data in sources.items())
        assert len(requests) == 2
        with sqlite3.connect(database, timeout=3) as connection:
            categories = connection.execute(
                "SELECT path FROM known_categories ORDER BY path"
            ).fetchall()
        assert categories == [("existing/kept",)]
        assert not server_errors, server_errors
    finally:
        release.touch()
        release_second_request.set()
        _stop_process(process)
        _close_server(server, server_thread)


def test_corrupt_optional_state_is_visible_and_does_not_block_real_cli(tmp_path):
    """The real CLI completes JSON promptly while optional state reports failure."""
    images = tmp_path / "images"
    images.mkdir()
    image = images / "fictional.png"
    image.write_bytes(png() + b"s")
    Path(str(image) + ".desc.txt").write_text("Synthetic description.\n")
    state = tmp_path / "broken-state"
    state.mkdir()
    (state / "state.sqlite3").write_bytes(b"not a sqlite database")
    generated = {
        "subjects": [],
        "objects": [],
        "actions": [],
        "setting": {"type": "", "context": ""},
        "visual_characteristics": {
            "colors": [],
            "composition": "",
            "lighting": "",
            "visual_style": "",
        },
        "keywords": ["fictional"],
        "title": "Synthetic",
        "caption": "Synthetic category example.",
        "tag_candidates": [["synthetic", "visible-error"]],
    }
    requests = []
    server_errors = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            try:
                self.rfile.read(int(self.headers["Content-Length"]))
                requests.append(True)
                payload = _response(json.dumps(generated))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except (OSError, ValueError) as exc:
                server_errors.append(repr(exc))

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    config = tmp_path / "config.yaml"
    config.write_text(
        f"providers:\n  local:\n    base_url: http://127.0.0.1:{server.server_port}/v1\n"
        "models:\n  text:\n    provider: local\n    model_id: fictional-text\n"
        "stages:\n  json:\n    model: text\n"
    )
    started = time.monotonic()
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "image_clarus",
                "process",
                str(image),
                "--config",
                str(config),
                "--stages",
                "json",
                "--state-dir",
                str(state),
            ],
            cwd=tmp_path,
            env=dict(
                os.environ,
                HOME=str(tmp_path / "home"),
                PYTHONPATH=str(ROOT / "src"),
                NO_PROXY="*",
                no_proxy="*",
            ),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        elapsed = time.monotonic() - started
        assert result.returncode == 0, (result.stdout, result.stderr)
        assert "json: completed" in result.stdout
        assert "state error" in result.stderr.lower(), result.stderr
        assert "repository unavailable" in result.stderr.lower(), result.stderr
        assert "not a sqlite database" not in result.stderr.lower()
        assert elapsed < 15, f"optional state handling blocked for {elapsed:.2f}s"
        assert len(requests) == 1
        assert (
            json.loads(Path(str(image) + ".desc.json").read_bytes())["metadata"]
            == generated
        )
        assert image.read_bytes() == png() + b"s"
        assert not server_errors, server_errors
    finally:
        _close_server(server, server_thread)
