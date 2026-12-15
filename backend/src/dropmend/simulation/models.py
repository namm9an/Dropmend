"""Versioned simulation inputs. Only visible facts enter the decision projection."""

import hashlib
import json
from typing import Literal

from pydantic import Field, NonNegativeInt, PositiveInt, model_validator

from dropmend.operations.fleet import Action, Fleet
from dropmend.world import Name, Record


def canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value: object) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


class Scenario(Record):
    horizon: PositiveInt = Field(le=604800)
    seed: NonNegativeInt = 0
    trial: NonNegativeInt = 0
    jitter: NonNegativeInt = Field(default=0, le=300)
    work_seconds: PositiveInt = 20
    ack_seconds: PositiveInt = 5
    unfinished_paise: NonNegativeInt = 85000

    def draw(
        self, stream: Literal["traffic", "service", "outage", "planning"], key: str
    ) -> int:
        return int(digest([self.seed, self.trial, stream, key])[:16], 16) % (
            self.jitter + 1
        )


class Fact(Record):
    vehicle: Name
    revision: NonNegativeInt
    category: Name
    source: Name
    occurred: NonNegativeInt
    since: NonNegativeInt
    text: str = Field(min_length=1, max_length=500)
    severity: Literal["watch", "risk", "blocked"] = "watch"

    @model_validator(mode="after")
    def interval(self) -> "Fact":
        if self.since > self.occurred:
            raise ValueError("reversed evidence interval")
        return self


class Event(Record):
    tick: NonNegativeInt
    key: Name = Field(max_length=128)
    kind: Literal[
        "action",
        "sample",
        "report",
        "timer",
        "request",
        "approve",
        "finish",
        "expire",
        "work",
        "ack",
    ] = "action"
    action: Action | None = None
    fact: Fact | None = None
    ref: Name | None = None
    expires: PositiveInt | None = None

    @model_validator(mode="after")
    def fields(self) -> "Event":
        for present, kinds in [
            (self.action is not None, ("action", "request", "finish")),
            (self.fact is not None, ("report",)),
            (self.ref is not None, ("approve", "work", "ack", "finish")),
            (self.expires is not None, ("request",)),
        ]:
            if present != (self.kind in kinds):
                raise ValueError("invalid event fields")
        if self.fact and self.fact.occurred > self.tick:
            raise ValueError("future evidence")
        if self.expires and self.expires <= self.tick:
            raise ValueError("expired request")
        return self

    @property
    def priority(self) -> int:
        if self.kind == "action" and self.action:
            if self.action.kind in ("breakdown", "absent", "close", "cancel"):
                return 0
            if self.action.kind in ("receive", "restore", "return"):
                return 1
        return {
            "finish": 1,
            "ack": 1,
            "expire": 2,
            "report": 3,
            "timer": 3,
            "sample": 5,
        }.get(self.kind, 4)

    @property
    def order(self) -> tuple[int, int, str]:
        return self.tick, self.priority, self.key

    def __lt__(self, other: "Event") -> bool:
        return self.order < other.order


class Incident(Record):
    facts: dict[str, Fact]
    severity: str
    ambiguous: bool = False

    def matches(self, fact: Fact) -> bool:
        return any(
            (fact.vehicle, fact.revision, fact.category)
            == (f.vehicle, f.revision, f.category)
            and fact.since <= f.occurred
            and f.since <= fact.occurred
            for f in self.facts.values()
        )


def correlate(incidents: dict[str, Incident], key: str, fact: Fact) -> None:
    matches = [i for i in incidents.values() if i.matches(fact)]
    if len(matches) != 1:
        incidents[key] = Incident(
            facts={key: fact}, severity=fact.severity, ambiguous=bool(matches)
        )
        return
    incident = matches[0]
    incident.facts[key] = fact
    incident.severity = max(
        (f.severity for f in incident.facts.values()),
        key=("watch", "risk", "blocked").index,
    )


class Decision(Record):
    tick: int
    cursor: int
    visible: str
    action: Action
    expires: int
    result: str = "pending"
    candidate_hash: str | None = None

    def evaluate(self) -> None:
        from dropmend.operations.fleet import transition

        # This control tests a supplied action against the admitted world only.
        view = json.loads(self.visible)
        try:
            transition(Fleet.model_validate(view["fleet"]), self.action)
            self.result = "ready"
        except ValueError as exc:
            self.result = str(exc)
        self.candidate_hash = digest(
            [self.visible, self.action.model_dump(), self.result]
        )


def projection(
    fleet: Fleet, incidents: dict[str, Incident], busy: dict[str, str]
) -> str:
    return canonical(
        {
            "fleet": fleet.model_dump(),
            "incidents": {k: i.model_dump() for k, i in incidents.items()},
            "busy": busy,
        }
    )


class Entry(Record):
    event: Event
    tick: int
    priority: int
    key: str
    result: str
    event_hash: str
    state_hash: str
