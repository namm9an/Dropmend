"""Conditional estimates for the local depot. No provider calls or fleet writes."""

from typing import Any, Literal
from uuid import uuid4

from pydantic import Field, PositiveInt, model_validator

from dropmend.operations.ledger import State
from dropmend.simulation.models import digest
from dropmend.world import Name, Record, Text

from .ranking import compare
from .search import solve
from .validation import GPS_MAX_AGE, Offer, Problem, validate

POLICY = "depot-offers-v4"
BRANCH_INCENTIVES = 60000
Data = dict[str, Any]


class Exposure(Record):
    loss_paise: PositiveInt = Field(le=2**53 - 1)
    limit_paise: int = Field(ge=0, le=2**53 - 1)

    def floor(self) -> int:
        return max(90, 100 - 100 * self.limit_paise // self.loss_paise)


class Report(Record):
    exposure: Exposure | None = None

    @model_validator(mode="after")
    def check_exposure(self) -> "Report":
        if self.exposure and not self.urgent:
            raise ValueError("loss requires urgent commitments")
        return self

    op: Literal["report"]
    vehicle: Name
    safe: bool | None = None
    urgent: list[Name] = Field(default_factory=list, max_length=16)
    repair: PositiveInt | None = None
    note: Text = Field(default="", max_length=1200)
    window: Name | None = None
    ttl: PositiveInt = Field(default=120, le=300)


def propose(
    s: State,
    report: Report,
    revision: int,
    windows: dict[str, int],
    originals: dict[str, int] | None = None,
    payments: Data | None = None,
) -> Data:
    f = s.fleet
    v = report.vehicle
    if v not in f.vehicles:
        raise ValueError("unknown vehicle")
    sender = f.vehicles[v]
    windows = dict(windows)
    for k, parcel in f.parcels.items():
        if parcel.original_closes is not None:
            windows[k] = parcel.closes
    expiry = min(
        [f.tick + report.ttl]
        + [
            van.observed + GPS_MAX_AGE + 1
            for van in f.vehicles.values()
            if van.observed is not None
        ]
    )
    floor = report.exposure.floor() if report.exposure else (90 if report.urgent else 0)
    credits = (payments or {}).values()
    remaining = max(0, BRANCH_INCENTIVES - sum(row["paise"] for row in credits))
    counts = {
        k: len({row["effect_id"] for row in credits if row["driver"] == k})
        for k, van in f.vehicles.items()
        if k != v and van.available
    }
    rid = str(uuid4())
    missing: list[str] = []
    options: list[Data] = []
    evidence: Data = {
        "floor_percent": floor,
        "remaining_paise": remaining,
        "assignments": counts,
        "cursor": s.cursor,
        "event_id": s.event_id,
        "tick": f.tick,
        "vehicle": v,
        "route": sender.route,
        "revision": sender.revision,
        "report": report.model_dump(),
        "original": {
            k: (originals or {}).get(
                k, f.parcels[k].original_closes or f.parcels[k].closes
            )
            for k in sender.route
        },
        "confirmed": windows,
    }
    doc: Data = {
        "round_id": rid,
        "revision": revision,
        "policy": POLICY,
        "evidence": evidence,
        "options": options,
        "missing": missing,
        "excluded": {},
        "expiry": expiry,
        "risk": "Three synthetic traffic scenarios conditional on acceptance. No calibrated probability or observed savings.",
        "authority": "Offer or request only. Driver consent and physical confirmations remain outstanding.",
        "status": "needs_facts",
        "diagnosis": "missing_facts",
    }
    if sender.available or not sender.route:
        missing.append("verified breakdown and loaded route")
    if report.safe is not True:
        missing.append("safe transfer location")
    if missing:
        return doc
    # Condition on acceptance only inside the forecast. Execution starts with an offer.
    offers = {
        k: Offer(pay=15000 if k == "B" else 10000, expires=expiry, accepted=True)
        for k in f.vehicles
        if k != v
    }
    p = Problem(
        fleet=f,
        broken=v,
        urgent=set(report.urgent),
        safe=True,
        repair=report.repair,
        offers=offers,
        handover=30,
        rate=1,
        tariff=100,
        confirmed_until={
            k: t for k, t in windows.items() if f.parcels[k].status == "loaded"
        },
    )
    result = solve(p, budget=256)
    doc["excluded"] = result.excluded.copy()
    doc["search"] = {"status": result.status, "omitted": result.omitted}
    doc["unknowns"] = ["driver replies", "actual traffic"] + (
        [] if report.repair is not None else ["repair estimate"]
    )
    if "request" in result.excluded:
        missing.append(result.excluded["request"])
        return doc

    def add(option: Data) -> None:
        option["expiry"] = expiry
        signature = {
            "round_id": rid,
            "revision": revision,
            "policy_version": POLICY,
            "proposal_digest": digest(
                [s.owner, s.run, s.branch, rid, revision, POLICY, evidence, option]
            ),
        }
        option["approval"] = signature
        options.append(option)

    candidates = {}
    groups = set()
    for label, plan in result.valid.items():
        helpers = [r for r in plan.routes if r.pickup]
        if not helpers:
            candidates[label] = plan.routes
            continue
        if any(
            r.before
            or f.vehicles[r.driver].node != sender.node
            or r.after[: -len(r.pickup)] != tuple(f.vehicles[r.driver].route)
            for r in helpers
        ) or any(r.driver == v for r in plan.routes):
            doc["excluded"][label] = "manual route change or rendezvous required"
            continue
        group = tuple(r.driver for r in helpers)
        if group not in groups:
            groups.add(group)
            candidates[label] = plan.routes
    if candidates:
        p = p.model_copy(update={"serial_depot": True})
        futures = [
            p.model_copy(
                update={
                    "delays": {
                        (a, b): (0, extra) for a, row in f.travel.items() for b in row
                    }
                }
            )
            for extra in (0, 30, 90)
        ]
        ranking = compare(candidates, futures, floor)
        doc["excluded"].update(ranking.excluded)
        for label in ranking.eligible:
            plan = validate(p, candidates[label])
            score = ranking.rows[label]
            actions: list[Data] = [
                {
                    "driver": r.driver,
                    # Search canonicalizes pickup sets. Execute in the approved stop order.
                    "parcels": list(r.after[-len(r.pickup) :]),
                    "route": list(r.after),
                    "pay": offers[r.driver].pay,
                    "start": plan.transfers[r.driver][0],
                    "end": plan.transfers[r.driver][1],
                }
                for r in plan.routes
                if r.pickup
            ]
            if not actions:
                doc["wait"] = {
                    "approvable": False,
                    "mean_paise": float(score.mean),
                    "completion": plan.ends,
                }
                continue
            if any(a["end"] >= expiry for a in actions):
                doc["excluded"][label] = "hold expires before handover"
                continue
            if sum(a["pay"] for a in actions) > remaining:
                doc["excluded"][label] = "branch incentive budget"
                continue
            selected = {a["driver"] for a in actions}
            projected = [n + int(k in selected) for k, n in counts.items()]
            gap = max(projected) - min(projected)
            add(
                {
                    "kind": "transfer",
                    "assignment_gap": gap,
                    "workload_review": gap
                    > max(1, max(counts.values()) - min(counts.values())),
                    "execution": "all receipts then routes in action order",
                    "label": label,
                    "actions": actions,
                    "requires_consent": [a["driver"] for a in actions],
                    "cost_paise": float(score.mean),
                    "tail_paise": score.tail,
                    "movement_paise": plan.movement,
                    "reliability": None
                    if score.reliability is None
                    else float(score.reliability),
                    "savings_paise": None
                    if score.savings is None
                    else float(score.savings),
                    "ends": plan.ends,
                    "original_late": {
                        k: t - evidence["original"][k]
                        for k, t in plan.ends.items()
                        if k in evidence["original"] and t > evidence["original"][k]
                    },
                }
            )
    if report.window:
        k = report.window
        if k not in sender.route:
            raise ValueError("window must belong to stranded shipment")
        stop = f.parcels[k]
        deadline = windows.get(k, stop.closes)
        fallback = next((o for o in options if k in o["ends"]), None)
        latest = None
        if fallback:
            latest = f.tick + min(
                f.parcels[item].closes - end for item, end in fallback["ends"].items()
            )
            for action in fallback["actions"]:
                vehicle = f.vehicles[action["driver"]]
                latest = min(
                    latest,
                    f.tick
                    + vehicle.end
                    - max(fallback["ends"][item] for item in action["route"]),
                )
            latest = min(
                latest,
                f.tick
                + sender.end
                - max(action["end"] for action in fallback["actions"]),
            )
        until = min(expiry, latest - 1) if latest is not None else None
        hold = None
        if fallback and until is not None and until > f.tick:
            hold = {
                "until": until,
                "fallback": fallback["approval"]["proposal_digest"],
                "resources": fallback["actions"],
                "id": str(uuid4()),
                "revision": revision,
                "commitments": fallback["ends"],
                "opportunity_cost_paise": (until - f.tick) * len(fallback["actions"]),
                "rate": "synthetic 1 paise per helper-second",
            }
        add(
            {
                "kind": "window",
                "actions": [],
                "requires_consent": [stop.destination],
                "parcel": k,
                "deadline": deadline,
                "latest_start": latest,
                "hold": hold,
                "cost_paise": None,
                "reason": "new approval required for fallback"
                if hold
                else "no reservable fallback",
                "questions": [
                    "report time",
                    "six stops included",
                    "arrival or unloading cutoff",
                ],
            }
        )
    doc["status"] = "proposed" if options else "manual_handoff"
    if options:
        doc["diagnosis"] = "available"
    elif result.status == "PROVEN_INFEASIBLE":
        doc["diagnosis"] = "infeasible"
    elif result.status.startswith("TIMEOUT"):
        doc["diagnosis"] = "search_incomplete"
    elif not candidates and result.valid:
        doc["diagnosis"] = "unsupported_execution"
    elif result.status == "INSUFFICIENT_DATA":
        doc["diagnosis"] = "missing_facts"
    else:
        doc["diagnosis"] = "execution_limits"
    return doc
