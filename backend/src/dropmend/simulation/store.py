"""Append-only checkpoints. Simulation branches are never writable ledger branches."""

from collections.abc import Iterator
from contextlib import contextmanager
from threading import BoundedSemaphore
from typing import Any, Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Connection, text

from dropmend.operations.ledger import Conflict, Ledger, Missing, Scope

from .engine import Replay
from .models import Event, Scenario, digest
from .outcome import compare, summarize

MAX_BYTES = 8 * 1024 * 1024
_slots = BoundedSemaphore(2)


@contextmanager
def work_slot() -> Iterator[None]:
    if not _slots.acquire(blocking=False):
        raise HTTPException(503, "local work limit", headers={"Retry-After": "1"})
    try:
        yield
    finally:
        _slots.release()


class Fork(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cursor: UUID
    scenario: Scenario | None = None
    mode: Literal["simulation", "shadow"] | None = None


class Advance(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cursor: UUID
    until: int = Field(strict=True, ge=0)
    budget: int = Field(strict=True, ge=1, le=1000, default=1000)
    events: list[Event] = Field(default_factory=list, max_length=256)


def load(c: Connection, s: Scope, cursor: UUID) -> Replay:
    row = c.execute(
        text("""SELECT CASE WHEN octet_length(checkpoint)<=:limit THEN checkpoint END AS checkpoint FROM replay_states
        WHERE run_id=:run AND branch=:branch AND owner_id=:owner AND cursor_id=:cursor"""),
        dict(**s.model_dump(), cursor=cursor, limit=MAX_BYTES),
    ).first()
    if not row:
        raise Missing("replay scope or cursor")
    if row.checkpoint is None:
        raise HTTPException(413, "checkpoint exceeds local limit")
    sim = Replay.restore(row.checkpoint)
    if sim.branch != s.branch:
        raise Conflict("invalid scope")
    return sim


def view(sim: Replay, cursor: UUID) -> dict[str, Any]:
    outcome = (
        summarize(sim)
        if sim.status != "failed"
        else {"status": "failed", "quarantined": True}
    )
    return {
        "cursor": str(cursor),
        "branch": sim.branch,
        "digest": sim.digest(),
        "parent": sim.parent_hash,
        "tick": sim.fleet.tick,
        "outcome": outcome,
        "state_hash": sim.state_hash(),
        "outcome_hash": digest(outcome),
        "input_hash": sim.input_hash(),
        "manifest": sim.manifest,
        "fleet": sim.fleet.model_dump(),
        "log": [e.model_dump() for e in sim.log],
        "incidents": {k: v.model_dump() for k, v in sim.incidents.items()},
        "decisions": {
            k: {
                "tick": j.tick,
                "cursor": j.cursor,
                "candidate_hash": j.candidate_hash,
                "result": j.result,
            }
            for k, j in sim.jobs.items()
        },
    }


def save(
    c: Connection,
    s: Scope,
    sim: Replay,
    source: UUID,
    request_hash: str | None = None,
    *,
    fork_cursor: UUID | None = None,
) -> dict[str, Any]:
    cursor = fork_cursor or uuid4()
    checkpoint = sim.checkpoint()
    if len(checkpoint.encode()) > MAX_BYTES:
        raise HTTPException(413, "checkpoint exceeds local limit")
    added = c.scalar(
        text("""INSERT INTO replay_states(run_id,branch,owner_id,cursor_id,previous,checkpoint,request_hash)
        VALUES(:run,:child,:owner,:cursor,:source,:data,:request_hash) ON CONFLICT DO NOTHING RETURNING cursor_id"""),
        dict(
            **s.model_dump(),
            child=sim.branch,
            cursor=cursor,
            source=source,
            data=checkpoint,
            request_hash=request_hash,
        ),
    )
    if added is None:
        child_scope = s.model_copy(update={"branch": sim.branch})
        existing = c.scalar(
            text("""SELECT cursor_id FROM replay_states WHERE run_id=:run
            AND branch=:branch AND owner_id=:owner AND previous=:source AND request_hash=:request_hash"""),
            dict(**child_scope.model_dump(), source=source, request_hash=request_hash),
        )
        if existing:
            return view(load(c, child_scope, existing), existing)
        raise Conflict("cursor already advanced")
    return view(sim, cursor)


def fork(
    ledger: Ledger, s: Scope, request: Fork, key: str | None = None
) -> dict[str, Any]:
    # A scoped key selects the first cursor as well as the branch. Concurrent
    # retries collide on the primary key even when they change parent cursor.
    token = digest(["fork", s.model_dump(), key]) if key else None
    branch = token[:32] if token else uuid4().hex
    first = UUID(hex=token[32:]) if token else None
    request_hash = digest(request.model_dump(mode="json")) if token else None
    if s.branch == "root":
        state = ledger.state(s, str(request.cursor))
        if request.scenario is None:
            raise ValueError("scenario required")
        parent = Replay.start(
            state.fleet, request.scenario, [], mode=request.mode or "simulation"
        )
        parent.manifest["root_cursor"] = state.cursor
        parent.manifest["run"] = s.run
        child = parent.fork(branch)
        with ledger.engine.begin() as c:
            return save(c, s, child, request.cursor, request_hash, fork_cursor=first)
    with ledger.engine.begin() as c:
        parent = load(c, s, request.cursor)
        if request.scenario is not None or request.mode not in (None, parent.mode):
            raise ValueError("inherit recorded mode and scenario")
        return save(
            c, s, parent.fork(branch), request.cursor, request_hash, fork_cursor=first
        )


def advance(ledger: Ledger, s: Scope, request: Advance) -> dict[str, Any]:
    with ledger.engine.begin() as c:
        sim = load(c, s, request.cursor)
        for event in request.events:
            sim.schedule(event)
        try:
            sim.advance(request.until, budget=request.budget)
        except Exception as exc:
            if sim.status != "failed":
                raise
            # Retain the last consistent state, never partial effects from a failed step.
            failure = sim.manifest["failure"]
            sim = load(c, s, request.cursor)
            sim.manifest["failure"] = failure
            sim.status = "failed"
            sim.manifest["error"] = type(exc).__name__
        return save(c, s, sim, request.cursor, digest(request.model_dump(mode="json")))


def read(ledger: Ledger, s: Scope, cursor: UUID) -> dict[str, Any]:
    with ledger.engine.connect() as c:
        return view(load(c, s, cursor), cursor)


def comparison(
    ledger: Ledger, s: Scope, cursor: UUID, other: str, other_cursor: UUID
) -> dict[str, Any]:
    with ledger.engine.connect() as c:
        return compare(
            load(c, s, cursor),
            load(c, s.model_copy(update={"branch": other}), other_cursor),
        )
