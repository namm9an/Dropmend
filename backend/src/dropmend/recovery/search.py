"""One breakdown, one rendezvous per helper. Only exhaustive runs certify this domain."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from itertools import permutations, product

from ortools.sat.python import cp_model

from dropmend.examples import Incident, whitefield

from .validation import Ids, Plan, Problem, Route, WindowMiss, validate

Routes = tuple[Route, ...]


@dataclass
class Result:
    status: str = "INSUFFICIENT_DATA"
    valid: dict[str, Plan] = field(default_factory=dict)
    excluded: dict[str, str] = field(default_factory=dict)
    requests: dict[str, tuple[str, int]] = field(default_factory=dict)
    controls: dict[str, Plan] = field(default_factory=dict)
    omitted: list[str] = field(default_factory=list)
    best: Plan | None = None


def partial(report: Incident) -> Result:
    free, time, late, _ = whitefield(report)
    return Result(
        excluded={
            "urgent-first": f"{free} slots, first completion {time}, {late}s late",
            "request": ", ".join(report.unknown),
        }
    )


def _orders(own: Ids, added: Ids, v: str) -> Iterator[Route]:
    for seq in permutations(own + added):
        # The handover may precede any prefix that contains only own work.
        yield Route(v, (), added, seq)
        if added:
            for i, k in enumerate(seq, 1):
                if k in added:
                    break
                yield Route(v, seq[:i], added, seq[i:])


def _exact(a: str, loads: dict[str, Ids]) -> Iterator[Routes]:
    for recipients in product(loads, repeat=len(loads[a])):
        groups = {
            v: tuple(k for k, d in zip(loads[a], recipients, strict=True) if v == d)
            for v in loads
        }
        choices = [
            _orders(own, groups[v], v)
            for v, own in loads.items()
            if v != a and (own or groups[v])
        ]
        for assignment in product(*choices):
            moving = tuple(r for r in assignment if r.pickup)
            fixed = tuple(r for r in assignment if not r.pickup)
            for order in permutations(moving):
                for tail in permutations(groups[a]):
                    yield order + fixed + ((Route(a, after=tail),) if tail else ())


def _allocate(
    p: Problem, loads: dict[str, Ids], seconds: float
) -> tuple[dict[str, Ids], bool]:
    """Minimize booking and inbound cost at pickup. Scheduling is checked separately."""
    model = cp_model.CpModel()
    a = p.broken
    vans = p.fleet.vehicles
    obj = []
    picks = {}
    for v in loads:
        if v == a:
            continue
        o = p.offers.get(v)
        if (
            not o
            or not o.accepted
            or not vans[v].available
            or max(p.ready.get(v, 0), p.fleet.tick, vans[v].start) >= o.expires
        ):
            continue
        try:
            travel = p.travel(vans[v].node, vans[a].node, p.fleet.tick)
        except ValueError:
            continue
        used = model.new_bool_var(v)
        obj.append(used * (o.pay + (0 if o.external else travel * p.rate)))
        picks[v] = {k: model.new_bool_var(f"{v}/{k}") for k in loads[a]}
        model.add_max_equality(used, list(picks[v].values()))
        for k, x in picks[v].items():
            if p.fleet.parcels[k].cold and not vans[v].cold:
                model.add(x == 0)
        for dim, limit in vans[v].limit.model_dump().items():
            model.add(
                sum(
                    x * getattr(p.fleet.parcels[k].load, dim)
                    for k, x in picks[v].items()
                )
                <= limit
            )
    if not picks:
        return {}, False
    for k in loads[a]:
        model.add_exactly_one(row[k] for row in picks.values())
    model.minimize(sum(obj))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_time_in_seconds = seconds
    status = solver.solve(model)
    if status == cp_model.MODEL_INVALID:
        raise ValueError("invalid allocation model")
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return {}, status == cp_model.UNKNOWN
    return {
        v: tuple(k for k, x in row.items() if solver.value(x))
        for v, row in picks.items()
    }, status == cp_model.FEASIBLE


def solve(p: Problem, *, budget: int = 2048, solver_seconds: float = 1.0) -> Result:
    if budget < 0 or not 0 <= solver_seconds <= 60:
        raise ValueError("invalid budget")
    result = Result()
    try:
        p.check()
    except ValueError as e:
        result.excluded["request"] = str(e)
        return result
    f = p.fleet
    a = p.broken
    items = p.manifest()
    loads = {v: tuple(van.route) for v, van in sorted(f.vehicles.items())}

    def deadline(k: str) -> int:
        return p.confirmed_until.get(k, items[k].closes)

    stranded = tuple(sorted(loads[a], key=deadline))
    helpers = [v for v in loads if v != a]

    def inbound(v: str) -> float:
        try:
            return p.travel(f.vehicles[v].node, f.vehicles[a].node, f.tick)
        except ValueError:
            return float("inf")

    near = sorted(
        (v for v in helpers if v in p.offers and not p.offers[v].external), key=inbound
    )

    def make(assign: dict[str, Ids], mode: str = "direct") -> Routes:
        routes = []
        for v, added in assign.items():
            if not added:
                continue
            own = loads[v]
            before = tuple(
                k for k in own if mode == "all" or (mode == "urgent" and k in p.urgent)
            )
            after = (
                own + added
                if mode == "append"
                else added + tuple(k for k in own if k not in before)
            )
            routes.append(
                Route(
                    v,
                    before,
                    added,
                    tuple(sorted(after, key=deadline)) if mode == "reorder" else after,
                )
            )
        for v, work in loads.items():
            if work and not assign.get(v) and (v != a or not any(assign.values())):
                routes.append(
                    Route(
                        v,
                        after=tuple(sorted(work, key=deadline))
                        if mode == "reorder"
                        else work,
                    )
                )
        return tuple(sorted(routes, key=lambda r: r.driver == a))

    exact = len(items) <= 3 and len(loads) <= 4
    timed = False

    def proposals() -> Iterator[tuple[str, Routes]]:
        nonlocal timed
        yield "wait", make({})
        for v in near:
            yield "nearest/" + v, make({v: stranded})
        for v in helpers:
            yield "urgent/" + v, make({v: stranded}, "urgent")
            yield "divert/" + v, make({v: stranded})
            if loads[v]:
                yield "append/" + v, make({v: stranded}, "append")
        if exact:
            for i, routes in enumerate(_exact(a, loads)):
                yield f"exact/{i}", routes
            return
        result.omitted.append(
            "Bounded to single helpers, pair prefixes and one CP-SAT grouping, fixed service orders, no partial repair"
        )
        yield "reorder", make({}, "reorder")
        allocation, timed = _allocate(p, loads, solver_seconds)
        if allocation:
            for mode in ("direct", "urgent", "all", "reorder"):
                yield "solver/" + mode, make(allocation, mode)
        else:
            result.excluded["solver"] = (
                "allocation timeout" if timed else "no eligible direct grouping"
            )
        for v in helpers:
            for mode in ("all", "reorder"):
                yield mode + "/" + v, make({v: stranded}, mode)
        for v, w in permutations(helpers, 2):
            for n in range(1, len(stranded)):
                for mode in ("direct", "urgent"):
                    yield (
                        f"split/{v}/{w}/{n}/{mode}",
                        make({v: stranded[:n], w: stranded[n:]}, mode),
                    )

    cache: dict[Routes, Plan | str] = {}
    for label, routes in proposals():
        routes = tuple(
            Route(r.driver, r.before, tuple(sorted(r.pickup)), r.after) for r in routes
        )
        if routes not in cache:
            if len(cache) >= budget:
                timed = True
                result.omitted.append("candidate limit")
                break
            try:
                plan = validate(p, routes)
                cache[routes] = plan
                result.valid[label] = plan
            except ValueError as e:
                cache[routes] = str(e)
                if isinstance(e, WindowMiss):
                    result.requests[label] = e.request
        out = cache[routes]
        if isinstance(out, str):
            result.excluded[label] = out
            if label.startswith("urgent/") and "urgent-first" not in result.controls:
                result.excluded.setdefault("urgent-first", out)
        elif label.startswith("nearest/"):
            result.controls.setdefault("nearest", out)
        elif label.startswith("urgent/") and not p.offers[label[7:]].external:
            result.controls.setdefault("urgent-first", out)
        elif label == "wait":
            result.controls["wait"] = out
    if "urgent-first" in result.controls:
        result.excluded.pop("urgent-first", None)

    incomplete = p.repair is None or any(
        v not in p.offers or p.offers[v].accepted is None for v in helpers
    )
    if incomplete:
        result.omitted.append("repair forecast or helper consent missing")
    if result.valid:
        result.best = min(
            result.valid.items(),
            key=lambda kv: (
                kv[1].total,
                kv[1].overtime,
                sum(len(r.pickup) for r in kv[1].routes),
                kv[0],
            ),
        )[1]
        result.status = (
            "TIMEOUT_WITH_INCUMBENT"
            if timed
            else ("OPTIMAL" if exact and not incomplete else "FEASIBLE")
        )
    elif timed:
        result.status = "TIMEOUT_NO_FEASIBLE_FOUND"
    elif incomplete:
        result.status = "INSUFFICIENT_DATA"
    else:
        result.status = "PROVEN_INFEASIBLE" if exact else "NO_ELIGIBLE_PLAN"
    return result
