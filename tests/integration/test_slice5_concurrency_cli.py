"""C1 real-CLI concurrency probes against a synthetic loopback provider.

The actor trace is explicitly labeled subprocess instrumentation; HTTP request
arrival/completion and artifact checks remain observations at real boundaries.
"""

from __future__ import annotations

import base64
import hashlib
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
from test_single_image_pipeline import METADATA, png

ROOT = Path(__file__).resolve().parents[2]
WAIT = 10


class Loopback:
    def __init__(self):
        self.lock = threading.Lock()
        self.events = []
        self.active = Counter()
        self.peak = Counter()
        self.holds = set()
        self.arrived = {}
        self.release = {}
        self.errors = []
        self.capacity_reached = {}
        self.capacity_target = {}
        self.request_counts = Counter()
        self.requests = []
        self.retry_first_json = False
        self.response_barriers = {}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(inner):
                stage, image = "?", "?"
                try:
                    request = json.loads(
                        inner.rfile.read(int(inner.headers["Content-Length"]))
                    )
                    stage = "json" if "response_format" in request else "desc"
                    content = request["messages"][1]["content"][0]
                    if stage == "desc":
                        raw = base64.b64decode(
                            content["image_url"]["url"].split(",", 1)[1]
                        )
                        image = f"img-{raw[-1]}"
                    else:
                        prompt = json.loads(content["text"])
                        image = prompt["description"]
                    with self.lock:
                        self.active[stage] += 1
                        self.request_counts[(stage, image)] += 1
                        attempt = self.request_counts[(stage, image)]
                        self.requests.append((stage, image, attempt, request))
                        self.peak[stage] = max(self.peak[stage], self.active[stage])
                        self.events.append(("enter", stage, image, attempt))
                        if self.active[stage] >= self.capacity_target.get(stage, 10**9):
                            self.capacity_reached.setdefault(
                                stage, threading.Event()
                            ).set()
                    self.arrived.setdefault((stage, image), threading.Event()).set()
                    if (stage, image) in self.holds and not self.release.setdefault(
                        (stage, image), threading.Event()
                    ).wait(WAIT + 8):
                        raise TimeoutError(f"held request timed out: {stage}/{image}")
                    barrier = self.response_barriers.get((stage, image, attempt))
                    if barrier is not None and not barrier.wait(WAIT + 8):
                        raise TimeoutError(
                            f"response barrier timed out: {stage}/{image}/{attempt}"
                        )
                    if (
                        stage == "json"
                        and self.retry_first_json
                        and image == "img-0"
                        and attempt == 1
                    ):
                        text = json.dumps(
                            {**METADATA, "subjects": "invalid-on-first-attempt"}
                        )
                    else:
                        text = (
                            json.dumps({**METADATA, "title": image})
                            if stage == "json"
                            else f"description-{image}"
                        )
                    payload = json.dumps(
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
                    inner.send_response(200)
                    inner.send_header("Content-Type", "application/json")
                    inner.send_header("Content-Length", str(len(payload)))
                    inner.end_headers()
                    inner.wfile.write(payload)
                    with self.lock:
                        self.events.append(("exit", stage, image))
                except (
                    BrokenPipeError,
                    ConnectionResetError,
                    OSError,
                    ValueError,
                    KeyError,
                    IndexError,
                    TimeoutError,
                ) as exc:
                    self.errors.append(repr(exc))
                finally:
                    with self.lock:
                        if self.active[stage]:
                            self.active[stage] -= 1

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        errors = []

        def attempt(action):
            try:
                action()
            except (
                OSError,
                RuntimeError,
                subprocess.SubprocessError,
                ValueError,
            ) as exc:
                errors.append(exc)

        for event in self.release.values():
            attempt(event.set)
        attempt(self.server.shutdown)
        attempt(self.server.server_close)
        attempt(lambda: self.thread.join(timeout=5))
        if self.thread.is_alive():
            errors.append(
                RuntimeError("loopback server thread remained alive after cleanup")
            )
        if errors:
            raise ExceptionGroup("loopback server cleanup failed", errors)


def _actor_probe(directory: Path):
    """Instrument actor turns/capacity refusal in the child (not production)."""
    directory.mkdir()
    (directory / "sitecustomize.py").write_text(
        """import json, os, threading
from itertools import count
from pathlib import Path
import image_clarus.batch_execution as be
from image_clarus.stage_protocol import Publish
p = Path(os.environ['CLARUS_ACTOR_TRACE'])
lock = threading.RLock()
active = {}
local = threading.local()
def record(row):
    with lock:
        with p.open('a', encoding='utf-8') as f:
            f.write(json.dumps(row)+'\\n')
def actor():
    return threading.current_thread().name + ':' + str(threading.get_ident())
def turn(self, index):
    name = self.stage_names[index]
    ident = actor()
    lane = self._lanes[index]
    if self.stages[index].uses_llm and not self._request_ledger.has_capacity(name) and (lane.deferred_work or lane.request_ready):
        eligible = sorted({self.plan.rows[key[0]][0] for key in (*lane.deferred_work, *lane.request_ready)})
        record({'kind':'capacity_block','stage':name,'actor':ident,'eligible':eligible,'limit':self._request_ledger.limits[name]})
    with lock:
        active[name] = active.get(name, 0) + 1
        assert active[name] == 1, 'overlapping stage actor turns'
        record({'kind':'turn','stage':name,'actor':ident})
    try:
        return original(self, index)
    finally:
        with lock:
            active[name] -= 1
original = be._ConcurrentCoordinator._actor_turn
be._ConcurrentCoordinator._actor_turn = turn
original_reserve = be._RequestLedger.reserve
def reserve(self, key, request):
    stage = request.request_id[1]
    occupied_before = self.occupied[stage]
    pending = original_reserve(self, key, request)
    if request.request_id[2] > 0:
        record({'kind':'retry_capacity_decision','stage':stage,'image':request.request_id[0],'limit':self.limits[stage],'occupied_before':occupied_before,'admitted':pending is not None})
    return pending
be._RequestLedger.reserve = reserve

def actor_step(self, index, key, step):
    name = self.stage_names[index]
    ident = actor()
    image = self.plan.rows[key[0]][0]
    record({'kind':'stage_work_start','stage':name,'image':image,'actor':ident})
    publication = isinstance(step, Publish)
    if publication:
        record({'kind':'publish_start','stage':name,'image':image,'publication_id':step.publication_id,'actor':ident})
    try:
        return original_step(self, index, key, step)
    finally:
        if publication:
            record({'kind':'publish_end','stage':name,'image':image,'publication_id':step.publication_id,'actor':ident})
        record({'kind':'stage_work_end','stage':name,'image':image,'actor':ident})
original_step = be._ConcurrentCoordinator._actor_step
be._ConcurrentCoordinator._actor_step = actor_step

interval_ids = count()
def interval(kind, stage, image, callback):
    ident = actor()
    interval_id = next(interval_ids)
    record({'kind':'semantic_start','boundary':kind,'interval_id':interval_id,'stage':stage,'image':str(image),'actor':ident})
    try:
        return callback()
    finally:
        record({'kind':'semantic_end','boundary':kind,'interval_id':interval_id,'stage':stage,'image':str(image),'actor':ident})

original_functions = be._stage_functions
def stage_functions(plan):
    resolved = original_functions(plan)
    wrapped = []
    for stage, inspect_stage, execute_stage in resolved:
        module_name = inspect_stage.__module__.rsplit('.', 1)[-1]
        name = {'description': 'desc', 'structure': 'json'}.get(module_name, module_name)
        def inspect(image, *args, _inspect=inspect_stage, _name=name, **kwargs):
            result = interval('inspection', _name, image, lambda: _inspect(image, *args, **kwargs))
            if probe_image is not None and Path(image).name == probe_image and _name == 'json':
                probe_forwarded.set()
            return result
        wrapped.append((stage, inspect, execute_stage))
    return tuple(wrapped)
be._stage_functions = stage_functions

# Deterministic diagnostic mode: park a desc ingress wrapper only after its
# real terminal decision has forwarded this persisted image to json.
probe_image = os.environ.get('CLARUS_HANDOFF_PROBE_IMAGE')
probe_forwarded = threading.Event()
original_ingress = be._ConcurrentCoordinator._actor_ingress
def ingress(self, index, image_id):
    name = self.stage_names[index]
    image = self.plan.rows[image_id][0]
    ident = actor()
    probe = probe_image is not None and Path(image).name == probe_image
    wrapper_id = next(interval_ids)
    if probe:
        record({'kind':'wrapper_start','interval_id':wrapper_id,'stage':name,'image':str(image),'actor':ident})
    try:
        result = original_ingress(self, index, image_id)
        if probe and name == 'desc':
            if not probe_forwarded.wait(5):
                raise TimeoutError('downstream inspection did not reach handoff probe')
        return result
    finally:
        if probe:
            record({'kind':'wrapper_end','interval_id':wrapper_id,'stage':name,'image':str(image),'actor':ident})
be._ConcurrentCoordinator._actor_ingress = ingress

from image_clarus.stage_protocol import StageDriver
original_invoke = StageDriver._invoke_stage
def invoke_stage(self, context, result):
    image = getattr(context, 'image', None)
    output = str(getattr(context, 'output', ''))
    stage = 'desc' if output.endswith('.desc.txt') else 'json' if output.endswith('.desc.json') else 'unknown'
    if image is None:
        return original_invoke(self, context, result)
    return interval('continuation', stage, image, lambda: original_invoke(self, context, result))
StageDriver._invoke_stage = invoke_stage

original_publication = be.perform_publication
def publication(step, services):
    context = step.continuation
    image = getattr(context, 'image', None)
    stage = getattr(context, 'stage', None) or getattr(context, 'stage_name', None)
    if image is None:
        output = getattr(context, 'output', None)
        image = str(output).removesuffix('.desc.txt').removesuffix('.desc.json') if output else 'unknown'
    if stage is None:
        stage = 'desc' if str(getattr(context, 'output', '')).endswith('.desc.txt') else 'json'
    return interval('publication', stage, image, lambda: original_publication(step, services))
be.perform_publication = publication
"""
    )
    return directory / "actor.jsonl"


class CliCase:
    def __init__(self, root: Path):
        self.root = root
        self.server = Loopback()
        self.home = root / "home"
        self.home.mkdir()
        self.probe_dir = root / "probe"
        self.trace = _actor_probe(self.probe_dir)
        self.env = os.environ.copy()
        existing = self.env.get("PYTHONPATH", "")
        self.env.update(
            HOME=str(self.home),
            PYTHONPATH=os.pathsep.join(
                filter(None, [str(self.probe_dir), str(ROOT / "src"), existing])
            ),
            CLARUS_ACTOR_TRACE=str(self.trace),
            NO_PROXY="*",
            no_proxy="*",
        )
        self.config = root / "config.yaml"
        self.processes = []

    def configure(self, limits):
        models = (
            "models:\n  shared:\n    provider: local\n    model_id: fictional-shared\n"
        )
        stages = "stages:\n" + "".join(
            f"  {stage}: {{model: shared, max_concurrent_requests: {limit}}}\n"
            for stage, limit in limits.items()
        )
        self.config.write_text(
            f"providers:\n  local:\n    base_url: http://127.0.0.1:{self.server.server.server_port}/v1\n"
            + models
            + stages
        )

    def image(self, index, *, persisted=False):
        path = self.root / f"image-{index}.png"
        path.write_bytes(png() + bytes([index]))
        if persisted:
            Path(str(path) + ".desc.txt").write_text(f"img-{index}")
        return path

    def start(self, images, stages):
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "image_clarus",
                "process",
                *map(str, images),
                "--config",
                str(self.config),
                "--stages",
                ",".join(stages),
            ],
            cwd=self.root,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=(os.name == "posix"),
        )
        self.processes.append(process)
        return process

    def close(self):
        errors = []

        def attempt(action):
            try:
                return action()
            except (
                OSError,
                RuntimeError,
                subprocess.SubprocessError,
                ValueError,
            ) as exc:
                errors.append(exc)
                return None

        for event in self.server.release.values():
            attempt(event.set)

        for process in self.processes:
            running = attempt(lambda process=process: process.poll() is None)
            if running is not False:
                if os.name == "posix":
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    except (
                        OSError,
                        RuntimeError,
                        subprocess.SubprocessError,
                        ValueError,
                    ) as exc:
                        errors.append(exc)
                else:
                    attempt(process.kill)
            try:
                process.communicate(timeout=10)
            except subprocess.TimeoutExpired as exc:
                errors.append(exc)
                if os.name == "posix":
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    except (
                        OSError,
                        RuntimeError,
                        subprocess.SubprocessError,
                        ValueError,
                    ) as cleanup_exc:
                        errors.append(cleanup_exc)
                elif attempt(lambda process=process: process.poll() is None):
                    attempt(process.kill)
                attempt(lambda process=process: process.wait(timeout=5))
                attempt(lambda process=process: process.communicate(timeout=5))
            except (
                OSError,
                RuntimeError,
                subprocess.SubprocessError,
                ValueError,
            ) as exc:
                errors.append(exc)
                if os.name == "posix":
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    except (
                        OSError,
                        RuntimeError,
                        subprocess.SubprocessError,
                        ValueError,
                    ) as cleanup_exc:
                        errors.append(cleanup_exc)
                else:
                    attempt(process.kill)
                attempt(lambda process=process: process.wait(timeout=5))
                attempt(lambda process=process: process.communicate(timeout=5))

        attempt(self.server.close)
        if errors:
            raise ExceptionGroup("CLI case cleanup failed", errors)


def test_case_cleanup_closes_server_if_child_communicate_raises(tmp_path, monkeypatch):
    case = CliCase(tmp_path)
    closed = False

    class BrokenChild:
        pid = 987654321
        waited = False

        def poll(self):
            return None

        def communicate(self, timeout):
            raise RuntimeError("synthetic communicate failure")

        def wait(self, timeout):
            self.waited = True
            return -signal.SIGKILL

    child = BrokenChild()
    case.processes.append(child)
    monkeypatch.setattr(os, "killpg", lambda *_args: None)
    close_server = case.server.close

    def close_server_and_mark():
        nonlocal closed
        closed = True
        close_server()

    monkeypatch.setattr(case.server, "close", close_server_and_mark)
    with pytest.raises(
        ExceptionGroup, match="CLI case cleanup failed"
    ) as cleanup_error:
        case.close()
    assert any(
        isinstance(error, RuntimeError)
        and str(error) == "synthetic communicate failure"
        for error in cleanup_error.value.exceptions
    )
    assert child.waited
    assert closed


def _artifact(image, stage):
    path = Path(str(image) + (".desc.txt" if stage == "desc" else ".desc.json"))
    return path.read_text(encoding="utf-8")


def _wait_artifact(image, stage, expected):
    path = Path(str(image) + (".desc.txt" if stage == "desc" else ".desc.json"))
    deadline = time.monotonic() + WAIT
    while time.monotonic() < deadline:
        if path.is_file():
            value = path.read_text(encoding="utf-8")
            if expected in value:
                return value
        time.sleep(0.02)
    raise AssertionError(f"artifact did not publish before deadline: {path}")


def _finish(case, process):
    stdout, stderr = process.communicate(timeout=30)
    assert process.returncode == 0, (
        process.returncode,
        stdout,
        stderr,
        case.server.events,
        case.server.errors,
    )
    assert not case.server.errors, case.server.errors
    return stdout, stderr


def _assert_actor_serialization(case, stage):
    trace = [json.loads(line) for line in case.trace.read_text().splitlines()]
    actor_ids = {
        row["actor"]
        for row in trace
        if row.get("stage") == stage
        and row["kind"] in {"turn", "stage_work_start", "publish_start"}
    }
    assert len(actor_ids) == 1, (stage, actor_ids, trace)
    work = [
        row
        for row in trace
        if row.get("stage") == stage and row["kind"].startswith("stage_work_")
    ]
    starts = [row for row in work if row["kind"] == "stage_work_start"]
    ends = [row for row in work if row["kind"] == "stage_work_end"]
    assert len(starts) == len(ends) > 0, trace
    active = []
    maximum_depth = 0
    for row in work:
        identity = (row["actor"], row["image"])
        if row["kind"] == "stage_work_start":
            # Driver resume may synchronously re-enter for the same continuation;
            # different images or actors must never overlap in stage logic.
            assert not active or active[-1] == identity, (active, row, trace)
            active.append(identity)
            maximum_depth = max(maximum_depth, len(active))
            assert maximum_depth <= 2, (maximum_depth, work)
        else:
            assert active and active[-1] == identity, (active, row, trace)
            active.pop()
    assert not active, (active, trace)
    publications = [
        row
        for row in trace
        if row.get("stage") == stage and row["kind"].startswith("publish_")
    ]
    starts = [row for row in publications if row["kind"] == "publish_start"]
    ends = [row for row in publications if row["kind"] == "publish_end"]
    assert len(starts) == len(ends) > 0, trace
    assert [(r["image"], r["publication_id"], r["actor"]) for r in starts] == [
        (r["image"], r["publication_id"], r["actor"]) for r in ends
    ], trace
    assert len({row["publication_id"] for row in starts}) == len(starts), trace
    depth = 0
    for row in publications:
        depth += 1 if row["kind"] == "publish_start" else -1
        assert depth in (0, 1), (depth, publications)
    assert depth == 0
    return trace


def _wait_retry_capacity_decision(case, *, stage, image, limit):
    deadline = time.monotonic() + WAIT
    while time.monotonic() < deadline:
        if case.trace.exists():
            rows = [
                json.loads(line)
                for line in case.trace.read_text(encoding="utf-8").splitlines()
            ]
            matches = [
                row
                for row in rows
                if row.get("kind") == "retry_capacity_decision"
                and row.get("stage") == stage
                and row.get("image") == str(image)
                and row.get("limit") == limit
            ]
            if matches:
                return matches[0], rows
        time.sleep(0.01)
    raise AssertionError(
        f"no retry capacity decision for {stage}/{image} at limit={limit}"
    )


def _assert_request_identities(case, expected):
    actual = [
        (stage, image, attempt) for stage, image, attempt, _ in case.server.requests
    ]
    assert Counter(actual) == Counter(expected), (actual, expected)


def _assert_exact_summary(stdout, *, images, stage, completed, requests, retries=0):
    assert (
        f"summary images={images} admitted={images} no_work=0 excluded=0" in stdout
    ), stdout
    assert (
        f"actual stage={stage} evaluated={images} transformed={completed} "
        f"completed={completed} skipped=0 failed=0 interrupted=0 not_attempted=0"
    ) in stdout, stdout
    first = requests - retries
    assert (
        f"work llm_images={images} corrective_images=0 requests={requests} first_requests={first} retries={retries}"
        in stdout
    ), stdout


@pytest.mark.parametrize("stage", ["desc", "json"])
@pytest.mark.parametrize("limit", [1, 2, 3])
def test_real_cli_selected_stage_request_limits_and_refill(tmp_path, stage, limit):
    case = CliCase(tmp_path)
    images = [case.image(i, persisted=(stage == "json")) for i in range(5)]
    case.configure({stage: limit})
    case.server.holds.update((stage, f"img-{i}") for i in range(len(images)))
    case.server.release.update({item: threading.Event() for item in case.server.holds})
    case.server.capacity_target[stage] = limit
    process = case.start(images, [stage])
    try:
        assert case.server.capacity_reached.setdefault(stage, threading.Event()).wait(
            WAIT
        ), "configured capacity was not simultaneously occupied"
        if limit == 1:
            assert (
                case.server.arrived.setdefault(
                    (stage, "img-1"), threading.Event()
                ).wait(0.4)
                is False
            )
        assert case.server.peak[stage] == limit, (case.server.peak, case.server.events)
        for event in case.server.release.values():
            event.set()
        stdout, _ = _finish(case, process)
        _assert_exact_summary(
            stdout,
            images=len(images),
            stage=stage,
            completed=len(images),
            requests=len(images),
        )
        assert case.server.peak[stage] == limit, (case.server.peak, case.server.events)
        expected_requests = [(stage, f"img-{index}", 1) for index in range(len(images))]
        _assert_request_identities(case, expected_requests)
        for image in images:
            assert image.read_bytes() == png() + bytes([images.index(image)])
            artifact = _artifact(image, stage)
            if stage == "json":
                assert json.loads(artifact)["metadata"] == {
                    **METADATA,
                    "title": f"img-{images.index(image)}",
                }
            else:
                assert artifact == f"description-img-{images.index(image)}"
        trace = _assert_actor_serialization(case, stage)
        assert Counter(
            row["image"] for row in trace if row["kind"] == "publish_start"
        ) == Counter(map(str, images)), trace
        if limit == 1:
            blocked = [
                row
                for row in trace
                if row["kind"] == "capacity_block" and row["stage"] == stage
            ]
            assert any(
                row["limit"] == 1
                and str(images[1]) in row["eligible"]
                and str(images[0]) not in row["eligible"]
                for row in blocked
            ), (blocked, trace)
        assert "summary" in stdout.lower() or "processed" in stdout.lower(), stdout
    finally:
        case.close()


def test_real_cli_accepts_b_before_held_a_with_matching_artifacts(tmp_path):
    case = CliCase(tmp_path)
    images = [case.image(i) for i in range(3)]
    case.configure({"desc": 2})
    held = ("desc", "img-0")
    case.server.holds.add(held)
    process = case.start(images, ["desc"])
    try:
        assert case.server.arrived.setdefault(held, threading.Event()).wait(WAIT)
        assert case.server.arrived.setdefault(
            ("desc", "img-1"), threading.Event()
        ).wait(WAIT)
        assert case.server.release.setdefault(held, threading.Event()).is_set() is False
        _wait_artifact(images[1], "desc", "description-img-1")
        assert not Path(str(images[0]) + ".desc.txt").exists()
        assert ("exit", "desc", "img-1") in case.server.events
        assert ("exit", "desc", "img-0") not in case.server.events
        case.server.release[held].set()
        stdout, _ = _finish(case, process)
        _assert_exact_summary(stdout, images=3, stage="desc", completed=3, requests=3)
        _assert_request_identities(
            case, [("desc", f"img-{index}", 1) for index in range(3)]
        )
        trace = _assert_actor_serialization(case, "desc")
        assert [row["image"] for row in trace if row["kind"] == "publish_start"] == [
            str(image) for image in images
        ] or Counter(
            row["image"] for row in trace if row["kind"] == "publish_start"
        ) == Counter(map(str, images))
        for index, image in enumerate(images):
            assert image.read_bytes() == png() + bytes([index])
            assert _artifact(image, "desc") == f"description-img-{index}"
    finally:
        case.close()


def test_real_cli_unequal_stage_limits_share_provider_and_model(tmp_path):
    case = CliCase(tmp_path)
    # Desc work on 0,1; JSON-ready persisted work on 2,3,4. Both stages use
    # the same provider/model, but their independent actor ledgers must admit
    # desc=1 and json=2 simultaneously.
    images = [case.image(i, persisted=i >= 2) for i in range(5)]
    case.configure({"desc": 1, "json": 2})
    held_desc, held_json = ("desc", "img-0"), ("json", "img-2")
    case.server.holds.update({held_desc, held_json})
    case.server.capacity_target.update({"desc": 1, "json": 2})
    process = case.start(images, ["desc", "json"])
    try:
        assert case.server.arrived.setdefault(held_desc, threading.Event()).wait(WAIT)
        assert case.server.arrived.setdefault(held_json, threading.Event()).wait(WAIT)
        assert case.server.arrived.setdefault(
            ("json", "img-3"), threading.Event()
        ).wait(WAIT)
        assert case.server.peak["desc"] == 1
        assert case.server.peak["json"] == 2
        case.server.release[held_json].set()
        assert case.server.arrived.setdefault(
            ("json", "img-4"), threading.Event()
        ).wait(WAIT)
        case.server.release[held_desc].set()
        case.server.release[held_json].set()
        stdout, _ = _finish(case, process)
        assert "summary images=5 admitted=5 no_work=0 excluded=0" in stdout, stdout
        assert (
            "actual stage=desc evaluated=5 transformed=2 completed=2 skipped=3 failed=0 interrupted=0 not_attempted=0"
            in stdout
        ), stdout
        assert (
            "actual stage=json evaluated=5 transformed=5 completed=5 skipped=0 failed=0 interrupted=0 not_attempted=0"
            in stdout
        ), stdout
        assert (
            "work llm_images=5 corrective_images=0 requests=7 first_requests=7 retries=0"
            in stdout
        ), stdout
        _assert_request_identities(
            case,
            [("desc", f"img-{index}", 1) for index in range(2)]
            + [
                (
                    "json",
                    f"img-{index}" if index >= 2 else f"description-img-{index}",
                    1,
                )
                for index in range(5)
            ],
        )
        for stage in ("desc", "json"):
            trace = _assert_actor_serialization(case, stage)
            expected_publications = images[:2] if stage == "desc" else images
            assert Counter(
                row["image"]
                for row in trace
                if row["kind"] == "publish_start" and row["stage"] == stage
            ) == Counter(map(str, expected_publications)), (stage, trace)
        assert case.server.peak == {"desc": 1, "json": 2}, case.server.peak
        for index, image in enumerate(images):
            assert image.read_bytes() == png() + bytes([index])
            desc = _artifact(image, "desc")
            assert desc == (f"description-img-{index}" if index < 2 else f"img-{index}")
            artifact = json.loads(_artifact(image, "json"))
            json_identity = f"img-{index}" if index >= 2 else f"description-img-{index}"
            assert artifact["metadata"] == {**METADATA, "title": json_identity}
    finally:
        case.close()


def test_json_validation_retry_waits_for_other_request_capacity(tmp_path):
    case = CliCase(tmp_path)
    images = [case.image(i, persisted=True) for i in range(2)]
    case.configure({"json": 2})
    case.config.write_text(
        f"providers:\n  local:\n    base_url: http://127.0.0.1:{case.server.server.server_port}/v1\n"
        "models:\n  shared:\n    provider: local\n    model_id: fictional-shared\n"
        "stages:\n  json:\n    model: shared\n    max_concurrent_requests: 2\n    validation_retries: 1\n"
    )
    held = ("json", "img-1")
    case.server.holds.add(held)
    case.server.release[held] = threading.Event()
    first_response = threading.Event()
    case.server.response_barriers[("json", "img-0", 1)] = first_response
    case.server.retry_first_json = True
    process = case.start(images, ["json"])
    try:
        assert case.server.arrived.setdefault(held, threading.Event()).wait(WAIT), (
            "capacity-filling JSON request did not arrive"
        )
        assert case.server.arrived.setdefault(
            ("json", "img-0"), threading.Event()
        ).wait(WAIT), "first retry-target request did not arrive"
        assert case.server.peak["json"] == 2
        original_description = Path(str(images[0]) + ".desc.txt").read_text()
        Path(str(images[0]) + ".desc.txt").write_text("changed-after-request-snapshot")
        first_response.set()
        deadline = time.monotonic() + WAIT
        while (
            time.monotonic() < deadline
            and ("exit", "json", "img-0") not in case.server.events
        ):
            time.sleep(0.02)
        assert ("exit", "json", "img-0") in case.server.events, case.server.events
        assert case.server.request_counts[("json", "img-0")] == 1
        decision, _ = _wait_retry_capacity_decision(
            case, stage="json", image=images[0], limit=2
        )
        assert decision["occupied_before"] == 1
        assert decision["admitted"] is True
        assert not case.server.release[held].is_set(), (
            "retry capacity decision must precede release of the other request"
        )
        case.server.release[held].set()
        deadline = time.monotonic() + WAIT
        while (
            time.monotonic() < deadline
            and case.server.request_counts[("json", "img-0")] < 2
        ):
            time.sleep(0.02)
        assert case.server.request_counts[("json", "img-0")] == 2, case.server.events
        stdout, _ = _finish(case, process)
        assert case.server.peak["json"] == 2
        _assert_request_identities(
            case,
            [("json", "img-0", 1), ("json", "img-0", 2), ("json", "img-1", 1)],
        )
        requests = {
            attempt: request
            for stage, image, attempt, request in case.server.requests
            if stage == "json" and image == "img-0"
        }
        first_messages = requests[1]["messages"]
        retry_messages = requests[2]["messages"]
        first_payload = json.loads(first_messages[1]["content"][0]["text"])
        retry_payload = json.loads(retry_messages[1]["content"][0]["text"])
        assert first_payload["description"] == original_description == "img-0"
        assert retry_payload == first_payload
        assert retry_messages[:2] == first_messages
        assert retry_messages[2] == {
            "role": "assistant",
            "content": json.dumps({**METADATA, "subjects": "invalid-on-first-attempt"}),
        }
        feedback = json.loads(retry_messages[3]["content"])
        assert feedback and all(isinstance(key, str) for key in feedback)
        assert "schema" in json.dumps(feedback).lower()
        _assert_exact_summary(
            stdout, images=2, stage="json", completed=2, requests=3, retries=1
        )
        trace = _assert_actor_serialization(case, "json")
        assert Counter(
            row["image"] for row in trace if row["kind"] == "publish_start"
        ) == Counter(map(str, images)), trace
        for index, image in enumerate(images):
            artifact = json.loads(_artifact(image, "json"))
            assert artifact["metadata"] == {**METADATA, "title": f"img-{index}"}
            assert (
                artifact["provenance"]["description_sha256"]
                == hashlib.sha256(
                    (original_description if index == 0 else f"img-{index}").encode()
                ).hexdigest()
            )
            assert image.read_bytes() == png() + bytes([index])
        assert case.server.peak["json"] == 2
        assert "summary" in stdout.lower() or "processed" in stdout.lower(), stdout
    finally:
        case.close()
