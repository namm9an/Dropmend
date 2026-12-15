"""Paired decision rounds. Currency is paise and floors are whole percentages."""

from dataclasses import dataclass
from fractions import Fraction
from math import sqrt

from .validation import Plan, Problem, Route, validate


@dataclass(frozen=True)
class Sample:
    cost: int
    overtime: int = 0
    moved: int = 0
    missed: frozenset[str] = frozenset()
    original: frozenset[str] | None = None


def settle(
    manifest: set[str],
    operating: int,
    delay: dict[str, int],
    failure: dict[str, int],
    open_ids: set[str],
    terminal: int,
) -> Sample:
    # Failure replaces late charges. Open work has no final disposition.
    missed = delay.keys() | failure.keys() | open_ids
    if (
        not missed <= manifest
        or open_ids & (failure.keys() | delay.keys())
        or min(operating, terminal, *delay.values(), *failure.values()) < 0
    ):
        raise ValueError("inconsistent settlement")
    charges = {**delay, **failure}
    return Sample(
        operating + sum(charges.values()) + len(open_ids) * terminal,
        missed=frozenset(missed),
    )


@dataclass(frozen=True)
class Row:
    mean: Fraction
    overtime: Fraction
    moved: Fraction
    reliability: Fraction | None
    bound: float | None
    savings: Fraction | None
    tail: int
    late_counts: tuple[int, ...]
    original_counts: tuple[int, ...]


@dataclass
class Ranking:
    rows: dict[str, Row]
    eligible: list[str]
    excluded: dict[str, str]

    @property
    def best(self) -> str | None:
        return self.eligible[0] if self.eligible else None

    @property
    def status(self) -> str:
        return "FEASIBLE" if self.best is not None else "NO_ELIGIBLE_PLAN"


def rank(
    samples: dict[str, dict[int, Sample]],
    urgent: set[str],
    floor: int,
    *,
    lower_bound: bool = False,
) -> Ranking:
    if not samples or not 0 <= floor <= 100:
        raise ValueError("missing scores or invalid floor")
    ids = sorted(next(iter(samples.values())))
    n = len(ids)
    if not n or any(set(ids) != row.keys() for row in samples.values()):
        raise ValueError("need paired samples")
    baseline = (
        Fraction(sum(s.cost for s in samples["wait"].values()), n)
        if "wait" in samples
        else None
    )
    rows = {}
    excluded = {}
    for key, values in samples.items():
        costs = sorted(s.cost for s in values.values())
        mean = Fraction(sum(costs), n)
        success = sum(not (s.missed & urgent) for s in values.values())
        rel = Fraction(success, n) if urgent and n > 1 else None
        if urgent and n == 1 and floor:
            excluded[key] = "one forecast cannot establish joint reliability"
        bound = None
        if rel is not None:
            # Lower endpoint of the two-sided Wilson 95% interval.
            z = 1.96
            bound = max(
                0.0,
                (success + z * z / 2 - z * sqrt(success * (1 - float(rel)) + z * z / 4))
                / (n + z * z),
            )
            if (bound if lower_bound else rel) < Fraction(floor, 100):
                excluded[key] = (
                    f"joint reliability below {floor}% under selected policy"
                )
        rows[key] = Row(
            mean,
            Fraction(sum(s.overtime for s in values.values()), n),
            Fraction(sum(s.moved for s in values.values()), n),
            rel,
            bound,
            None if baseline is None else baseline - mean,
            costs[(95 * n - 1) // 100],
            tuple(len(values[i].missed) for i in ids),
            tuple(
                len(s.missed if s.original is None else s.original)
                for s in (values[i] for i in ids)
            ),
        )
    eligible = sorted(
        rows.keys() - excluded.keys(),
        key=lambda k: (rows[k].mean, rows[k].overtime, rows[k].moved, k),
    )
    return Ranking(rows, eligible, excluded)


def compare(
    plans: dict[str, tuple[Route, ...]],
    futures: list[Problem],
    floor: int,
    *,
    lower_bound: bool = False,
) -> Ranking:
    if not futures or not plans or not 0 <= floor <= 100:
        raise ValueError("missing inputs or invalid floor")

    def common(p: Problem) -> object:
        return p.model_dump(exclude={"delays", "repair", "services"})

    if any(common(p) != common(futures[0]) for p in futures):
        raise ValueError("inconsistent commitments or terms")
    scores = {}
    rejected = {}
    for key, routes in plans.items():
        by_id = {}
        failures = []
        for i, p in enumerate(futures):
            try:
                plan = validate(p, routes)
            except ValueError as e:
                failures.append(f"sample {i}: {e}")
                continue
            by_id[i] = Sample(
                plan.total,
                plan.overtime,
                sum(len(r.pickup) for r in routes),
                frozenset(plan.late),
                frozenset(plan.original_late),
            )
        if failures:
            rejected[key] = " | ".join(failures)
        else:
            scores[key] = by_id
    if not scores:
        return Ranking({}, [], rejected)
    result = rank(scores, futures[0].urgent, floor, lower_bound=lower_bound)
    result.excluded.update(rejected)
    return result


@dataclass
class Response:
    elapsed: int
    accepted: bool | None
    earned: int
    plan: Plan | None
    reason: str = ""


def trial(
    p: Problem,
    driver: str,
    pay: int,
    minimum: int,
    draw: int | None,
    elapsed: int,
    fallback: str,
) -> Response:
    """Single simulated offer. Payment is earned on completion. No ledger writes."""
    curve = {5000: 30, 10000: 55, 15000: 78, 20000: 92, 30000: 97}
    if pay < minimum or pay not in curve:
        raise ValueError("check permitted schedule and minimum")
    if elapsed < 0 or (draw is not None and not 0 <= draw < 100):
        raise ValueError("invalid reply")
    q = p.model_copy(deep=True)
    if (
        driver == fallback
        or driver not in q.offers
        or q.offers[driver].external
        or fallback not in q.offers
    ):
        raise ValueError("confirm offer and fallback")
    p.check()
    if q.offers[driver].expires <= p.fleet.tick:
        raise ValueError("expired offer")
    if driver not in p.fleet.vehicles or not p.fleet.vehicles[driver].available:
        raise ValueError("unavailable driver")
    q.fleet.tick += elapsed
    expired = q.fleet.tick >= q.offers[driver].expires
    accepted = None if expired or draw is None else draw < curve[pay]
    v = driver if accepted else fallback
    if accepted:
        q.offers[v].pay = pay
        q.offers[v].accepted = True

    def own(w: str) -> tuple[str, ...]:
        return tuple(q.fleet.vehicles[w].route)

    stranded = own(q.broken)
    routes = (Route(v, (), stranded, stranded + own(v)),) + tuple(
        Route(w, after=own(w))
        for w in q.fleet.vehicles
        if w not in (q.broken, v) and own(w)
    )
    try:
        plan = validate(q, routes, paid_from=p.fleet.tick)
    except ValueError as e:
        return Response(elapsed, accepted, 0, None, str(e))
    return Response(
        elapsed,
        accepted,
        pay if accepted else 0,
        plan,
        "expired offer" if expired else "",
    )
