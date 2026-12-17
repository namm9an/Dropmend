"""Local v1 operations API. Tokens and mode are installed by the server."""

import json
import os
from collections.abc import Callable
from contextlib import nullcontext
from typing import Any, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy import create_engine

from dropmend.world import Record, unique_properties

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
from .recovery import workflow
from .recovery.proposals import Report, propose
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
    ledger: Ledger | RecordedFleet,
    tokens: dict[str, str],
    *,
    read_only: bool = False,
    roles: dict[str, tuple[str, str]] | None = None,
) -> FastAPI:
    api = FastAPI(title="Dropmend reference operations", version="1")

    def actor(authorization: str = Header("")) -> str:
        token = authorization.removeprefix("Bearer ")
        if not authorization.startswith("Bearer ") or not token or token not in tokens:
            raise HTTPException(401, "operator required")
        return tokens[token]

    def identity(authorization: str = Header("")) -> tuple[str, str]:
        actor(authorization)
        if roles is None:
            return ("fixture", "fixture")
        return roles.get(authorization.removeprefix("Bearer "), ("none", ""))

    def scope(
        run: UUID,
        x_branch_id: str = Header(pattern=r"^[a-zA-Z0-9_-]{1,64}$"),
        owner: str = Depends(actor),
    ) -> Scope:
        return Scope(run=str(run), branch=x_branch_id, owner=owner)

    read_only = read_only or isinstance(ledger, RecordedFleet)

    def operator(
        s: Scope = Depends(scope), user: tuple[str, str] = Depends(identity)
    ) -> Scope:
        if user[0] not in ("fixture", "dispatcher", "reviewer"):
            raise HTTPException(403, "role")
        return s

    def write(user: tuple[str, str] = Depends(identity)) -> Ledger:
        if user[0] not in ("fixture", "dispatcher"):
            raise HTTPException(403, "read only")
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
    def state(
        cursor: UUID | None = None,
        s: Scope = Depends(operator),
        user: tuple[str, str] = Depends(identity),
    ) -> dict[str, Any]:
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
                "write": not read_only and user[0] != "reviewer",
                "external_dispatch": False,
                "units": "seconds",
            },
        )

    @api.post(base + "/observations")
    def submit(
        body: Observation,
        s: Scope = Depends(operator),
        user: tuple[str, str] = Depends(identity),
        writer: Ledger = Depends(write),
    ) -> Receipt:
        try:
            replay_only = user[0] != "fixture" and body.action.kind not in (
                "load",
                "observe",
                "breakdown",
                "absent",
                "cancel",
                "close",
            )
            return writer.submit(
                s, body, replay_only=replay_only, on_interrupt=workflow.interrupt
            )
        except PermissionError as exc:
            raise HTTPException(403, "physical confirmation required") from exc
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
    def events(cursor: UUID, s: Scope = Depends(operator)) -> StreamingResponse:
        try:
            rows = ledger.events(s, str(cursor))
        except Missing as exc:
            raise HTTPException(404 if str(exc) == "scope" else 410, str(exc)) from exc
        return StreamingResponse(
            (f"id: {r['cursor']}\ndata: {json.dumps(r)}\n\n" for r in rows),
            media_type="text/event-stream",
        )

    @api.get(base + "/export")
    def export(s: Scope = Depends(operator)) -> dict[str, Any]:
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

    def replay_call(
        call: Callable[[], dict[str, Any]], *, heavy: bool = True
    ) -> dict[str, Any]:
        try:
            with store.work_slot() if heavy else nullcontext():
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
        request: store.Fork,
        s: Scope = Depends(operator),
        db: Ledger = Depends(write),
        key: str | None = Header(
            default=None,
            alias="Idempotency-Key",
            min_length=1,
            max_length=100,
            pattern=r"^\S+$",
        ),
    ) -> dict[str, Any]:
        return replay_call(lambda: store.fork(db, s, request, key))

    @api.post(base + "/advance")
    def advance(
        request: store.Advance,
        s: Scope = Depends(operator),
        db: Ledger = Depends(write),
    ) -> dict[str, Any]:
        return replay_call(lambda: store.advance(db, s, request))

    @api.get(base + "/replay")
    def replay(
        cursor: UUID, s: Scope = Depends(operator), db: Ledger = Depends(reader)
    ) -> dict[str, Any]:
        return replay_call(lambda: store.read(db, s, cursor))

    @api.get(base + "/comparison")
    def comparison(
        cursor: UUID,
        other: str,
        other_cursor: UUID,
        s: Scope = Depends(operator),
        db: Ledger = Depends(reader),
    ) -> dict[str, Any]:
        return replay_call(lambda: store.comparison(db, s, cursor, other, other_cursor))

    @api.post(base + "/recovery/preview")
    def preview(
        body: Report,
        s: Scope = Depends(scope),
        user: tuple[str, str] = Depends(identity),
    ) -> dict[str, Any]:
        if user[0] not in ("reviewer", "dispatcher", "fixture"):
            raise HTTPException(403, "role")

        def build() -> dict[str, Any]:
            result = (
                workflow.preview(ledger, s, body)
                if isinstance(ledger, Ledger)
                else propose(ledger.state(s), body, 1, {})
            )
            result.update(status="manual_handoff", authority="advice only")
            return result

        return replay_call(build)

    @api.get(base + "/recovery")
    def recovery(
        s: Scope = Depends(scope),
        user: tuple[str, str] = Depends(identity),
        cursor: UUID | None = None,
    ) -> dict[str, Any]:
        if user[0] not in ("reviewer", "dispatcher", "worker", "driver", "receiver"):
            raise HTTPException(403, "role")
        try:
            return workflow.read(reader(), s, str(cursor) if cursor else None, user)
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except Missing as exc:
            raise HTTPException(404 if str(exc) == "scope" else 410, str(exc)) from exc

    @api.post(base + "/recovery")
    def command(
        body: workflow.Command,
        key: str = Header(
            alias="Idempotency-Key", min_length=1, max_length=100, pattern=r"^\S+$"
        ),
        s: Scope = Depends(scope),
        user: tuple[str, str] = Depends(identity),
    ) -> dict[str, Any]:
        if read_only:
            raise HTTPException(403, "manual_handoff")
        return replay_call(
            lambda: workflow.execute(reader(), s, *user, key, body),
            heavy=isinstance(body, (Report, workflow.Reply)),
        )

    return api


def valid_token(token: str) -> bool:
    return bool(token) and token.isascii() and token.isprintable() and " " not in token


def local() -> FastAPI:
    token = os.environ.get("DROPMEND_TOKEN", "")
    if not valid_token(token):
        raise RuntimeError("DROPMEND_TOKEN required")
    roles = {token: ("dispatcher", "local")}
    try:
        extra = json.loads(
            os.getenv("DROPMEND_RECOVERY_ACTORS", "{}"),
            object_pairs_hook=unique_properties,
        )
        if not isinstance(extra, dict):
            raise TypeError
        for key, pair in extra.items():
            if (
                key in roles
                or not valid_token(key)
                or not isinstance(pair, list)
                or len(pair) != 2
            ):
                raise ValueError
            role, actor = pair
            if (
                role not in ("dispatcher", "reviewer", "worker", "driver", "receiver")
                or not isinstance(actor, str)
                or not actor.isprintable()
                or not actor.strip()
                or actor.strip() != actor
                or (role == "driver" and actor not in ("A", "B", "C"))
                or (role == "receiver" and actor not in ("Gate", "Market"))
            ):
                raise ValueError
            roles[key] = (role, actor)
    except (ValueError, TypeError, RecursionError):
        raise RuntimeError("Invalid DROPMEND_RECOVERY_ACTORS") from None
    return create_app(
        Ledger(create_engine(os.environ["DROPMEND_DATABASE_URL"])),
        dict.fromkeys(roles, "dispatcher"),
        roles=roles,
    )


if __name__ == "__main__":
    migrate(create_engine(os.environ["DROPMEND_DATABASE_URL"]))
