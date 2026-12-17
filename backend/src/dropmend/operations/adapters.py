"""Normalize a synthetic read-only feed at the same cursor as the fleet."""

import json
import math
from copy import deepcopy
from datetime import datetime, timedelta
from typing import Annotated, Any

from pydantic import Field, NonNegativeInt

from dropmend.world import Record

from .fleet import Fleet, transition
from .ledger import Missing, Observation, Receipt, Scope, State


class Feed(Record):
    minutes: dict[str, dict[str, Annotated[float, Field(gt=0, allow_inf_nan=False)]]]
    seen: dict[str, NonNegativeInt | None]


def normalize(feed: Feed, tick: int) -> dict[str, Any]:
    edges: dict[str, dict[str, Any]] = {}
    nodes = feed.minutes.keys() | {n for row in feed.minutes.values() for n in row}
    for src in sorted(nodes):
        edges[src] = {}
        for dst in sorted(nodes - {src}):
            value = feed.minutes.get(src, {}).get(dst)
            if value is not None and (
                not math.isfinite(value * 60)
                or round(value * 60) <= 0
                or abs(round(value * 60) - value * 60) > 1e-6
            ):
                raise ValueError("expected whole seconds")
            edges[src][dst] = {
                "seconds": None if value is None else round(value * 60),
                "reason": "unreachable" if value is None else None,
            }
    gps = {}
    for v, t in feed.seen.items():
        if t is not None and t > tick:
            raise ValueError("future GPS")
        age = None if t is None else tick - t
        gps[v] = {
            "age_seconds": age,
            "reason": "unknown" if age is None else "stale" if age > 300 else None,
        }
    return {"edges": edges, "gps": gps}


def fixture(f: Fleet) -> Feed:
    return Feed(
        minutes={
            src: {dst: seconds / 60 for dst, seconds in row.items()}
            for src, row in f.travel.items()
        },
        seen={k: v.observed for k, v in f.vehicles.items()},
    )


class RecordedFleet:
    """Read a synthetic supplier's minutes feed plus a contiguous v1 receipt log."""

    def __init__(self, initial: Receipt, feed: Feed, rows: list[dict[str, Any]]):
        fleet = Fleet.reference()
        view = normalize(feed, 0)
        if view["edges"].keys() != fleet.lon_lat.keys():
            raise ValueError("graph does not match depot-v1")
        fleet.travel = {
            a: {
                b: edge["seconds"]
                for b, edge in row.items()
                if edge["seconds"] is not None
            }
            for a, row in view["edges"].items()
        }
        for k, v in fleet.vehicles.items():
            v.observed = feed.seen.get(k)
        self.scope = Scope(owner=initial.owner, run=initial.run, branch=initial.branch)
        self.states = {initial.cursor: State(**initial.model_dump(), fleet=fleet)}
        self.rows = []
        origin = datetime.fromisoformat(fleet.origin.replace("Z", "+00:00"))
        if initial.position != 0 or initial.occurred_at != origin:
            raise Missing("initial snapshot required")
        seen: set[tuple[str, str]] = set()
        sequences: dict[str, int] = {}
        for i, row in enumerate(rows, 1):
            meta = dict(row)
            observation = Observation.model_validate(meta.pop("observation"))
            tick = meta.pop("tick")
            r = Receipt.model_validate_json(json.dumps(meta))
            if (
                r.position != i
                or (observation.source, observation.event_id) in seen
                or observation.source_sequence
                != sequences.get(observation.source, 0) + 1
                or observation.expected_cursor
                not in (None, next(reversed(self.states)))
                or r.cursor in self.states
                or r.event_id != observation.event_id
                or any(
                    meta[key] != value for key, value in self.scope.model_dump().items()
                )
            ):
                raise Missing("snapshot required")
            seen.add((observation.source, observation.event_id))
            sequences[observation.source] = observation.source_sequence
            fleet = transition(fleet, observation.action)
            if fleet.tick != tick or r.occurred_at != origin + timedelta(
                seconds=fleet.tick
            ):
                raise Missing("invalid clock")
            self.states[r.cursor] = State(**r.model_dump(), fleet=fleet)
            self.rows.append(deepcopy(row))

    def state(self, s: Scope, cursor: str | None = None) -> State:
        if s != self.scope:
            raise Missing("scope")
        if cursor is None:
            return next(reversed(self.states.values())).model_copy(deep=True)
        if cursor not in self.states:
            raise Missing("snapshot required")
        return self.states[cursor].model_copy(deep=True)

    def events(self, s: Scope, cursor: str) -> list[dict[str, Any]]:
        return deepcopy(self.rows[self.state(s, cursor).position :])
