"""Evaluate each shipment once. The reference fixture has one parcel per shipment."""

from itertools import zip_longest
from typing import Any

from .engine import Replay


def summarize(sim: Replay) -> dict[str, Any]:
    labels = {}
    outstanding = []
    disputed = {
        k
        for r in sim.log
        if r.result == "reconcile" and r.event.action
        for k in r.event.action.items
    }
    late = {
        r.event.action.items[0]
        for r in sim.log
        if r.result == "late" and r.event.action
    }
    pending = {
        e.action.items[0]
        for e in sim.queue
        if e.tick == sim.fleet.tick
        and e.kind == "finish"
        and e.action
        and e.action.kind == "deliver"
    }
    for key, p in sorted(sim.fleet.parcels.items()):
        if p.status == "delivered":
            label = "missed" if key in late else "on_time"
        elif p.status in ("cancelled", "returned"):
            label = p.status
        else:
            outstanding.append(key)
            if key in disputed:
                label = "disputed"
            elif p.exchange and p.exchange.state in ("released", "disputed"):
                label = p.exchange.state
            elif sim.fleet.tick >= p.closes and key not in pending:
                label = "missed"
            else:
                label = "unfinished"
        labels[key] = label
    successes = list(labels.values()).count("on_time")
    known = successes + list(labels.values()).count("missed")
    return {
        "mode": sim.mode,
        "status": sim.status,
        "shipments": labels,
        "outstanding": outstanding,
        "on_time_rate": successes / known if known else None,
        "known": known,
        "observed_recovery_rate": None,
        "terminal_paise": len(outstanding) * sim.scenario.unfinished_paise,
        "travel_paise": sim.costs,
        "jobs": {k: j.result for k, j in sim.jobs.items()},
        "pending_confirmations": [
            k for k, v in labels.items() if v in ("released", "disputed")
        ],
        "reconciliation": sim.conflicts,
        "destination": "none" if sim.mode == "shadow" else "sandbox",
    }


def compare(before: Replay, after: Replay) -> dict[str, Any]:
    if (
        not before.parent_hash
        or before.parent_hash != after.parent_hash
        or before.prefix != after.prefix
        or before.log[: before.prefix] != after.log[: after.prefix]
        or before.scenario != after.scenario
        or any(
            s.status not in ("horizon", "settled") or s.mode != "simulation"
            for s in (before, after)
        )
    ):
        raise ValueError("require settled sibling simulations")
    a, b = summarize(before)["shipments"], summarize(after)["shipments"]
    if a.keys() != b.keys():
        raise ValueError("different shipment universe")
    pairs = {k: [a[k], b[k]] for k in a}
    recovered = [k for k, v in pairs.items() if v == ["missed", "on_time"]]
    new = [k for k, v in pairs.items() if v == ["on_time", "missed"]]
    first = None
    for i, (left, right) in enumerate(zip_longest(before.log, after.log)):
        if left != right:
            first = {
                "cursor": i,
                "before": left.model_dump() if left else None,
                "after": right.model_dump() if right else None,
            }
            break
    return {
        "parent": before.parent_hash,
        "first_difference": first,
        "shipments": pairs,
        "original_misses": [k for k in a if a[k] == "missed"],
        "recovered": recovered,
        "new_misses": new,
        "net": len(recovered) - len(new),
        "unresolved": [
            k
            for k, v in pairs.items()
            if any(status in ("unfinished", "released", "disputed") for status in v)
        ],
        "category": "simulated",
        "observed_recovery_rate": None,
    }
