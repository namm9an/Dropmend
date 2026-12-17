"""Independent forward schedule over the visible, already loaded manifest."""

import json
from dataclasses import dataclass

from pydantic import Field, NonNegativeInt, PositiveInt

from dropmend.operations.fleet import Action, Fleet, Load, Parcel, Van, transition
from dropmend.world import Record, World


class WindowMiss(ValueError):
    def __init__(self, key: str, cutoff: int, t: int):
        super().__init__(f"{key} cutoff {cutoff}, completion {t}")
        self.request = (key, t)


class Offer(Record):
    pay: NonNegativeInt
    expires: PositiveInt
    accepted: bool | None = None
    external: bool = False


GPS_MAX_AGE = 300


class Problem(Record):
    fleet: Fleet
    broken: str
    safe: bool
    handover: PositiveInt
    urgent: set[str]
    offers: dict[str, Offer]
    rate: NonNegativeInt
    tariff: NonNegativeInt
    repair: NonNegativeInt | None = None
    ready: dict[str, NonNegativeInt] = Field(default_factory=dict)
    services: dict[str, PositiveInt] = Field(default_factory=dict)
    soft: set[str] = Field(default_factory=set)
    confirmed_until: dict[str, PositiveInt] = Field(default_factory=dict)
    regular_end: dict[str, NonNegativeInt] = Field(default_factory=dict)
    overtime_rate: NonNegativeInt = 0
    # Sustained congestion after a departure tick, by directed edge.
    delays: dict[tuple[str, str], tuple[NonNegativeInt, NonNegativeInt]] = Field(
        default_factory=dict
    )
    freshness: NonNegativeInt = GPS_MAX_AGE
    serial_depot: bool = False

    def manifest(self) -> dict[str, Parcel]:
        return {
            k: s
            for k, s in self.fleet.parcels.items()
            if s.status in ("loaded", "attempted")
        }

    def travel(self, a: str, b: str, t: int) -> int:
        start, extra = self.delays.get((a, b), (0, 0))
        try:
            seconds = self.fleet.travel_time(a, b)
        except (KeyError, ValueError) as e:
            raise ValueError(f"unreachable {a} to {b}") from e
        if a != b and seconds <= 0:
            raise ValueError(f"unreachable {a} to {b}")
        return seconds + (extra if t >= start and a != b else 0)

    def check(self) -> None:
        f = self.fleet
        parcels = self.manifest()
        if self.broken not in f.vehicles or f.vehicles[self.broken].available:
            raise ValueError("confirm breakdown")
        if not any(s.holder == self.broken for s in parcels.values()):
            raise ValueError("missing stranded manifest")
        if (
            not (self.urgent | self.soft | self.confirmed_until.keys())
            <= parcels.keys()
        ):
            raise ValueError("unknown commitment")
        if any(t < parcels[k].closes for k, t in self.confirmed_until.items()):
            raise ValueError("invalid extension")
        if len({v.driver for v in f.vehicles.values()}) != len(f.vehicles):
            raise ValueError("driver conflict")
        for k, s in f.parcels.items():
            if s.exchange or s.status == "return_due":
                raise ValueError(f"resolve hold or return {k}")
            if k in parcels and (
                s.holder not in f.vehicles or min(s.load.model_dump().values()) < 0
            ):
                raise ValueError(f"verify custody and load {k}")
        for v, van in f.vehicles.items():
            if van.observed is None or not 0 <= f.tick - van.observed <= self.freshness:
                raise ValueError(f"stale GPS {v}")
            if van.moving or van.node not in f.travel:
                raise ValueError(f"confirm position {v}")
            if any(len(b) != 2 or b[0] >= b[1] for b in van.breaks):
                raise ValueError(f"verify breaks {v}")
            f.free(v)
            held = {k for k, s in parcels.items() if s.holder == v}
            if len(van.route) != len(held) or set(van.route) != held:
                raise ValueError(f"reconcile pending route {v}")


def observe(view: str, terms: Problem) -> Problem:
    data = json.loads(view)
    if data["busy"]:
        raise ValueError("busy vehicles require a new decision boundary")
    fleet = Fleet.model_validate(data["fleet"])
    if terms.fleet != fleet:
        raise ValueError("stale terms")
    terms.check()
    return terms.model_copy(deep=True)


def from_world(w: World, urgent: set[str]) -> Problem:
    def units(n: int) -> Load:
        return Load(slots=n, grams=0, cm3=0)

    vans = {
        k: Van(
            driver=k,
            route=[s.id for s in w.parcels if s.holder == k],
            node=d.node,
            limit=units(d.slots),
            end=d.shift_end,
            start=max(0, d.shift_start),
            available=k != w.breakdown,
        )
        for k, d in w.drivers.items()
    }
    parcels = {
        s.id: Parcel(
            load=units(s.units),
            destination=s.destination,
            closes=s.deadline,
            holder=s.holder,
            status="loaded",
        )
        for s in w.parcels
    }
    return Problem(
        fleet=Fleet(
            origin=w.start_utc,
            vehicles=vans,
            parcels=parcels,
            travel=w.travel,
            lon_lat={},
        ),
        broken=w.breakdown,
        safe=w.safe_transfer,
        handover=w.handover,
        urgent=urgent,
        rate=w.travel_cost_per_second,
        tariff=w.late_per_started_minute,
        offers={
            k: Offer(
                pay=d.pay,
                accepted=d.consent,
                expires=d.offer_until,
                external=k == "Partner",
            )
            for k, d in w.drivers.items()
            if k != w.breakdown
        },
        ready={k: d.ready for k, d in w.drivers.items()},
        services={s.id: s.service for s in w.parcels},
        soft={s.id for s in w.parcels if not s.hard},
    )


Ids = tuple[str, ...]


@dataclass(frozen=True)
class Route:
    driver: str
    before: Ids = ()
    pickup: Ids = ()
    after: Ids = ()


@dataclass
class Plan:
    routes: tuple[Route, ...]
    ends: dict[str, int]
    original_late: dict[str, int]
    late: dict[str, int]
    transfers: dict[str, tuple[int, int]]
    pay: dict[str, int]
    work: dict[str, int]
    overtime: int
    movement: int
    hire: int
    delay: int
    labour: int

    @property
    def total(self) -> int:
        return (
            self.movement
            + self.hire
            + self.delay
            + self.labour
            + sum(self.pay.values())
        )


def _slot(t: int, duration: int, *vans: Van) -> int:
    for start, end in sorted(b for van in vans for b in van.breaks):
        if t < end and t + duration > start:
            t = end
    return t


def validate(
    p: Problem, routes: tuple[Route, ...], *, paid_from: int | None = None
) -> Plan:
    p.check()
    f = p.fleet
    baseline = f.tick if paid_from is None else paid_from
    if not 0 <= baseline <= f.tick:
        raise ValueError("invalid pay start")
    items = p.manifest()
    a = p.broken
    sender = f.vehicles[a].model_copy(update={"available": True})
    result = Plan(routes, {}, {}, {}, {}, {}, {}, 0, 0, 0, 0, 0)
    dock = max(f.tick, sender.start, p.ready.get(a, 0))
    # Only the depot adapter executes helpers sequentially after all receipts.
    dispatch = dock
    if p.serial_depot:
        for r in routes:
            if not r.pickup:
                continue
            if r.driver not in f.vehicles:
                raise ValueError("unknown helper")
            helper = f.vehicles[r.driver]
            if r.before or helper.node != sender.node:
                raise ValueError("requires co-located handover")
            dispatch = (
                _slot(
                    max(dispatch, helper.start, p.ready.get(r.driver, 0)),
                    p.handover,
                    sender,
                    helper,
                )
                + p.handover
            )
    moved: set[str] = set()
    seen: set[str] = set()
    for r in routes:
        v = r.driver
        if v not in f.vehicles or v in seen or a in seen:
            raise ValueError(f"duplicate, unknown or out-of-order driver {v}")
        seen.add(v)
        van = sender if v == a else f.vehicles[v]
        t = max(f.tick, van.start, p.ready.get(v, 0))
        if v == a:
            if p.repair is None:
                raise ValueError("request repair estimate")
            t = max(t, dock, p.repair)
        node = van.node
        space = f.free(v)
        cargo = {k for k, s in items.items() if s.holder == v} - moved
        if not cargo and not r.pickup:
            raise ValueError(f"empty route {v}")
        external = False
        for leg, k in enumerate((*r.before, None, *r.after), 1):
            expires = None
            if k is None:
                if not r.pickup:
                    continue
                if not p.safe or v == a:
                    raise ValueError("unsafe transfer")
                offer = p.offers.get(v)
                if offer is None or not offer.accepted:
                    raise ValueError(f"confirm consent and price {v}")
                # The quote covers the trip once the diversion is booked.
                expires = offer.expires
                external = offer.external
                if external:
                    result.hire += offer.pay
                else:
                    result.pay[v] = offer.pay
                dest = sender.node
            else:
                if k not in cargo or k in result.ends:
                    raise ValueError(f"missing custody {k}")
                dest = items[k].destination
            seconds = p.travel(node, dest, t)
            if seconds:
                later = _slot(t, seconds, van)
                while later > t:
                    t = later
                    seconds = p.travel(node, dest, t)
                    later = _slot(t, seconds, van)
                van.check(t, t + seconds)
            if expires is not None and t >= expires:
                raise ValueError(f"expired quote {v} at {t}")
            if not external:
                result.movement += seconds * p.rate
            node = dest
            t += seconds
            if k is None:
                start = _slot(max(t, dock), p.handover, sender, van)
                dock = start + p.handover
                sender.check(start, dock)
                van.check(start, dock)
                result.transfers[v] = (start, dock)
                t = max(dock, dispatch)
                for key in r.pickup:
                    if key in moved or key not in items or items[key].holder != a:
                        raise ValueError(f"invalid pickup {key}")
                    if items[key].status != "loaded":
                        raise ValueError(f"not transferable {key}")
                    if items[key].cold and not van.cold:
                        raise ValueError(f"cold handling {key}")
                    space = space.minus(items[key].load, leg)
                    moved.add(key)
                    cargo.add(key)
                continue
            s = items[k]
            if s.cold and not van.cold:
                raise ValueError(f"cold handling {k}")
            start = _slot(max(t, s.opens), p.services.get(k, 60), van)
            t = start + p.services.get(k, 60)
            van.check(start, t)
            cutoff = p.confirmed_until.get(k, s.closes)
            original = s.original_closes or s.closes
            if t > original:
                result.original_late[k] = t - original
            if t > cutoff:
                if k not in p.soft:
                    raise WindowMiss(k, cutoff, t)
                result.late[k] = t - cutoff
                result.delay += ((t - cutoff + 59) // 60) * p.tariff
            result.ends[k] = t
            cargo.remove(k)
            space = Load(
                **{
                    dim: value + getattr(s.load, dim)
                    for dim, value in space.model_dump().items()
                }
            )
        if cargo:
            raise ValueError(f"unfinished {sorted(cargo)}")
        if p.serial_depot and r.pickup:
            dispatch = t
        result.work[v] = t - baseline
    if result.ends.keys() != items.keys():
        raise ValueError(f"unfinished {sorted(items.keys() - result.ends.keys())}")
    if result.transfers:
        result.work.setdefault(a, dock - baseline)
    result.overtime = sum(
        max(
            0,
            duration
            + baseline
            - max(baseline, p.regular_end.get(v, f.vehicles[v].end)),
        )
        for v, duration in result.work.items()
    )
    result.labour = result.overtime * p.overtime_rate
    return result


def rehearse(p: Problem, plan: Plan) -> Fleet:
    """Replay a single co-located rescue through the reference rules, with no writes."""
    if validate(p, plan.routes) != plan:
        raise ValueError("stale proposal")
    if len(plan.routes) != 1 or not plan.routes[0].pickup:
        raise ValueError("requires another execution adapter")
    r = plan.routes[0]
    a, v = p.broken, r.driver
    f = p.fleet
    if r.before or f.vehicles[a].node != f.vehicles[v].node:
        raise ValueError("requires rendezvous support")
    start, end = plan.transfers[v]
    if start != f.tick or p.offers[v].external or end - start >= 86400:
        raise ValueError("unsupported booking or transfer interval")
    ids = list(r.pickup)
    for action in (
        Action(kind="offer", vehicle=a, other=v, items=ids, seconds=end - start + 1),
        Action(kind="accept", vehicle=v, items=ids),
        Action(kind="delay", vehicle=v, seconds=end - start),
        Action(kind="release", vehicle=a, items=ids),
        Action(kind="receive", vehicle=v, items=ids),
        Action(kind="depart", vehicle=v),
    ):
        f = transition(f, action)
    for k in r.after:
        dest = f.parcels[k].destination
        if f.vehicles[v].node != dest:
            f = transition(f, Action(kind="move", vehicle=v, node=dest))
        f = transition(f, Action(kind="deliver", vehicle=v, items=[k]))
        if f.tick != plan.ends[k]:
            raise ValueError("reference timing differs")
    return f
