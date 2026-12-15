"""Local v1 operations API. Tokens and mode are installed by the server."""

import json
import os
from collections.abc import Callable
from typing import Any, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy import create_engine

from dropmend.world import Record

from .operations.adapters import RecordedFleet, fixture, normalize
from .operations.fleet import Fleet, Load, generate
from .operations.ledger import (
    Conflict,
    Ledger,
    Missing,
    Observation,
    Receipt,
    Scope,
    State,
    fingerprint,
    migrate,
)
from .simulation import store


class Create(Record):
    scenario: Literal["depot-v1"]


class Snapshot(State):
    free: dict[str, Load]
    unassigned: dict[str, str]
    capabilities: dict[str, str | bool]
    gps: dict[str, dict[str, int | str | None]]
    edges: dict[str, dict[str, dict[str, int | str | None]]]


def create_app(
    ledger: Ledger | RecordedFleet, tokens: dict[str, str], *, read_only: bool = False
) -> FastAPI:
    api = FastAPI(title="Dropmend reference operations", version="1")

    def actor(authorization: str = Header("")) -> str:
        token = authorization.removeprefix("Bearer ")
        if not authorization.startswith("Bearer ") or not token or token not in tokens:
            raise HTTPException(401, "operator required")
        return tokens[token]

    def scope(
        run: UUID,
        x_branch_id: str = Header(pattern=r"^[a-zA-Z0-9_-]{1,64}$"),
        owner: str = Depends(actor),
    ) -> Scope:
        return Scope(run=str(run), branch=x_branch_id, owner=owner)

    read_only = read_only or isinstance(ledger, RecordedFleet)

    def write() -> Ledger:
        if read_only or not isinstance(ledger, Ledger):
            raise HTTPException(403, "manual_handoff")
        return ledger

    @api.post("/v1/runs", status_code=201)
    def create(
        body: Create, owner: str = Depends(actor), writer: Ledger = Depends(write)
    ) -> dict[str, str]:
        s = writer.create(owner)
        return {
            "run": s.run,
            "branch": s.branch,
            "scenario_digest": fingerprint(Fleet.reference().model_dump_json()),
        }

    base = "/v1/runs/{run}"

    @api.get(base + "/state", response_model=Snapshot)
    def state(cursor: UUID | None = None, s: Scope = Depends(scope)) -> dict[str, Any]:
        try:
            snap = ledger.state(s, str(cursor) if cursor else None)
        except Missing as exc:
            raise HTTPException(404 if str(exc) == "scope" else 410, str(exc)) from exc
        f = snap.fleet
        return dict(
            **snap.model_dump(),
            **normalize(fixture(f), f.tick),
            free={k: f.free(k) for k in f.vehicles},
            unassigned=f.unassigned(),
            capabilities={
                "write": not read_only,
                "external_dispatch": False,
                "units": "seconds",
            },
        )

    @api.post(base + "/observations")
    def submit(
        body: Observation, s: Scope = Depends(scope), writer: Ledger = Depends(write)
    ) -> Receipt:
        try:
            return writer.submit(s, body)
        except Missing as exc:
            raise HTTPException(404, "scope") from exc
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @api.get(
        base + "/events",
        response_class=StreamingResponse,
        responses={200: {"content": {"text/event-stream": {}}}},
    )
    def events(cursor: UUID, s: Scope = Depends(scope)) -> StreamingResponse:
        try:
            rows = ledger.events(s, str(cursor))
        except Missing as exc:
            raise HTTPException(404 if str(exc) == "scope" else 410, str(exc)) from exc
        return StreamingResponse(
            (f"id: {r['cursor']}\ndata: {json.dumps(r)}\n\n" for r in rows),
            media_type="text/event-stream",
        )

    @api.get(base + "/export")
    def export(s: Scope = Depends(scope)) -> dict[str, Any]:
        try:
            snap = ledger.state(s)
        except Missing as exc:
            raise HTTPException(404, "scope") from exc
        routes, reasons = generate(snap.fleet)
        return {
            "run": s.run,
            "branch": s.branch,
            "cursor": snap.cursor,
            "routes": routes,
            "unassigned": reasons,
            "mode": "manual_handoff",
        }

    def replay_call(call: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        try:
            return call()
        except Missing as exc:
            raise HTTPException(404, "scope or cursor") from exc
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    def reader() -> Ledger:
        if not isinstance(ledger, Ledger):
            raise HTTPException(404, "no stored branches")
        return ledger

    @api.post(base + "/forks", status_code=201)
    def fork(
        request: store.Fork, s: Scope = Depends(scope), db: Ledger = Depends(write)
    ) -> dict[str, Any]:
        return replay_call(lambda: store.fork(db, s, request))

    @api.post(base + "/advance")
    def advance(
        request: store.Advance, s: Scope = Depends(scope), db: Ledger = Depends(write)
    ) -> dict[str, Any]:
        return replay_call(lambda: store.advance(db, s, request))

    @api.get(base + "/replay")
    def replay(
        cursor: UUID, s: Scope = Depends(scope), db: Ledger = Depends(reader)
    ) -> dict[str, Any]:
        return replay_call(lambda: store.read(db, s, cursor))

    @api.get(base + "/comparison")
    def comparison(
        cursor: UUID,
        other: str,
        other_cursor: UUID,
        s: Scope = Depends(scope),
        db: Ledger = Depends(reader),
    ) -> dict[str, Any]:
        return replay_call(lambda: store.comparison(db, s, cursor, other, other_cursor))

    return api


def local() -> FastAPI:
    token = os.environ["DROPMEND_TOKEN"]
    if not token.strip():
        raise RuntimeError("DROPMEND_TOKEN required")
    return create_app(
        Ledger(create_engine(os.environ["DROPMEND_DATABASE_URL"])),
        {token: "dispatcher"},
    )


if __name__ == "__main__":
    migrate(create_engine(os.environ["DROPMEND_DATABASE_URL"]))
