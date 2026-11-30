"""E06 bounded actor-lane arbitration against the production coordinator."""

from __future__ import annotations

import threading
from collections import deque
from types import SimpleNamespace

from image_clarus import batch_execution
from image_clarus.batch_execution import _ConcurrentCoordinator
from image_clarus.stage_protocol import ProviderResult, Request


class _Driver:
    """Controlled continuation; lane choice remains production _actor_turn."""

    def __init__(self):
        self.current = Request(("request",), "synthetic", {}, None)
        self.started = 0
        self.advanced = 0

    def request_started(self, request):
        assert request is self.current
        self.started += 1

    def advance(self, result=None):
        self.advanced += 1
        if result is not None:
            assert isinstance(result, ProviderResult)
        return self.current


class _Ledger:
    """Controlled readiness/capacity collaborator, not a scheduler replica."""

    def __init__(self, log):
        self.pending = {}
        self.capacity = True
        self.log = log

    def poll_ready(self, _stage):
        return ()

    def has_capacity(self, _stage):
        return self.capacity

    def accept(self, pending):
        return ProviderResult(pending.request.request_id, content="ready")

    def reserve(self, key, request):
        if not self.capacity:
            return None
        return SimpleNamespace(
            key=key, request=request, image_id=key[0][0], thread=None
        )

    def launch(self, _pending):
        self.log.append("request")

    def retire(self, pending):
        self.pending.pop(pending.key, None)


def _coordinator(monkeypatch):
    """Use the production coordinator method with controlled collaborators."""
    coordinator = object.__new__(_ConcurrentCoordinator)
    coordinator.stage_names = ("desc",)
    coordinator.stages = (SimpleNamespace(uses_llm=True),)
    coordinator._lanes = {0: batch_execution._ActorLane({}, deque(), deque(), deque())}
    log = []
    ledger = _Ledger(log)
    coordinator._request_ledger = ledger
    coordinator._queues = {"desc": deque()}
    coordinator._condition = threading.Condition()
    coordinator._closed = False
    coordinator._abort_cause = None
    coordinator._stopping_cause = None
    coordinator._queued = set()
    coordinator._finalized = {}
    coordinator._owners = {}
    coordinator._active = set()
    coordinator._jobs = {0: SimpleNamespace()}
    coordinator._children = {}
    coordinator._transport_threads = set()
    coordinator.stop = SimpleNamespace(signum=None)
    coordinator._request_event = lambda *_args: None
    coordinator._record_request_result = lambda *_args: log.append("response")
    coordinator._actor_step = lambda _stage_index, key, _step: (
        log.append("deferred") if key == (2, "desc", 1) else None
    )
    coordinator._actor_ingress = lambda _stage_index, _image: log.append("fresh")
    monkeypatch.setattr(
        batch_execution, "ChildProvider", lambda *_args, **_kwargs: SimpleNamespace()
    )
    return coordinator, log, ledger


def test_continuously_eligible_lanes_are_serviced_within_three_turns(monkeypatch):
    coordinator, log, ledger = _coordinator(monkeypatch)
    lane = coordinator._lanes[0]
    response_key = (0, "desc", 1)
    request_key = (1, "desc", 1)
    deferred_key = (2, "desc", 1)
    lane.drivers.update(
        {response_key: _Driver(), request_key: _Driver(), deferred_key: _Driver()}
    )
    turn_count = 90
    turns = []
    # All three lanes are eligible from before the first performed turn.
    last_seen = dict.fromkeys(("response", "request", "ingress"), -1)
    for turn in range(turn_count):
        response_id = ("response", turn)
        pending_key = (response_key, response_id)
        pending = SimpleNamespace(
            key=pending_key,
            request=SimpleNamespace(request_id=response_id),
            image_id=0,
            thread=None,
        )
        ledger.pending[pending_key] = pending
        lane.response_ready.append(pending_key)
        lane.request_ready.append(request_key)
        lane.deferred_work.append(deferred_key)
        coordinator._queues["desc"].append(turn)

        start = len(log)
        assert coordinator._actor_turn(0), (turn, lane.lane_cursor)
        assert len(log) == start + 1, (turn, log[start:])
        performed = log[-1]
        turns.append(performed)
        assert performed in {"response", "request", "fresh", "deferred"}
        lane_turn = "ingress" if performed in {"fresh", "deferred"} else performed
        last_seen[lane_turn] = turn
        for eligible, last_turn in last_seen.items():
            assert turn - last_turn < 3, (eligible, turn, turns)

    assert set(turns) == {"response", "request", "fresh", "deferred"}
    ingress = [turn for turn in turns if turn in {"fresh", "deferred"}]
    assert all(
        source == ("fresh" if index % 2 == 0 else "deferred")
        for index, source in enumerate(ingress)
    )
    assert len(turns) == turn_count


def test_capacity_and_dispatch_closure_make_lanes_ineligible(monkeypatch):
    coordinator, log, ledger = _coordinator(monkeypatch)
    lane = coordinator._lanes[0]
    key = (0, "desc", 1)
    driver = _Driver()
    lane.drivers[key] = driver
    lane.request_ready.append(key)
    ledger.capacity = False
    assert not coordinator._actor_turn(0)
    assert not driver.started
    assert log == []

    # Closure makes fresh ingress ineligible without consuming the queue.
    coordinator._closed = True
    coordinator._queues["desc"].append(7)
    assert not coordinator._actor_turn(0)
    assert list(coordinator._queues["desc"]) == [7]
    assert log == []
