"""Evaluate each shipment once. The reference fixture has one parcel per shipment."""

from itertools import zip_longest
from typing import Any

from .engine import Replay
from .models import digest


def summarize(sim: Replay) -> dict[str, Any]:
    labels = {}
    revised = {}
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
        revised[key] = label
        cutoff = p.original_closes
        if cutoff is not None:
            completed_late = p.delivered_at is not None and p.delivered_at > cutoff
            overdue = sim.fleet.tick > cutoff or (
                sim.fleet.tick == cutoff and key not in pending
            )
            if completed_late or (label == "unfinished" and overdue):
                label = "missed"
        labels[key] = label
    successes = list(labels.values()).count("on_time")
    known = successes + list(labels.values()).count("missed")
    return {
        "mode": sim.mode,
        "status": sim.status,
        "shipments": labels,
        "revised_shipments": revised,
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


def training_labels(sim: Replay) -> dict[str, bool]:
    """Original-window delivery labels only. Unfinished shipments are censored."""
    if (
        sim.mode != "simulation"
        or sim.status not in ("settled", "horizon")
        or sim.conflicts
    ):
        raise ValueError("requires terminal, reconciled simulation")
    labels = {}
    initial = sim.manifest.get("commitments")
    if not isinstance(initial, dict) or initial.keys() != sim.fleet.parcels.keys():
        raise ValueError("missing initial commitments")
    windows = {k: (v[0], v[1]) for k, v in initial.items()}
    starts = {}
    completed: dict[str, int] = {}
    last = -1
    for row in sim.log:
        event = row.event
        if (
            row.tick != event.tick
            or not last <= row.tick <= sim.fleet.tick
            or digest(event.model_dump()) != row.event_hash
        ):
            raise ValueError("inconsistent event evidence")
        last = row.tick
        action = event.action
        if event.kind == "approve" and row.result == "awaiting_ack" and event.ref:
            if event.ref not in sim.jobs:
                raise ValueError("missing approval evidence")
            action = sim.jobs[event.ref].action
        if action and row.result in ("started", "awaiting_ack"):
            starts[event.key] = action
        if event.kind == "finish" and (
            not event.ref or starts.pop(event.ref, None) != action
        ):
            raise ValueError("missing or mismatched activity start")
        if (
            action
            and action.kind == "extend"
            and row.result in ("applied", "awaiting_ack")
        ):
            parcel = action.items[0]
            original, current = windows[parcel]
            if action.seconds <= current:
                raise ValueError("invalid extension history")
            windows[parcel] = (original or current, action.seconds)
        if (
            event.kind == "finish"
            and event.action
            and event.action.kind == "deliver"
            and row.result in ("completed", "late")
        ):
            key = event.action.items[0]
            if key in completed or key not in sim.fleet.parcels:
                raise ValueError("inconsistent completion")
            completed[key] = row.tick
    for k, p in sim.fleet.parcels.items():
        if windows[k] != (p.original_closes, p.closes):
            raise ValueError("commitment history mismatch")
        inherited = initial[k][2]
        if inherited is not None and (k in completed or p.delivered_at != inherited):
            raise ValueError("changed inherited delivery")
        if p.exchange is not None:
            raise ValueError("unresolved custody")
        if p.status != "delivered":
            if p.delivered_at is not None or k in completed:
                raise ValueError("inconsistent delivery")
            continue
        cutoff = p.original_closes or p.closes
        if (
            p.delivered_at is None
            or not p.opens <= p.delivered_at <= sim.fleet.tick
            or cutoff > p.closes
            or completed.get(k, inherited) != p.delivered_at
        ):
            raise ValueError("inconsistent delivery evidence")
        if k in completed:
            labels[k] = p.delivered_at <= cutoff
    return labels


def busy_seconds(sim: Replay) -> dict[str, int]:
    # Include the portion of unfinished activity before the horizon.
    starts = {r.key: r.tick for r in sim.log}
    busy = dict.fromkeys(sim.fleet.vehicles, 0)
    for row in sim.log:
        e = row.event
        if e.kind == "finish" and e.action and e.ref:
            busy[e.action.vehicle] += row.tick - starts[e.ref]
    for v, start in sim.active_since.items():
        busy[v] += sim.fleet.tick - start
    return busy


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
        "metrics": {
            "simulated_travel_savings_paise": before.costs - after.costs,
            "intervention_commands": [
                sum(r.event.kind in ("action", "approve") for r in s.log[s.prefix :])
                for s in (before, after)
            ],
            "driver_busy_seconds": [busy_seconds(s) for s in (before, after)],
            "customer_dissatisfaction": None,
            "net_savings_paise": None,
        },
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
