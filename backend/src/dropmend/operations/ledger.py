"""One row lock per synthetic branch. Every event includes its immutable post-state."""

import hashlib
import json
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from alembic import command
from alembic.config import Config
from pydantic import Field, PositiveInt
from sqlalchemy import Connection, Engine, text

from dropmend.world import Name, Record

from .fleet import Action, Fleet, transition


def migrate(engine: Engine, revision: str = "head", *, rollback: bool = False) -> None:
    cfg = Config()
    cfg.set_main_option(
        "script_location", str(Path(__file__).resolve().parents[3] / "migrations")
    )
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        (command.downgrade if rollback else command.upgrade)(cfg, revision)


class Conflict(ValueError):
    pass


class Missing(LookupError):
    pass


class Scope(Record):
    owner: Name
    run: Name
    branch: Name = "root"


class Observation(Record):
    event_id: Name = Field(max_length=100)
    source: Name = Field(default="scanner", max_length=60)
    source_sequence: PositiveInt = Field(le=2**63 - 1)
    action: Action
    expected_cursor: str | None = None


class Receipt(Scope):
    cursor: str
    position: int
    event_id: str
    recorded_at: datetime
    occurred_at: datetime


class State(Receipt):
    fleet: Fleet


def fingerprint(payload: str) -> str:
    return hashlib.sha256(payload.encode()).hexdigest()


WHERE = "run_id=:run AND branch=:branch"


def access(c: Connection, s: Scope, *, lock: bool = False) -> int:
    n = c.scalar(
        text(
            "SELECT high_water FROM branches WHERE "
            + WHERE
            + " AND owner_id=:owner"
            + (" FOR UPDATE" if lock else "")
        ),
        s.model_dump(),
    )
    if n is None:
        raise Missing("scope")
    return int(n)


def receipt(s: Scope, row: Any) -> Receipt:
    return Receipt(
        **s.model_dump(),
        cursor=str(row.cursor_id),
        position=row.pos,
        event_id=row.event_id,
        recorded_at=row.recorded_at,
        occurred_at=datetime.fromisoformat(row.fleet["origin"].replace("Z", "+00:00"))
        + timedelta(seconds=row.fleet["tick"]),
    )


def at(
    c: Connection, s: Scope, pos: int | None = None, cursor: str | None = None
) -> State:
    row = c.execute(
        text(
            "SELECT * FROM journal WHERE "
            + WHERE
            + (" AND pos=:pos" if cursor is None else " AND cursor_id=:cursor")
        ),
        dict(**s.model_dump(), pos=pos, cursor=cursor),
    ).first()
    if not row:
        raise Missing("snapshot required")
    return State(**receipt(s, row).model_dump(), fleet=Fleet.model_validate(row.fleet))


def append_event(
    c: Connection, s: Scope, high: int, params: dict[str, Any], fleet: Fleet
) -> Receipt:
    params.update(pos=high + 1, data=fleet.model_dump_json())
    row = c.execute(
        text("""INSERT INTO journal(run_id,branch,pos,cursor_id,source,aggregate_id,seq,event_id,digest,body,fleet,pending)
       VALUES(:run,:branch,:pos,:cursor,:source,:aggregate,:seq,:event,:digest,CAST(:body AS jsonb),CAST(:data AS jsonb),true) RETURNING *"""),
        params,
    ).one()
    c.execute(text("UPDATE branches SET high_water=:pos WHERE " + WHERE), params)
    return receipt(s, row)


def document_checksum(doc: dict[str, Any]) -> str:
    return fingerprint(
        json.dumps(doc, sort_keys=True, separators=(",", ":"), allow_nan=False)
    )


def encode_document(doc: dict[str, Any]) -> str:
    return json.dumps({**doc, "checksum": document_checksum(doc)})


def earned_shares(effect: dict[str, Any]) -> dict[str, Any]:
    """Allocate indivisible paise in approved manifest order, independent of receipt order."""
    if not effect["received"]:
        return {}
    action = effect["action"]
    parcels = action["parcels"]
    received = set(effect["received"])
    if len(received) != len(effect["received"]) or not received.issubset(parcels):
        raise Conflict("invalid receipt manifest")
    share, remainder = divmod(action["pay"], len(parcels))
    return {
        effect["id"] + "/" + k: {
            "driver": action["driver"],
            "effect_id": effect["id"],
            "paise": share + int(i < remainder),
        }
        for i, k in enumerate(parcels)
        if k in received
    }


def recovery_document(c: Connection, s: Scope, fleet: Fleet) -> dict[str, Any] | None:
    # Called under the branch lock, including for ordinary fleet writes.
    params = s.model_dump()
    doc = c.scalar(text("SELECT document FROM recovery WHERE " + WHERE), params)
    count = c.scalar(
        text("SELECT count(*) FROM recovery_requests WHERE " + WHERE), params
    )
    receipts = {
        str(k): str(r)
        for k, r in c.execute(
            text("SELECT effect_id,receipt FROM sandbox_receipts WHERE " + WHERE),
            params,
        )
    }
    if doc is None and not count and not receipts:
        return None
    if not isinstance(doc, dict):
        raise Conflict("missing or invalid recovery document")
    checksum = doc.pop("checksum", None)
    if "schema_version" in doc or checksum is not None:
        if type(doc.get("schema_version")) is not int or doc["schema_version"] != 1:
            raise Conflict("unsupported recovery schema")
        if checksum != document_checksum(doc):
            raise Conflict("recovery checksum mismatch")
    # M14 persisted unversioned documents. Upgrade only a recognizable snapshot.
    try:
        required = {
            "revision",
            "status",
            "locked",
            "effects",
            "history",
            "windows",
            "originals",
            "winner",
            "round",
            "payments",
            "events",
        }
        if (
            not required <= doc.keys()
            or type(doc["locked"]) is not bool
            or not doc["events"]
        ):
            raise Conflict("invalid recovery document")
        if sum(e["role"] != "observation" for e in doc["events"]) != count:
            raise Conflict("incomplete request history")
        effects = doc["effects"]
        if not doc["locked"] and (
            doc["status"] in ("pending", "awaiting_response", "reconcile")
            or doc.get("hold")
            or any(
                e["status"]
                in (
                    "pending",
                    "claimed",
                    "offered",
                    "accepted",
                    "released",
                    "disputed",
                    "uncertain",
                )
                for e in effects.values()
            )
            or any(p.exchange for p in fleet.parcels.values())
        ):
            raise Conflict("unlocked recovery reservation")
        # A sandbox lost reply committed a receipt. Missing evidence after a
        # partial restore must never look like proof that a send failed.
        for event in doc["events"]:
            request = event["request"]
            if (
                request.get("op") == "send"
                and request["outcome"] == "lost"
                and request["effect"] not in receipts
            ):
                raise Conflict("missing committed provider receipt")
        if any(k not in effects for k in receipts):
            raise Conflict("orphan provider receipt")
        for k, e in effects.items():
            if e["receipt"] != receipts.get(k) and e["status"] != "uncertain":
                raise Conflict("inconsistent provider receipt")
        expected = {}
        for effect in effects.values():
            expected.update(earned_shares(effect))
        if doc["payments"] != expected:
            raise Conflict("inconsistent earned compensation")
        unmatched = set(effects)
        for record in [*doc["history"], doc]:
            winner = record["winner"]
            if not winner:
                continue
            option = next(
                o
                for o in record["round"]["options"]
                if o["approval"] == winner["approval"]
            )
            actions = option["actions"] or [{"parcel": option["parcel"]}]
            for k, a in zip(winner["effect_ids"], actions, strict=True):
                unmatched.remove(k)
                if (
                    effects[k]["decision"] != winner["decision_id"]
                    or effects[k]["action"] != a
                ):
                    raise Conflict("inconsistent approved action")
        if unmatched:
            raise Conflict("effect without approval")
    except (AttributeError, KeyError, TypeError, StopIteration, ValueError) as exc:
        raise Conflict("inconsistent recovery evidence") from exc
    doc["schema_version"] = 1
    return doc


class Ledger:
    def __init__(self, engine: Engine):
        self.engine = engine

    def create(self, owner: str) -> Scope:
        s = Scope(run=str(uuid4()), owner=owner)
        data = Fleet.reference().model_dump_json()
        params = dict(
            **s.model_dump(), data=data, digest=fingerprint(data), cursor=uuid4()
        )
        with self.engine.begin() as c:
            c.execute(
                text(
                    "INSERT INTO branches(run_id,branch,owner_id,scenario) VALUES(:run,:branch,:owner,:digest)"
                ),
                params,
            )
            c.execute(
                text("""INSERT INTO journal(run_id,branch,pos,cursor_id,source,aggregate_id,seq,event_id,digest,body,fleet,pending)
            VALUES(:run,:branch,0,:cursor,'system','fleet',0,'initial',:digest,'{}',CAST(:data AS jsonb),false)"""),
                params,
            )
        return s

    def state(self, s: Scope, cursor: str | None = None) -> State:
        with self.engine.begin() as c:
            return at(c, s, access(c, s), cursor)

    def submit(
        self,
        s: Scope,
        e: Observation,
        *,
        replay_only: bool = False,
        on_interrupt: Callable[[Connection, Scope, Observation], None] | None = None,
    ) -> Receipt:
        payload = e.model_dump_json()
        params = dict(
            **s.model_dump(),
            source=e.source,
            aggregate="fleet",
            seq=e.source_sequence,
            event=e.event_id,
            body=payload,
            digest=fingerprint(payload),
            cursor=uuid4(),
        )
        stream = WHERE + " AND source=:source AND aggregate_id=:aggregate"
        with self.engine.begin() as c:
            high = access(c, s, lock=True)
            old = c.execute(
                text(
                    "SELECT * FROM journal WHERE "
                    + stream
                    + " AND (event_id=:event OR seq=:seq)"
                ),
                params,
            ).first()
            if replay_only and (
                e.source == "recovery"
                or e.action.kind == "extend"
                or not old
                or old.digest != params["digest"]
            ):
                raise PermissionError("physical confirmation required")
            if old:
                if old.digest == params["digest"]:
                    return receipt(s, old)
                c.execute(
                    text(
                        "INSERT INTO quarantine(run_id,branch,body) VALUES(:run,:branch,CAST(:body AS jsonb))"
                    ),
                    params,
                )
                problem = "event mismatch"
            elif (
                e.expected_cursor is None
                and c.scalar(text("SELECT 1 FROM gaps WHERE " + stream), params)
            ) or e.source_sequence != c.scalar(
                text(
                    "SELECT coalesce(max(seq),0)::numeric+1 FROM journal WHERE "
                    + stream
                ),
                params,
            ):
                c.execute(
                    text(
                        "INSERT INTO gaps VALUES(:run,:branch,:source,:aggregate) ON CONFLICT DO NOTHING"
                    ),
                    params,
                )
                problem = "fresh snapshot required"
            else:
                before = at(c, s, high)
                if e.expected_cursor is not None and e.expected_cursor != before.cursor:
                    raise Conflict("stale revision")
                if e.expected_cursor:
                    c.execute(text("DELETE FROM gaps WHERE " + stream), params)
                if e.source == "recovery" or e.action.kind == "extend":
                    raise Conflict("reserved event source")
                if e.action.kind == "observe" and not e.expected_cursor:
                    raise Conflict("current snapshot required")
                doc = (
                    recovery_document(c, s, before.fleet)
                    if c.scalar(text("SELECT to_regclass('recovery')"))
                    else None
                )
                held = doc is not None and doc["locked"]
                if held and (
                    e.action.kind not in ("breakdown", "absent") or on_interrupt is None
                ):
                    raise Conflict("recovery holds active")
                fleet = transition(before.fleet, e.action)
                result = append_event(c, s, high, params, fleet)
                if held and on_interrupt is not None:
                    on_interrupt(c, s, e)
                return result
        # Persist quarantine and gaps even when the caller receives a conflict.
        raise Conflict(problem)

    def events(self, s: Scope, cursor: str) -> list[dict[str, Any]]:
        with self.engine.begin() as c:
            high = access(c, s)
            start = at(c, s, cursor=cursor).position
            rows = c.execute(
                text(
                    "SELECT * FROM journal WHERE "
                    + WHERE
                    + " AND pos>:start AND pos<=:high ORDER BY pos"
                ),
                dict(**s.model_dump(), start=start, high=high),
            ).all()
            if len(rows) != high - start:
                raise Missing("snapshot required")
            return [
                dict(
                    **receipt(s, r).model_dump(mode="json"),
                    observation=r.body,
                    tick=r.fleet["tick"],
                )
                for r in rows
            ]

    def pending(self, s: Scope) -> list[tuple[Receipt, Observation]]:
        with self.engine.begin() as c:
            access(c, s)
            return [
                (receipt(s, r), Observation.model_validate(r.body))
                for r in c.execute(
                    text(
                        "SELECT * FROM journal WHERE "
                        + WHERE
                        + " AND pending ORDER BY pos"
                    ),
                    s.model_dump(),
                )
            ]

    def ack(self, s: Scope, cursor: str) -> None:
        with self.engine.begin() as c:
            access(c, s)
            if not c.execute(
                text(
                    "UPDATE journal SET pending=false WHERE "
                    + WHERE
                    + " AND cursor_id=:cursor RETURNING pos"
                ),
                dict(**s.model_dump(), cursor=cursor),
            ).first():
                raise Missing("unknown effect")
