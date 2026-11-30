"""E06 fairness and early-forwarding through the real CLI.

The loopback provider observes real HTTP arrivals; actor traces are explicitly
labeled child-process instrumentation and do not replace stage decisions.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from test_single_image_pipeline import METADATA, png
from test_slice5_concurrency_cli import (
    WAIT,
    CliCase,
    _artifact,
    _assert_actor_serialization,
    _assert_request_identities,
    _finish,
)


def _assert_same_image_stages_do_not_overlap(case: CliCase) -> None:
    """Check ingress/step intervals, ignoring synchronous same-thread nesting."""
    trace = [json.loads(line) for line in case.trace.read_text().splitlines()]
    active: dict[str, list[dict]] = {}
    open_entries = {}
    seen = {"ingress": set(), "step": set()}
    for row in trace:
        if row.get("kind") not in {"stage_entry_start", "stage_entry_end"}:
            continue
        entry_id = row["entry_id"]
        if row["kind"] == "stage_entry_start":
            seen[row["entry_kind"]].add(row["stage"])
            running = active.setdefault(row["image"], [])
            assert not any(
                prior["stage"] != row["stage"] and prior["actor"] != row["actor"]
                for prior in running
            ), ("same image entered different stage actors concurrently", running, row)
            running.append(row)
            assert entry_id not in open_entries, (entry_id, row)
            open_entries[entry_id] = row
        else:
            start = open_entries.pop(entry_id, None)
            assert start is not None, ("stage entry ended without start", row)
            assert (
                start["image"],
                start["stage"],
                start["actor"],
                start["entry_kind"],
            ) == (row["image"], row["stage"], row["actor"], row["entry_kind"]), (
                start,
                row,
            )
            running = active[row["image"]]
            running.remove(start)
            if not running:
                active.pop(row["image"])
    assert not open_entries, open_entries
    assert not active, active
    assert seen["ingress"] == {"desc", "json"}, (
        "ingress instrumentation missed a stage",
        seen,
    )
    assert seen["step"] == {"desc", "json"}, (
        "step instrumentation missed a stage",
        seen,
    )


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
