"""A branch-local discrete-event clock. No database, relay or live provider access."""

import heapq
import json
import platform
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from dropmend.operations.fleet import Action, Fleet, transition
from dropmend.world import Record

from .models import (
    Decision,
    Entry,
    Event,
    Fact,
    Incident,
    Scenario,
    canonical,
    correlate,
    digest,
    projection,
)


@lru_cache
def runtime() -> str:
    root = Path(__file__).parent
    return digest(
        [
            p.read_text(encoding="utf8")
            for p in sorted(root.glob("*.py"))
            + [root.parent / "operations" / "fleet.py"]
        ]
    )


def derived(prefix: str, key: str) -> str:
    value = f"@{prefix}-{key}"
    return value if len(value) <= 128 else "@hash-" + digest(value)


class Replay(Record):
    scenario: Scenario
    fleet: Fleet
    branch: str = "root"
    mode: Literal["simulation", "shadow"] = "simulation"
    parent_hash: str | None = None
    prefix: int = 0
    manifest: dict[str, Any]
    queue: list[Event] = Field(default_factory=list)
    log: list[Entry] = Field(default_factory=list)
    busy: dict[str, str] = Field(default_factory=dict)
    active_since: dict[str, int] = Field(default_factory=dict)
    nominal: dict[str, int] = Field(default_factory=dict)
    incidents: dict[str, Incident] = Field(default_factory=dict)
    jobs: dict[str, Decision] = Field(default_factory=dict)
    costs: int = 0
    in_transit: list[str] = Field(default_factory=list)
    conflicts: list[str] = Field(default_factory=list)
    status: Literal["paused", "horizon", "settled", "failed"] = "paused"

    @classmethod
    def start(
        cls,
        fleet: Fleet,
        scenario: Scenario,
        events: list[Event],
        *,
        mode: Literal["simulation", "shadow"] = "simulation",
    ) -> "Replay":
        if fleet.tick >= scenario.horizon:
            raise ValueError("past horizon")
        initial = fleet.model_dump()
        manifest = {
            "format": 1,
            "environment": platform.python_version(),
            "engine": runtime(),
            "clock": "seconds-priority-key-v1",
            "scenario": digest(scenario.model_dump()),
            "source": "synthetic",
            "initial": digest(initial),
            "commitments": {
                k: [p.original_closes, p.closes, p.delivered_at]
                for k, p in fleet.parcels.items()
            },
            "graph": digest(fleet.travel),
            "policy": "validate-v1",
            "model": None,
            "prompt": None,
            "solver": None,
            "streams": "sha256-keyed-v1",
        }
        sim = cls(
            fleet=fleet.model_copy(deep=True),
            scenario=scenario.model_copy(),
            manifest=manifest,
            mode=mode,
        )
        for p in fleet.parcels.values():
            if p.exchange and p.exchange.state != "disputed":
                sim._expiry(p.exchange.expires)
        for event in events:
            sim.schedule(event)
        return sim

    def _push(self, event: Event) -> None:
        if self.status != "paused" or event.tick < self.fleet.tick:
            raise ValueError("closed clock")
        if self.log:
            last = self.log[-1]
            if event.order <= (last.tick, last.priority, last.key):
                raise ValueError("closed priority")
        if any(e.key == event.key for e in self.queue) or any(
            e.key == event.key for e in self.log
        ):
            raise ValueError("duplicate event")
        heapq.heappush(self.queue, event)

    def schedule(self, event: Event) -> None:
        if event.key.startswith("@") or event.kind in (
            "finish",
            "expire",
            "work",
            "ack",
        ):
            raise ValueError("internal event")
        if event.action and event.action.vehicle not in self.fleet.vehicles:
            raise ValueError("unknown vehicle")
        if event.fact and event.fact.vehicle not in self.fleet.vehicles:
            raise ValueError("unknown evidence target")
        self._push(event.model_copy(deep=True))

    def _expiry(self, t: int) -> None:
        if not any(e.kind == "expire" and e.tick == t for e in self.queue):
            self._push(Event(tick=t, key=f"@expiry-{t}", kind="expire"))

    def _body(self) -> dict[str, Any]:
        data = self.model_dump()
        data["queue"] = [e.model_dump() for e in sorted(self.queue)]
        return data

    def input_hash(self) -> str:
        events = [e.event for e in self.log] + self.queue
        return digest(
            [e.model_dump() for e in sorted(events) if not e.key.startswith("@")]
        )

    def state_hash(self) -> str:
        return digest(
            [
                self._visible(),
                self.costs,
                self.conflicts,
                self.nominal,
                self.active_since,
                {k: j.model_dump() for k, j in self.jobs.items()},
            ]
        )

    def digest(self) -> str:
        return digest(self._body())

    def checkpoint(self) -> str:
        body = self._body()
        return canonical({"state": body, "checksum": digest(body)})

    @classmethod
    def restore(cls, checkpoint: str) -> "Replay":
        raw = json.loads(checkpoint)
        sim = cls.model_validate(raw["state"])
        if sim.digest() != raw["checksum"] or sim.manifest["engine"] != runtime():
            raise ValueError("checkpoint mismatch")
        # The checksum covers the ordered event set, independent of heap layout.
        heapq.heapify(sim.queue)
        return sim

    def fork(self, branch: str) -> "Replay":
        if not branch or branch == self.branch or self.status != "paused":
            raise ValueError("invalid fork")
        child = self.model_copy(deep=True)
        child.branch = branch
        child.prefix = len(self.log)
        child.parent_hash = self.digest()
        return child

    def _visible(self) -> str:
        return projection(self.fleet, self.incidents, self.busy)

    def capture(self, e: Event) -> Decision:
        if (
            e.kind != "request"
            or not e.action
            or not e.expires
            or e.tick != self.fleet.tick
        ):
            raise ValueError("wrong admission tick")
        return Decision(
            tick=e.tick,
            cursor=len(self.log),
            visible=self._visible(),
            action=e.action.model_copy(deep=True),
            expires=e.expires,
        )

    def _record(self, key: str, fact: Fact) -> None:
        correlate(self.incidents, key, fact)

    def _detect(self, e: Event) -> None:
        f = self.fleet
        for name, v in sorted(f.vehicles.items()):
            if not v.route:
                continue
            stop = f.parcels[v.route[0]]
            try:
                if name in self.nominal:
                    earliest = f.tick + 60 if name in self.in_transit else f.tick
                    arrival = max(earliest, self.nominal[name])
                else:
                    arrival = (
                        max(
                            f.tick + f.travel_time(v.node, stop.destination), stop.opens
                        )
                        + 60
                    )
                if v.available and arrival <= stop.closes:
                    continue
                reason = (
                    f"earliest {arrival} deadline {stop.closes}"
                    if v.available
                    else "unavailable"
                )
            except ValueError:
                reason = "unreachable"
            self._record(
                f"@detect-{e.key}-{name}",
                Fact(
                    vehicle=name,
                    revision=v.revision,
                    category="window",
                    source="timer",
                    since=0,
                    occurred=f.tick,
                    text=reason,
                    severity="risk" if v.available else "blocked",
                ),
            )

    def _act(self, key: str, a: Action) -> str:
        f = self.fleet
        v = f.vehicles[a.vehicle]
        if self.mode == "shadow":
            return "manual_handoff"
        participants = {a.vehicle, a.other}
        for k in a.items:
            if k in f.parcels and (x := f.parcels[k].exchange):
                participants.update((x.sender, x.receiver))
        if participants.intersection(self.busy) and a.kind not in (
            "breakdown",
            "absent",
            "cancel",
            "close",
        ):
            raise ValueError("busy")
        if a.kind in ("move", "deliver", "delay"):
            if a.kind == "deliver" and len(a.items) != 1:
                raise ValueError("one service per event")
            preview = transition(f, a)
            end = preview.tick
            if a.kind == "move":
                end += self.scenario.draw(
                    "traffic", f"{v.node}/{a.node}/{f.tick // 300}"
                )
            if a.kind == "deliver":
                end += self.scenario.draw("service", a.items[0])
            self._push(
                Event(
                    tick=end,
                    key=derived("finish", key),
                    kind="finish",
                    action=a,
                    ref=key,
                )
            )
            self.busy[a.vehicle] = key
            self.active_since[a.vehicle] = f.tick
            if a.kind == "move" and v.route:
                self.nominal[a.vehicle] = (
                    max(preview.tick, f.parcels[v.route[0]].opens) + 60
                )
            elif a.kind == "deliver":
                self.nominal[a.vehicle] = preview.tick
            elif a.kind == "delay" and v.route:
                stop = f.parcels[v.route[0]]
                if v.node == stop.destination or stop.destination in f.travel[v.node]:
                    self.nominal[a.vehicle] = (
                        max(end + f.travel_time(v.node, stop.destination), stop.opens)
                        + 60
                    )
            if a.kind == "move":
                self.in_transit.append(a.vehicle)
            return "started"
        self.fleet = transition(f, a)
        if a.kind in ("breakdown", "absent") and a.vehicle in self.in_transit:
            self.in_transit.remove(a.vehicle)
        if a.kind == "offer":
            self._expiry(f.tick + a.seconds)
        return "applied"

    def _finish(self, e: Event) -> str:
        a = e.action
        assert a
        v = self.fleet.vehicles[a.vehicle]
        self.nominal.pop(a.vehicle, None)
        if self.busy.pop(a.vehicle, None) != e.ref:
            raise RuntimeError("missing start")
        started = self.active_since.pop(a.vehicle)
        if a.kind == "delay":
            return "elapsed"
        if a.vehicle in self.in_transit:
            self.in_transit.remove(a.vehicle)
        if a.kind == "deliver":
            started = max(started, self.fleet.parcels[a.items[0]].opens)
        # Hidden duration becomes evidence only when the activity finishes.
        try:
            v.check(started, e.tick)
        except ValueError:
            v.moving = v.available = False
        if not v.moving:
            self.conflicts.append(e.key)
            return "reconcile"
        if a.kind == "move":
            assert a.node
            v.node = a.node
            v.legs += 1
            v.observed = e.tick
        else:
            item = a.items[0]
            p = self.fleet.parcels[item]
            if (
                p.holder != a.vehicle
                or p.exchange
                or p.status not in ("loaded", "attempted")
            ):
                self.conflicts.append(e.key)
                return "reconcile"
            p.holder, p.status = "customer:" + item, "delivered"
            p.delivered_at = e.tick
            v.route.remove(item)
            v.revision += 1
            v.moving = bool(v.route)
            if e.tick > p.closes:
                return "late"
        return "completed"

    def _apply(self, e: Event) -> str:
        if e.kind == "expire":
            for p in self.fleet.parcels.values():
                if p.exchange and p.exchange.expires <= e.tick:
                    if p.exchange.state == "released":
                        p.exchange.state = "disputed"
                    elif p.exchange.state != "disputed":
                        p.exchange = None
            for job in self.jobs.values():
                if job.expires <= e.tick and job.result in ("pending", "ready"):
                    job.result = "expired"
            return "expired"
        if e.kind == "report":
            assert e.fact
            self._record(e.key, e.fact)
            return "visible"
        if e.kind == "timer":
            return "checked"
        if e.kind == "sample":
            return "sampled"
        if e.kind == "finish":
            return self._finish(e)
        if e.kind == "action":
            assert e.action
            return self._act(e.key, e.action)
        if e.kind == "request":
            assert e.action and e.expires
            self.jobs[e.key] = self.capture(e)
            self._expiry(e.expires)
            self._push(
                Event(
                    tick=e.tick + self.scenario.work_seconds,
                    key=derived("work", e.key),
                    kind="work",
                    ref=e.key,
                )
            )
            return "admitted"
        if not e.ref or e.ref not in self.jobs:
            raise ValueError("unknown job")
        job = self.jobs[e.ref]
        if e.kind == "work":
            if job.result == "pending":
                job.evaluate()
        elif e.kind == "ack":
            if job.result == "awaiting_ack":
                job.result = "acknowledged"
        elif job.result == "ready":
            admitted = json.loads(job.visible)
            current = json.loads(self._visible())
            admitted["fleet"]["tick"] = e.tick
            if current != admitted:
                job.result = "replan"
            elif self.mode == "shadow":
                job.result = "manual_handoff"
            else:
                try:
                    self._act(e.key, job.action)
                except ValueError:
                    job.result = "replan"
                    return job.result
                job.result = "awaiting_ack"
                self._push(
                    Event(
                        tick=e.tick + self.scenario.ack_seconds,
                        key=derived("ack", e.key),
                        kind="ack",
                        ref=e.ref,
                    )
                )
        return job.result

    def _tick_to(self, t: int) -> None:
        # Accrue one paise per vehicle-second without revealing future travel draws.
        self.costs += (t - self.fleet.tick) * len(self.in_transit)
        self.fleet.tick = t

    def advance(self, until: int, *, budget: int = 10000) -> None:
        if (
            self.status != "paused"
            or not self.fleet.tick <= until <= self.scenario.horizon
            or budget < 1
        ):
            raise ValueError("invalid advance")
        while self.queue and self.queue[0].tick <= until:
            if not budget:
                return
            e = heapq.heappop(self.queue)
            budget -= 1
            try:
                self._tick_to(e.tick)
                try:
                    result = self._apply(e)
                except ValueError as exc:
                    result = "rejected: " + str(exc)
                if e.kind in ("timer", "report", "finish", "action", "approve"):
                    self._detect(e)
                self.log.append(
                    Entry(
                        event=e,
                        tick=e.tick,
                        priority=e.priority,
                        key=e.key,
                        result=result,
                        event_hash=digest(e.model_dump()),
                        state_hash=digest(
                            [
                                self._visible(),
                                self.costs,
                                {k: j.result for k, j in self.jobs.items()},
                            ]
                        ),
                    )
                )
            except Exception as exc:
                self.manifest["failure"] = {
                    "key": e.key,
                    "kind": e.kind,
                    "tick": e.tick,
                    "error": type(exc).__name__,
                }
                self.status = "failed"
                raise
            if (
                not self.busy
                and all(
                    p.status in ("delivered", "cancelled", "returned")
                    for p in self.fleet.parcels.values()
                )
                and not any(
                    j.result in ("pending", "ready", "awaiting_ack")
                    for j in self.jobs.values()
                )
            ):
                self.status = "settled"
                return
        self._tick_to(until)
        if until == self.scenario.horizon:
            self.status = "horizon"

    def play(self, seconds: int, speed: int = 1) -> None:
        if seconds < 0 or speed < 0:
            raise ValueError("invalid pacing")
        if seconds and speed:
            self.advance(min(self.scenario.horizon, self.fleet.tick + seconds * speed))
