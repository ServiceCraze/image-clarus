"""E06 fairness and early-forwarding through the real CLI.

The loopback provider observes real HTTP arrivals; actor traces are explicitly
labeled child-process instrumentation and do not replace stage decisions.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
from test_single_image_pipeline import METADATA, png
from test_slice5_concurrency_cli import (
    WAIT,
    CliCase,
    _artifact,
    _assert_actor_serialization,
    _assert_request_identities,
    _finish,
)


def _assert_semantic_intervals(trace, *, require_stages=True) -> None:
    """Reject cross-stage concurrent inspection/callback/publication intervals."""
    active: dict[str, list[dict]] = {}
    opened = {}
    seen = {
        boundary: set() for boundary in ("inspection", "continuation", "publication")
    }
    for row in trace:
        if row.get("kind") not in {"semantic_start", "semantic_end"}:
            continue
        interval_id = row["interval_id"]
        if row["kind"] == "semantic_start":
            boundary = row["boundary"]
            seen[boundary].add(row["stage"])
            running = active.setdefault(row["image"], [])
            assert not any(
                prior["stage"] != row["stage"] and prior["actor"] != row["actor"]
                for prior in running
            ), ("same image had cross-stage semantic work concurrently", running, row)
            assert interval_id not in opened, (interval_id, row)
            opened[interval_id] = row
            running.append(row)
        else:
            start = opened.pop(interval_id, None)
            assert start is not None, ("semantic interval ended without start", row)
            assert (
                start["image"],
                start["stage"],
                start["actor"],
                start["boundary"],
            ) == (row["image"], row["stage"], row["actor"], row["boundary"]), (
                start,
                row,
            )
            running = active[row["image"]]
            running.remove(start)
            if not running:
                active.pop(row["image"])
    assert not opened, opened
    assert not active, active
    if require_stages:
        for boundary, stages in seen.items():
            assert stages == {"desc", "json"}, (
                f"semantic {boundary} instrumentation missed a stage",
                seen,
            )


def _assert_same_image_stages_do_not_overlap(case: CliCase) -> None:
    trace = [json.loads(line) for line in case.trace.read_text().splitlines()]
    _assert_semantic_intervals(trace)


def test_bypass_confirmation_reaches_downstream_while_same_stage_requests_held(
    tmp_path,
):
    case = CliCase(tmp_path)
    images = [case.image(index, persisted=index >= 2) for index in range(5)]
    case.configure({"desc": 2, "json": 2})
    held_desc = {("desc", "img-0"), ("desc", "img-1")}
    held_json = {("json", f"img-{index}") for index in range(2, 5)}
    case.server.holds.update(held_desc | held_json)
    case.server.release.update(
        {item: threading.Event() for item in held_desc | held_json}
    )
    process = case.start(images, ["desc", "json"])
    try:
        for key in held_desc:
            assert case.server.arrived.setdefault(key, threading.Event()).wait(WAIT), (
                "same-stage request did not reach loopback provider",
                key,
                case.server.events,
            )
        bypass = ("json", "img-2")
        assert case.server.arrived.setdefault(bypass, threading.Event()).wait(WAIT), (
            "confirmed persisted-description candidate did not reach downstream JSON",
            case.server.events,
        )
        assert all(not case.server.release[key].is_set() for key in held_desc)
        assert case.server.peak["desc"] == 2
        assert case.server.peak["json"] >= 1
        assert not Path(str(images[0]) + ".desc.txt").exists()
        assert not Path(str(images[1]) + ".desc.txt").exists()
        assert Path(str(images[2]) + ".desc.txt").read_text() == "img-2"
        assert images[2].read_bytes() == png() + bytes([2])
        for event in case.server.release.values():
            event.set()
        stdout, _ = _finish(case, process)
        assert "summary images=5 admitted=5 no_work=0 excluded=0" in stdout
        assert (
            "actual stage=desc evaluated=5 transformed=2 completed=2 skipped=3"
            in stdout
        )
        assert (
            "actual stage=json evaluated=5 transformed=5 completed=5 skipped=0"
            in stdout
        )
        assert (
            "work llm_images=5 corrective_images=0 requests=7 first_requests=7 retries=0"
            in stdout
        )
        expected_json = [
            "description-img-0",
            "description-img-1",
            "img-2",
            "img-3",
            "img-4",
        ]
        _assert_request_identities(
            case,
            [("desc", "img-0", 1), ("desc", "img-1", 1)]
            + [("json", identity, 1) for identity in expected_json],
        )
        assert case.server.errors == []
        for index, image in enumerate(images):
            assert image.read_bytes() == png() + bytes([index])
            assert _artifact(image, "desc") == (
                f"description-img-{index}" if index < 2 else f"img-{index}"
            )
            assert json.loads(_artifact(image, "json"))["metadata"] == {
                **METADATA,
                "title": expected_json[index],
            }
        _assert_actor_serialization(case, "desc")
        _assert_actor_serialization(case, "json")
        _assert_same_image_stages_do_not_overlap(case)
    finally:
        case.close()


def test_ready_response_and_queued_request_progress_amid_bypass_confirmations(
    tmp_path,
):
    """A held response and fresh dispatch both progress with downstream work queued."""
    case = CliCase(tmp_path)
    images = [case.image(index, persisted=index >= 3) for index in range(11)]
    case.configure({"desc": 2, "json": 2})
    held_desc = {("desc", "img-0"), ("desc", "img-1")}
    # Hold every downstream request for the eight preconfirmed bypass images.
    held_json = {("json", f"img-{index}") for index in range(3, 11)}
    case.server.holds.update(held_desc | held_json)
    case.server.release.update(
        {item: threading.Event() for item in held_desc | held_json}
    )
    process = case.start(images, ["desc", "json"])
    try:
        for key in held_desc:
            assert case.server.arrived.setdefault(key, threading.Event()).wait(WAIT), (
                "initial competing description requests not both outstanding",
                case.server.events,
            )
        bypass = ("json", "img-3")
        assert case.server.arrived.setdefault(bypass, threading.Event()).wait(WAIT), (
            "bypass confirmations failed to keep downstream work running",
            case.server.events,
        )
        assert case.server.arrived.setdefault(
            ("json", "img-4"), threading.Event()
        ).wait(WAIT), "downstream lane did not stay occupied"
        assert case.server.peak == {"desc": 2, "json": 2}, case.server.peak
        assert all(not case.server.release[key].is_set() for key in held_desc)

        # Make one response ready while bypass confirmations and the downstream
        # request lane remain held. The independent queued image-2 request must
        # also be admitted before image-1's response is released.
        case.server.release[("desc", "img-0")].set()
        assert case.server.arrived.setdefault(
            ("desc", "img-2"), threading.Event()
        ).wait(WAIT), (
            "queued eligible request starved behind competing actor lanes",
            case.server.events,
            case.server.errors,
        )
        deadline = time.monotonic() + WAIT
        artifact0 = Path(str(images[0]) + ".desc.txt")
        while time.monotonic() < deadline and not artifact0.exists():
            time.sleep(0.01)
        assert artifact0.read_text(encoding="utf-8") == "description-img-0", (
            "ready response was not accepted/published while other work remained held",
            case.server.events,
            case.trace.read_text() if case.trace.exists() else "<no actor trace>",
        )
        assert not case.server.release[("desc", "img-1")].is_set()
        assert not case.server.release[("json", "img-3")].is_set()
        assert case.server.peak == {"desc": 2, "json": 2}, case.server.peak

        for event in case.server.release.values():
            event.set()
        stdout, _ = _finish(case, process)
        assert "summary images=11 admitted=11 no_work=0 excluded=0" in stdout
        assert (
            "actual stage=desc evaluated=11 transformed=3 completed=3 skipped=8"
            in stdout
        )
        assert (
            "actual stage=json evaluated=11 transformed=11 completed=11 skipped=0"
            in stdout
        )
        assert (
            "work llm_images=11 corrective_images=0 requests=14 first_requests=14 retries=0"
            in stdout
        )
        expected = [("desc", f"img-{index}", 1) for index in range(3)] + [
            (
                "json",
                f"description-img-{index}" if index < 3 else f"img-{index}",
                1,
            )
            for index in range(11)
        ]
        _assert_request_identities(case, expected)
        assert case.server.errors == []
        assert case.server.peak == {"desc": 2, "json": 2}
        for index, image in enumerate(images):
            assert image.read_bytes() == png() + bytes([index])
            assert _artifact(image, "desc") == (
                f"description-img-{index}" if index < 3 else f"img-{index}"
            )
            identity = f"description-img-{index}" if index < 3 else f"img-{index}"
            assert json.loads(_artifact(image, "json"))["metadata"] == {
                **METADATA,
                "title": identity,
            }
        _assert_actor_serialization(case, "desc")
        _assert_actor_serialization(case, "json")
        _assert_same_image_stages_do_not_overlap(case)
    finally:
        case.close()


def test_wrapper_handoff_overlap_is_not_semantic_stage_overlap(tmp_path):
    """A forwarded image can overlap its old ingress wrapper bookkeeping."""
    case = CliCase(tmp_path)
    case.env["CLARUS_HANDOFF_PROBE_IMAGE"] = "image-0.png"
    image = case.image(0, persisted=True)
    other = case.image(1, persisted=True)
    case.configure({"desc": 2, "json": 2})
    process = case.start([image, other], ["desc", "json"])
    try:
        stdout, _ = _finish(case, process)
        assert (
            "actual stage=desc evaluated=2" in stdout
            and "actual stage=json evaluated=2" in stdout
        )
        rows = [json.loads(line) for line in case.trace.read_text().splitlines()]
        wrapper_start = next(
            index
            for index, row in enumerate(rows)
            if row.get("kind") == "wrapper_start"
            and row.get("stage") == "desc"
            and row.get("image") == str(image)
        )
        wrapper_end = next(
            index
            for index, row in enumerate(rows)
            if row.get("kind") == "wrapper_end"
            and row.get("interval_id") == rows[wrapper_start]["interval_id"]
        )
        json_inspection_start = next(
            index
            for index, row in enumerate(rows)
            if row.get("kind") == "semantic_start"
            and row.get("boundary") == "inspection"
            and row.get("stage") == "json"
            and row.get("image") == str(image)
        )
        json_inspection_end = next(
            index
            for index, row in enumerate(rows)
            if row.get("kind") == "semantic_end"
            and row.get("interval_id") == rows[json_inspection_start]["interval_id"]
        )
        assert (
            wrapper_start < json_inspection_start < json_inspection_end < wrapper_end
        ), rows
        assert _artifact(image, "desc") == "img-0"
        assert json.loads(_artifact(image, "json"))["metadata"]["title"] == "img-0"
    finally:
        case.close()


def test_same_image_cross_stage_concurrent_work_is_rejected():
    """Negative bite check: actual concurrent stage work fails the assertion."""
    rows = []
    rendezvous = threading.Barrier(3)

    def stage_work(stage, boundary, interval_id):
        actor = threading.current_thread().name
        rows.append(
            {
                "kind": "semantic_start",
                "boundary": boundary,
                "interval_id": interval_id,
                "stage": stage,
                "image": "same-image",
                "actor": actor,
            }
        )
        rendezvous.wait(WAIT)
        rows.append(
            {
                "kind": "semantic_end",
                "boundary": boundary,
                "interval_id": interval_id,
                "stage": stage,
                "image": "same-image",
                "actor": actor,
            }
        )

    workers = [
        threading.Thread(
            target=stage_work, args=("desc", "continuation", 1), name="desc-actor"
        ),
        threading.Thread(
            target=stage_work, args=("json", "inspection", 2), name="json-actor"
        ),
    ]
    for worker in workers:
        worker.start()
    try:
        rendezvous.wait(WAIT)
        for worker in workers:
            worker.join(WAIT)
            assert not worker.is_alive()
        with pytest.raises(
            AssertionError,
            match="same image had cross-stage semantic work concurrently",
        ):
            _assert_semantic_intervals(rows, require_stages=False)
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.join(WAIT)
