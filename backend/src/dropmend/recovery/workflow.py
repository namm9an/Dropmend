"""Durable recovery round for the branch-serialized local simulator."""

import json
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import Field, PositiveInt
from sqlalchemy import Connection, text

from dropmend.operations.fleet import Action, transition
from dropmend.operations.ledger import (
    WHERE,
    Ledger,
    Missing,
    Observation,
    Scope,
    State,
    access,
    append_event,
    at,
    earned_shares,
    encode_document,
    fingerprint,
    recovery_document,
)
from dropmend.simulation.models import digest
from dropmend.world import Name, Record, Text

from .evidence import ADJUSTMENTS, compensation, evidence, reconnect
from .proposals import POLICY, Data, Report, propose
from .validation import _slot


class Decision(Record):
    op: Literal["decide"]
    round_id: Name
    revision: PositiveInt
    proposal_digest: Name
    policy_version: Name
    disposition: Literal["approve", "reject", "revise"]
    reason: Text = Field(default="", max_length=300)


class Tick(Record):
    op: Literal["tick"]
    seconds: PositiveInt = Field(le=86400)


class Relay(Record):
    op: Literal["claim", "send", "lookup"]
    effect: Name
    generation: PositiveInt | None = None
    outcome: Literal["ok", "lost", "unknown", "reject"] = "ok"


class Resolve(Record):
    op: Literal["resolve"]
    effect: Name
    generation: PositiveInt
    applied: bool
    evidence: Name = Field(max_length=120)


def lease_time(c: Connection) -> float:
    return float(c.scalar(text("SELECT extract(epoch FROM clock_timestamp())")))


class Attest(Record):
    op: Literal["attest"]
    effect: Name
    kind: Literal[
        "accept",
        "reject",
        "release",
        "receive",
        "restore",
        "dispute",
        "depart",
        "move",
        "deliver",
    ]
    items: list[Name] = Field(default_factory=list, max_length=16)
    node: Name | None = None


class Reply(Record):
    op: Literal["reply"]
    effect: Name
    until: PositiveInt | None = Field(default=None, le=86400)


class Review(Record):
    op: Literal["review"]
    round_id: Name
    cursor: Name
    evidence: Name = Field(max_length=120)


MAX_PAISE = 2**53 - 1


class Expense(Record):
    op: Literal["expense"]
    decision_id: Name
    reference: Name = Field(max_length=120)
    category: Literal["fuel", "toll", "carrier", "handling"]
    paise: int = Field(ge=0, le=MAX_PAISE)


class Adjust(Record):
    op: Literal["adjust"]
    effect: Name
    parcel: Name
    version: int = Field(ge=0)
    action: Literal["dispute", "release", "reverse", "pay"]
    evidence: Name = Field(max_length=120)


Command = Annotated[
    Report
    | Decision
    | Tick
    | Relay
    | Resolve
    | Attest
    | Reply
    | Review
    | Expense
    | Adjust,
    Field(discriminator="op"),
]


def require(ok: bool, reason: str, **details: Any) -> None:
    if not ok:
        raise HTTPException(
            409,
            {
                "code": reason,
                "next_action": {
                    "expired": "request_fresh_proposal",
                    "stale": "refresh_and_replan",
                    "round_closed": "inspect_current_round",
                }.get(reason, "refresh"),
                "retryable": False,
                **details,
            },
        )


def allowed(role: str, msg: Command) -> None:
    needed = (
        "worker"
        if isinstance(msg, Relay)
        else "driver"
        if isinstance(msg, Attest)
        else "receiver"
        if isinstance(msg, Reply)
        else "dispatcher"
    )
    if role != needed:
        raise HTTPException(403, "role")


def load(c: Connection, s: Scope, state: State) -> Data:
    return recovery_document(c, s, state.fleet) or {
        "schema_version": 1,
        "revision": 0,
        "status": "idle",
        "locked": False,
        "effects": {},
        "history": [],
        "windows": {},
        "originals": {},
        "winner": None,
        "round": None,
        "payments": {},
        "events": [],
    }


def read(db: Ledger, s: Scope, cursor: str | None, user: tuple[str, str]) -> Data:
    with db.engine.begin() as c:
        state = at(c, s, access(c, s, lock=True))
        doc = load(c, s, state)
        if cursor:
            at(c, s, cursor=cursor)
        role, actor = user
        if role == "driver" and actor not in state.fleet.vehicles:
            raise HTTPException(403, "unknown driver")
        if role not in ("dispatcher", "reviewer"):
            subset = {
                k: x
                for k, x in doc["effects"].items()
                if role == "worker"
                or (
                    role == "driver"
                    and actor in (x["action"].get("driver"), x.get("sender"))
                )
                or (role == "receiver" and x.get("receiver") == actor)
            }
            result: Data = {"tick": state.fleet.tick, "effects": subset}
            if role == "driver":
                result["resume"] = reconnect(doc, state, actor)
            return result
        doc.update(evidence(doc, state))
        if doc["round"]:
            doc["approval_current"] = (
                doc["status"] == "proposed"
                and doc["round"]["evidence"]["cursor"] == state.cursor
                and state.fleet.tick < doc["round"]["expiry"]
                and doc["round"]["policy"] == POLICY
            )
            deadlines = [doc["round"]["expiry"]]
            if doc.get("hold"):
                deadlines.append(doc["hold"]["until"])
            doc["time_left_seconds"] = (
                max(0, min(deadlines) - state.fleet.tick)
                if doc["status"] in ("proposed", "pending", "awaiting_response")
                or (doc["status"] == "reconcile" and doc.get("hold"))
                else 0
            )
        affected = doc.get("affected", [])
        parcels = state.fleet.parcels
        outcome = {
            "unresolved": [k for k in affected if parcels[k].status != "delivered"],
            "custody": {k: parcels[k].holder for k in affected},
            "paid_paise": sum(x["paise"] for x in doc["payments"].values()),
            "observed_savings": None,
            "round_id": doc["round"]["round_id"] if doc["round"] else None,
        }
        return {
            **doc,
            "outcome": outcome,
            "cursor": state.cursor,
            "tick": state.fleet.tick,
        }


def preview(db: Ledger, s: Scope, msg: Report) -> Data:
    with db.engine.begin() as c:
        state = at(c, s, access(c, s, lock=True))
        d = load(c, s, state)
    return propose(
        state, msg, d["revision"] + 1, d["windows"], d["originals"], d["payments"]
    )


class Session:
    def __init__(self, c: Connection, s: Scope, actor: str):
        self.c = c
        self.scope = s
        self.actor = actor
        self.state = at(c, s, access(c, s, lock=True))
        self.doc = load(c, s, self.state)
        self.extension: Action | None = None

    @property
    def now(self) -> int:
        return self.state.fleet.tick

    def apply(self, a: Action, staged: State | None = None) -> None:
        f = transition(self.state.fleet, a)
        seq = self.c.scalar(
            text(
                "SELECT coalesce(max(seq),0)+1 FROM journal WHERE "
                + WHERE
                + " AND source='recovery'"
            ),
            self.scope.model_dump(),
        )
        e = Observation(
            source="recovery",
            event_id=staged.event_id if staged else str(uuid4()),
            source_sequence=seq,
            expected_cursor=self.state.cursor,
            action=a,
        )
        body = e.model_dump_json()
        receipt = append_event(
            self.c,
            self.scope,
            self.state.position,
            {
                **self.scope.model_dump(),
                "source": e.source,
                "aggregate": "fleet",
                "event": e.event_id,
                "seq": seq,
                "body": body,
                "digest": fingerprint(body),
                "cursor": staged.cursor if staged else uuid4(),
            },
            f,
        )
        self.state = State(**receipt.model_dump(), fleet=f)

    def open(self, msg: Report) -> Data:
        d = self.doc
        require(not d["locked"], "resources_reserved")
        if d["round"]:
            d["history"].append(
                {
                    "round": d["round"],
                    "winner": d["winner"],
                    "status": d["status"],
                    "review": d.pop("review", None),
                }
            )
        d["revision"] += 1
        doc = propose(
            self.state, msg, d["revision"], d["windows"], d["originals"], d["payments"]
        )
        d.pop("reason", None)
        d.pop("owner", None)
        d.pop("next_review", None)
        d["dock"] = self.now
        d["affected"] = sorted(
            set(d.get("affected", [])) | set(doc["evidence"]["route"])
        )
        d.update(round=doc, status=doc["status"], winner=None, rejected=[], hold=None)
        if doc["status"] == "manual_handoff":
            self.handoff("no eligible action under current constraints")
        return doc

    def decide(self, msg: Decision) -> Data:
        d = self.doc
        r = d["round"]
        require(d["status"] != "expired", "expired")
        require(
            bool(r)
            and r["round_id"] == msg.round_id
            and msg.revision == d["revision"]
            and d["status"] == "proposed",
            "round_closed",
        )
        require(self.now < r["expiry"], "expired")
        require(
            self.state.cursor == r["evidence"]["cursor"],
            "stale",
            changed={"expected": r["evidence"]["cursor"], "actual": self.state.cursor},
        )
        signature = msg.model_dump(exclude={"op", "disposition", "reason"})
        option = next((o for o in r["options"] if o["approval"] == signature), None)
        if (
            not option
            or msg.policy_version != POLICY
            or msg.proposal_digest in d["rejected"]
        ):
            raise HTTPException(409, "proposal mismatch")
        decision: Data = {
            "decision_id": str(uuid4()),
            "actor": self.actor,
            "status": msg.disposition,
            "approval": signature,
            "effect_ids": [],
            "cursor": self.state.cursor,
        }
        if msg.disposition != "approve":
            d["rejected"].append(msg.proposal_digest)
            if msg.disposition == "revise" or len(d["rejected"]) == len(r["options"]):
                d["status"] = "needs_revision"
            return decision
        if option.get("workload_review"):
            require(bool(msg.reason.strip()), "explain increased workload imbalance")
        if option["kind"] == "window":
            d["hold"] = option["hold"]
        for action in option["actions"] or [{"parcel": option["parcel"]}]:
            eid = str(uuid4())
            decision["effect_ids"].append(eid)
            d["effects"][eid] = {
                "id": eid,
                "decision": decision["decision_id"],
                "sender": r["evidence"]["vehicle"],
                "receiver": self.state.fleet.parcels[action["parcel"]].destination
                if "parcel" in action
                else None,
                "kind": option["kind"],
                "status": "pending",
                "action": action,
                "expiry": option["expiry"],
                "generation": 0,
                "attempts": 0,
                "receipt": None,
                "received": [],
                "returned": [],
            }
        d.update(locked=True, winner=decision, status="pending")
        return decision

    def run(self, msg: Command) -> Data:
        d = self.doc
        if isinstance(msg, Review):
            require(
                d["status"] == "manual_handoff"
                and not d["locked"]
                and d["round"]["round_id"] == msg.round_id
                and msg.cursor == self.state.cursor,
                "refresh or reconcile outstanding work",
            )
            d["review"] = {
                "evidence": msg.evidence,
                "actor": self.actor,
                "cursor": msg.cursor,
                "tick": self.now,
            }
            d["status"] = "reviewed"
            d.pop("next_review", None)
            return {"status": "reviewed", "round_id": msg.round_id}
        if isinstance(msg, Adjust):
            key = msg.effect + "/" + msg.parcel
            share = compensation(d).get(key)
            require(
                share is not None and share["version"] == msg.version, "refresh payment"
            )
            assert share is not None
            require(
                not any(
                    row["request"].get("op") == "adjust"
                    and row["request"]["evidence"] == msg.evidence
                    for row in d["events"]
                ),
                "duplicate adjustment evidence",
            )
            status = ADJUSTMENTS.get((share["status"], msg.action))
            require(status is not None, "invalid adjustment")
            return {"status": status, "version": msg.version + 1, "payment": key}
        if isinstance(msg, Expense):
            require(
                any(
                    entry["winner"]
                    and entry["winner"]["decision_id"] == msg.decision_id
                    for entry in [d, *d["history"]]
                ),
                "unknown decision",
            )
            require(
                not any(
                    row["request"].get("reference") == msg.reference
                    for row in d["events"]
                ),
                "expense reference already recorded",
            )
            total = sum(
                row["request"]["paise"]
                for row in d["events"]
                if row["request"].get("op") == "expense"
                and row["request"]["decision_id"] == msg.decision_id
            )
            require(
                total + msg.paise <= MAX_PAISE,
                "expense total exceeds exact integer range",
            )
            return {
                "status": "recorded",
                "decision_id": msg.decision_id,
                "paise": msg.paise,
            }
        if isinstance(msg, Report):
            return self.open(msg)
        if isinstance(msg, Decision):
            return self.decide(msg)
        if isinstance(msg, Tick):
            self.apply(Action(kind="delay", vehicle="A", seconds=msg.seconds))
            self.expire()
            return {"tick": self.now, "status": self.doc["status"]}
        e = self.doc["effects"].get(msg.effect)
        if not e:
            raise Missing("effect")
        if isinstance(msg, Reply):
            return self.reply(e, msg)
        require(
            e["decision"] == self.doc["winner"]["decision_id"]
            if self.doc["winner"]
            else False,
            "superseded",
        )
        if isinstance(msg, Resolve):
            return self.resolve(e, msg)
        if isinstance(msg, Relay):
            if msg.op != "lookup":
                require(
                    self.doc["winner"]["approval"]["policy_version"] == POLICY,
                    "review historical policy",
                )
            return self.relay(e, msg)
        if msg.kind in ("accept", "release", "depart", "move", "deliver"):
            require(
                self.doc["winner"]["approval"]["policy_version"] == POLICY,
                "review historical policy",
            )
        return self.attest(e, msg)

    def active(self) -> list[Data]:
        d = self.doc
        return (
            [d["effects"][key] for key in d["winner"]["effect_ids"]]
            if d["winner"]
            else []
        )

    def handoff(self, reason: str) -> None:
        d = self.doc
        if "next_review" not in d:
            d.update(reason=reason, next_review=self.now + 60)
        d.update(status="manual_handoff", hold=None, owner=self.scope.owner)
        for e in self.active():
            if e["status"] in (
                "uncertain",
                "settled",
                "returned",
                "declined",
                "expired",
            ):
                continue
            for k in e["action"].get("parcels", []):
                x = self.state.fleet.parcels[k].exchange
                if x and x.state in ("offered", "reserved"):
                    self.apply(Action(kind="reject", vehicle=x.receiver, items=[k]))
            if e["status"] != "received":
                e["status"] = "cancelled"
        d["locked"] = any(e["status"] == "uncertain" for e in self.active()) or any(
            p.exchange for p in self.state.fleet.parcels.values()
        )

    def expire(self) -> None:
        d = self.doc
        if not d["locked"]:
            if d["status"] == "proposed" and self.now >= d["round"]["expiry"]:
                d["status"] = "expired"
            return
        if d.get("hold") and self.now >= d["hold"]["until"]:
            self.handoff("fallback hold expired")
            return
        for e in self.active():
            if e["status"] == "received" and any(
                self.state.fleet.parcels[k].status != "delivered"
                and self.state.fleet.parcels[k].closes <= self.now
                for k in e["received"]
            ):
                self.handoff("receiving deadline passed")
                return
            if self.now >= e["expiry"] and e["status"] not in (
                "settled",
                "received",
                "returned",
                "uncertain",
            ):
                e["status"] = "expired"
                self.handoff("offer expired")
                return

    def resolve(self, e: Data, msg: Resolve) -> Data:
        require(
            e["status"] == "uncertain"
            and e.get("escalated") is True
            and msg.generation == e["generation"],
            "no escalated send",
        )
        receipt = self.c.scalar(
            text(
                "SELECT receipt FROM sandbox_receipts WHERE "
                + WHERE
                + " AND effect_id=:effect"
            ),
            {**self.scope.model_dump(), "effect": msg.effect},
        )
        require(bool(receipt) == msg.applied, "provider evidence mismatch")
        resolution = {
            "actor": self.actor,
            "evidence": msg.evidence,
            "applied": msg.applied,
            "tick": self.now,
        }
        e["receipt"] = str(receipt) if receipt else None
        e["status"] = "expired" if receipt else "declined"
        self.handoff("provider outcome reconciled; review before replacement")
        return {**e, "resolution": resolution}

    def handovers(self) -> dict[str, int]:
        """Reserve the shared dock in approval order, even when replies arrive out of order."""
        fleet = self.state.fleet
        dock = 0
        schedule = {}
        for effect in self.active():
            a = effect["action"]
            sender = fleet.vehicles[effect["sender"]]
            helper = fleet.vehicles[a["driver"]]
            start = _slot(
                max(dock, a["start"], effect.get("accepted_at", self.now)),
                30,
                sender,
                helper,
            )
            dock = start + 30
            if dock >= effect["expiry"] or dock > min(sender.end, helper.end):
                return {}
            schedule[effect["id"]] = dock
        return schedule

    def relay(self, e: Data, msg: Relay) -> Data:
        d = self.doc
        clock = lease_time(self.c)
        require(clock >= e.get("lease_start", 0), "lease clock regressed")
        uncertain = e["status"] == "uncertain"
        if msg.op == "claim":
            require(
                uncertain
                or (e["status"] in ("pending", "claimed") and self.now < e["expiry"]),
                "expired or closed",
            )
            require(clock >= e.get("lease_until", 0), "leased")
            if e["generation"] >= 3:
                e["escalated"] = True
                self.handoff("lease budget exhausted")
                return e
            e.update(
                generation=e["generation"] + 1,
                lease_start=clock,
                lease_until=clock + 30,
                worker=self.actor,
                status="uncertain" if uncertain else "claimed",
            )
            return e
        params = {**self.scope.model_dump(), "effect": msg.effect}
        require(
            clock < e.get("lease_until", 0)
            and self.actor == e.get("worker")
            and msg.generation == e["generation"],
            "expired or stale lease",
        )
        if msg.op == "send":
            require(
                e["status"] == "claimed" and self.now < e["expiry"],
                "expired or stale lease",
            )
            if e["kind"] == "transfer" and not self.handovers():
                self.handoff("insufficient transfer time")
                return e
            e["attempts"] += 1
            if msg.outcome == "reject":
                e["status"] = "declined"
                self.handoff("provider refused")
                return e
            if msg.outcome != "unknown":
                self.c.execute(
                    text(
                        "INSERT INTO sandbox_receipts VALUES(:run,:branch,:effect,:receipt)"
                    ),
                    {**params, "receipt": uuid4()},
                )
            if msg.outcome != "ok":
                e["status"] = "uncertain"
                d["status"] = "reconcile"
                return e
        else:
            require(e["status"] == "uncertain", "not awaiting lookup")
        receipt = self.c.scalar(
            text(
                "SELECT receipt FROM sandbox_receipts WHERE "
                + WHERE
                + " AND effect_id=:effect"
            ),
            params,
        )
        if "next_review" in d:
            # Older interrupted rounds may have been marked reconcile by a lookup.
            d["status"] = "manual_handoff"
        if not receipt:
            if d["status"] == "manual_handoff":
                return e
            d["status"] = "reconcile"
            d["reason"] = "unknown provider outcome; keep resource hold"
            return e
        e["receipt"] = str(receipt)
        if (
            self.now >= e["expiry"]
            or d["status"] == "manual_handoff"
            or d["winner"]["approval"]["policy_version"] != POLICY
        ):
            e["status"] = "expired"
            self.handoff("late provider receipt")
            return e
        if e["kind"] == "transfer":
            self.apply(
                Action(
                    kind="offer",
                    vehicle=d["round"]["evidence"]["vehicle"],
                    other=e["action"]["driver"],
                    items=e["action"]["parcels"],
                    seconds=e["expiry"] - self.now,
                )
            )
        e["status"] = "offered"
        d["status"] = (
            "reconcile"
            if any(x["status"] == "uncertain" for x in self.active())
            else "awaiting_response"
        )
        return e

    def reply(self, e: Data, msg: Reply) -> Data:
        if e["kind"] != "window":
            raise HTTPException(409, "wrong effect")
        k = e["action"]["parcel"]
        p = self.state.fleet.parcels[k]
        if self.actor != p.destination:
            raise HTTPException(403, "wrong receiver")
        d = self.doc
        if e["status"] != "offered" or self.now >= e["expiry"]:
            return {"status": "ignored", "original": p.closes}
        if msg.until is not None:
            require(msg.until > d["windows"].get(k, p.closes), "invalid extension")
            d["originals"].setdefault(k, p.closes)
            self.extension = Action(
                kind="extend", vehicle=e["sender"], items=[k], seconds=msg.until
            )
            self.state = self.state.model_copy(
                update={
                    "fleet": transition(self.state.fleet, self.extension),
                    "cursor": str(uuid4()),
                    "event_id": str(uuid4()),
                }
            )
            d["windows"][k] = msg.until
        e["status"] = "settled" if msg.until else "declined"
        d.update(locked=False, hold=None, status="needs_revision")
        report = Report.model_validate(d["round"]["evidence"]["report"]).model_copy(
            update={"window": None}
        )
        self.open(report)
        return {"status": e["status"], "effect": e["id"], "until": msg.until}

    def attest(self, e: Data, msg: Attest) -> Data:
        d = self.doc
        if e["kind"] != "transfer":
            raise HTTPException(409, "wrong effect")
        a = e["action"]
        sender = d["round"]["evidence"]["vehicle"]
        v = sender if msg.kind in ("release", "restore") else a["driver"]
        if v != self.actor:
            raise HTTPException(403, "wrong driver")
        items = msg.items
        parcels = a["parcels"]
        require(
            set(items) <= set(a["route"] if msg.kind == "deliver" else parcels)
            and len(set(items)) == len(items),
            "wrong items",
        )
        if msg.kind in ("accept", "reject", "release"):
            require(
                items == parcels and self.now < e["expiry"], "expired or wrong batch"
            )
            require(
                e["status"]
                in (
                    ("offered", "accepted")
                    if msg.kind == "reject"
                    else ("offered",)
                    if msg.kind == "accept"
                    else ("accepted",)
                ),
                "wrong stage",
            )
        if msg.kind == "accept":
            schedule = self.handovers()
            require(bool(schedule), "insufficient transfer time")
        if msg.kind == "release":
            require(
                all(
                    x["status"] in ("accepted", "released", "received", "disputed")
                    for x in self.active()
                ),
                "await split consent",
            )
            require(self.now >= e["ready"], "handover incomplete")
        if msg.kind in ("depart", "move", "deliver"):
            require(
                d["locked"] and d["status"] != "manual_handoff", "new approval required"
            )
            require(
                e["status"] == "received"
                and (msg.kind != "deliver" or len(items) == 1),
                "awaiting custody",
            )
        if msg.kind == "depart":
            active = self.active()
            require(
                all(x["status"] in ("received", "settled") for x in active),
                "awaiting split receipts",
            )
            require(
                next(x for x in active if x["status"] != "settled") is e,
                "await earlier route",
            )
        self.apply(Action(kind=msg.kind, vehicle=v, items=items, node=msg.node))
        if msg.kind == "reject":
            e["status"] = "declined"
            self.handoff("driver refused")
        elif msg.kind == "accept":
            e.update(status="accepted", accepted_at=self.now)
            for x in self.active():
                if x["status"] == "accepted":
                    x["ready"] = schedule[x["id"]]
            d["dock"] = max(schedule.values())
        elif msg.kind == "release":
            e["status"] = "released"
        elif msg.kind in ("receive", "restore"):
            e["received" if msg.kind == "receive" else "returned"].extend(items)
            if msg.kind == "receive":
                d["payments"].update(earned_shares(e))
            if len(e["received"]) + len(e["returned"]) == len(parcels):
                e["status"] = "returned" if e["returned"] else "received"
                if (
                    not e["returned"]
                    and self.state.fleet.vehicles[v].route != a["route"]
                ):
                    self.handoff("receipt changed route order")
                elif e["returned"] or d["status"] == "manual_handoff":
                    self.handoff("reconcile remaining route")
        elif msg.kind == "dispute":
            e["status"] = "disputed"
        elif msg.kind == "deliver":
            if all(self.state.fleet.parcels[k].status == "delivered" for k in parcels):
                e["status"] = "settled"
            if all(x["status"] == "settled" for x in self.active()):
                d.update(status="settled", locked=False)
        self.expire()
        return e


def interrupt(c: Connection, scope: Scope, observation: Observation) -> None:
    """Stop reversible work in the same transaction as the fleet emergency."""
    session = Session(c, scope, observation.source)
    action = observation.action
    session.handoff(f"{action.kind} reported for {action.vehicle}")
    session.doc["events"].append(
        {
            "role": "observation",
            "round_id": session.doc["round"]["round_id"],
            "actor": observation.source,
            "key": observation.event_id,
            "cursor": session.state.cursor,
            "tick": session.now,
            "request": observation.model_dump(),
            "outcome": "manual_handoff",
        }
    )
    c.execute(
        text("UPDATE recovery SET document=CAST(:doc AS jsonb) WHERE " + WHERE),
        {**scope.model_dump(), "doc": encode_document(session.doc)},
    )


def execute(
    db: Ledger, s: Scope, role: str, actor: str, key: str, msg: Command
) -> Data:
    allowed(role, msg)
    payload = msg.model_dump()
    if isinstance(msg, Report) and msg.exposure is None:
        payload.pop("exposure")
    params = {
        **s.model_dump(),
        "actor": json.dumps([role, actor]),
        "key": key,
        "digest": digest(payload),
    }

    def retry(c: Connection, doc: Data) -> Data | None:
        old = c.execute(
            text(
                "SELECT digest,result FROM recovery_requests WHERE "
                + WHERE
                + " AND actor=:actor AND request_key=:key"
            ),
            params,
        ).first()
        if old:
            require(old.digest == params["digest"], "key mismatch")
            if isinstance(msg, Decision) and msg.disposition == "approve":
                winner = next(
                    (
                        entry["winner"]
                        for entry in [doc, *doc["history"]]
                        if entry["round"] and entry["round"]["round_id"] == msg.round_id
                    ),
                    None,
                )
                require(
                    winner is not None
                    and winner["actor"] == actor
                    and winner == old.result,
                    "inconsistent approval receipt",
                )
            return dict(old.result)
        return None

    prepared = None
    if isinstance(msg, (Report, Reply)):
        with db.engine.begin() as c:
            prepared = Session(c, s, actor)
            cached = retry(c, prepared.doc)
            if cached is not None:
                return cached
            basis = (prepared.state.cursor, len(prepared.doc["events"]))
        # Planning runs on a detached snapshot. A window reply stages its new cursor.
        response = prepared.run(msg)
    with db.engine.begin() as c:
        session = Session(c, s, actor)
        cached = retry(c, session.doc)
        if cached is not None:
            return cached
        if prepared is not None:
            require(
                basis == (session.state.cursor, len(session.doc["events"])),
                "changed during planning",
            )
            if prepared.extension:
                session.apply(prepared.extension, prepared.state)
            doc = prepared.doc
        else:
            doc = session.doc
            response = session.run(msg)
        origin = doc["round"]
        if isinstance(msg, (Reply, Expense, Adjust)):
            decision = (
                msg.decision_id
                if isinstance(msg, Expense)
                else doc["effects"][msg.effect]["decision"]
            )
            origin = next(
                entry["round"]
                for entry in [doc, *doc["history"]]
                if entry["winner"] and entry["winner"]["decision_id"] == decision
            )
        doc["events"].append(
            {
                "actor": actor,
                "role": role,
                "tick": session.now,
                "cursor": session.state.cursor,
                "round_id": origin["round_id"] if origin else None,
                "request": payload,
                "key": key,
                "outcome": response.get("status"),
            }
        )
        c.execute(
            text("""INSERT INTO recovery VALUES(:run,:branch,CAST(:doc AS jsonb))
          ON CONFLICT(run_id,branch) DO UPDATE SET document=EXCLUDED.document"""),
            {**params, "doc": encode_document(doc)},
        )
        c.execute(
            text(
                "INSERT INTO recovery_requests VALUES(:run,:branch,:actor,:key,:digest,CAST(:result AS jsonb))"
            ),
            {**params, "result": json.dumps(response)},
        )
        return response
