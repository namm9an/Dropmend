"""Read-only projections of synthetic recovery evidence."""

from collections import Counter
from typing import Any

from dropmend.operations.ledger import Conflict, State

Data = dict[str, Any]


def reconnect(doc: Data, state: State, actor: str) -> Data:
    fleet = state.fleet
    van = fleet.vehicles[actor]
    active = doc["winner"]["effect_ids"] if doc["winner"] else []
    pending = {}
    assignments = []
    disputed: list[str] = []
    manual = False
    for key in active:
        effect = doc["effects"][key]
        if effect["kind"] != "transfer" or actor not in (
            effect["sender"],
            effect["action"]["driver"],
        ):
            continue
        if effect["status"] == "settled":
            continue
        manual = doc["status"] == "manual_handoff"
        items = [
            item
            for item in effect["action"]["parcels"]
            if (x := fleet.parcels[item].exchange)
            and x.state in ("released", "disputed")
        ]
        if items:
            pending[key] = items
            disputed.extend(
                k
                for k in items
                if (ex := fleet.parcels[k].exchange) and ex.state == "disputed"
            )
        if items or (
            doc["locked"]
            and effect["status"] not in ("declined", "expired", "returned", "cancelled")
        ):
            assignments.append(key)
    return {
        "cursor": state.cursor,
        "route": van.route,
        "node": van.node,
        "moving": van.moving,
        "available": van.available,
        "active_effects": assignments,
        "offer_seconds": {
            k: max(0, doc["effects"][k]["expiry"] - fleet.tick)
            for k in assignments
            if doc["effects"][k]["status"] in ("offered", "accepted")
        },
        "pending": pending,
        "custody": sorted(k for k, p in fleet.parcels.items() if p.holder == actor),
        "disputed": disputed,
        "manual_handoff": manual,
        "confirmed_keys": [
            row["key"]
            for row in doc["events"]
            if row["role"] == "driver" and row["actor"] == actor
        ],
    }


ADJUSTMENTS = {
    ("due", "dispute"): "disputed",
    ("disputed", "release"): "due",
    ("disputed", "reverse"): "reversed",
    ("due", "pay"): "paid",
}


def compensation(doc: Data) -> dict[str, Data]:
    shares: dict[str, Data] = {
        k: {"status": "due", "version": 0} for k in doc["payments"]
    }
    for event in doc["events"]:
        req = event["request"]
        if req.get("op") != "adjust":
            continue
        key = req["effect"] + "/" + req["parcel"]
        row = shares.get(key)
        if (
            row is None
            or row["version"] != req["version"]
            or ADJUSTMENTS.get((row["status"], req["action"])) != event["outcome"]
        ):
            raise Conflict("invalid compensation history")
        row.update(status=event["outcome"], version=row["version"] + 1)
    return shares


def evidence(doc: Data, state: State) -> Data:
    """Separate decision-time inputs from observed results. No inferred counterfactuals."""
    dispositions = {}
    replies = {}
    expenses: Counter[str] = Counter()
    earned: Counter[str] = Counter()
    for event in doc["events"]:
        request = event["request"]
        if request.get("op") == "decide":
            dispositions[request["proposal_digest"]] = request["disposition"]
        elif request.get("op") == "reply" and event["outcome"] in (
            "settled",
            "declined",
        ):
            replies[request["effect"]] = (
                "accepted" if event["outcome"] == "settled" else "declined"
            )
        elif request.get("op") == "expense":
            expenses[request["decision_id"]] += request["paise"]
    shares = compensation(doc)
    totals: dict[str, Counter[str]] = {}
    for key, payment in doc["payments"].items():
        effect = doc["effects"][payment["effect_id"]]
        earned[effect["decision"]] += payment["paise"]
        totals.setdefault(effect["decision"], Counter())[shares[key]["status"]] += (
            payment["paise"]
        )
    costs = []
    choices = []
    for record in [*doc["history"], doc]:
        proposal = record["round"]
        if not proposal:
            continue
        winner = record["winner"]
        for rank, option in enumerate(proposal["options"], 1):
            signature = option["approval"]["proposal_digest"]
            outcome = None
            consent = None
            choice = dispositions.get(signature, "unselected")
            if winner and winner["approval"] == option["approval"]:
                choice = "approve"
                decision = winner["decision_id"]
                states = [doc["effects"][k]["status"] for k in winner["effect_ids"]]
                if "uncertain" in states:
                    outcome = "unknown"
                elif record.get("locked"):
                    outcome = "unresolved"
                elif all(x == "settled" for x in states):
                    outcome = "completed"
                elif any(
                    x in ("declined", "expired", "returned", "cancelled")
                    for x in states
                ):
                    outcome = "failed"
                else:
                    outcome = "unresolved"
                if option["kind"] == "window":
                    consent = replies.get(winner["effect_ids"][0], "unconfirmed")
                    parcel = state.fleet.parcels[option["parcel"]]
                    outcome = {
                        "delivered": "completed",
                        "cancelled": "failed",
                        "returned": "failed",
                    }.get(parcel.status, "unresolved")
                costs.append(
                    {
                        "decision_id": decision,
                        "estimate_paise": option["cost_paise"],
                        "earned_paise": earned[decision],
                        "compensation": {
                            k: totals.get(decision, Counter())[k]
                            for k in ("due", "disputed", "paid", "reversed")
                        },
                        "recorded_expenses_paise": expenses.get(decision),
                    }
                )
            choices.append(
                {
                    "round_id": proposal["round_id"],
                    "proposal_digest": signature,
                    "features": {
                        "tick": proposal["evidence"]["tick"],
                        "policy": proposal["policy"],
                        "kind": option["kind"],
                        "display_order": rank,
                        "estimate_paise": option["cost_paise"],
                    },
                    "choice": choice,
                    "consent": consent,
                    "outcome": outcome,
                    "selection_probability": None,
                }
            )
    return {"costs": costs, "choices": choices, "compensation": shares}
