"""Single-depot, serialized reference operations. Times are seconds since origin."""

from typing import Literal

from pydantic import Field, NonNegativeInt, PositiveInt

from dropmend.world import Name, Record


class Load(Record):
    slots: int
    grams: int
    cm3: int

    def minus(self, other: "Load", leg: int) -> "Load":
        remaining = Load(
            slots=self.slots - other.slots,
            grams=self.grams - other.grams,
            cm3=self.cm3 - other.cm3,
        )
        for key, n in remaining.model_dump().items():
            if n < 0:
                raise ValueError(f"leg {leg} exceeds {key}")
        return remaining


class Van(Record):
    driver: Name
    limit: Load
    node: Name = "Depot"
    cold: bool = True
    available: bool = True
    moving: bool = False
    start: NonNegativeInt = 0
    end: PositiveInt = 28800
    breaks: list[list[int]] = Field(default_factory=list)
    route: list[str] = Field(default_factory=list)
    revision: int = 0
    legs: int = 0
    observed: int | None = 0

    def check(self, start: int, end: int) -> None:
        if not self.available:
            raise ValueError("unavailable")
        if start < self.start or end > self.end:
            raise ValueError(f"shift ends {self.end}, completion {end}")
        if any(start < b and end > a for a, b in self.breaks):
            raise ValueError("break overlap")


class Exchange(Record):
    sender: Name
    receiver: Name
    expires: PositiveInt
    state: Literal["offered", "reserved", "released", "disputed"] = "offered"


class Parcel(Record):
    load: Load
    destination: Name
    cold: bool = False
    opens: NonNegativeInt = 0
    closes: PositiveInt = 14400
    original_closes: PositiveInt | None = None
    delivered_at: NonNegativeInt | None = None
    holder: str = "Depot"
    status: Literal[
        "scheduled",
        "loaded",
        "attempted",
        "delivered",
        "cancelled",
        "return_due",
        "returned",
    ] = "scheduled"
    exchange: Exchange | None = None


class Fleet(Record):
    origin: str = "2026-12-15T05:30:00Z"
    tick: NonNegativeInt = 0
    depot_open: int = 0
    depot_close: int = 25200
    vehicles: dict[str, Van]
    parcels: dict[str, Parcel]
    travel: dict[str, dict[str, int]]
    lon_lat: dict[str, list[float]]

    @classmethod
    def reference(cls) -> "Fleet":
        return cls(
            vehicles={
                v: Van(driver="driver-" + v, limit=Load(slots=8, grams=9000, cm3=9000))
                for v in "ABC"
            },
            parcels={
                f"P{i}": Parcel(
                    destination="Gate" if i % 2 else "Market",
                    cold=i == 1,
                    load=Load(
                        slots=1,
                        grams=2000 if i == 8 else 1000,
                        cm3=2000 if i == 8 else 1000,
                    ),
                )
                for i in range(1, 17)
            },
            travel={
                "Depot": {"Gate": 600, "Market": 420},
                "Gate": {"Depot": 540, "Market": 240},
                "Market": {"Gate": 300, "Depot": 480},
            },
            lon_lat={
                "Depot": [77.64, 12.96],
                "Gate": [77.65, 12.97],
                "Market": [77.66, 12.95],
            },
        )

    def free(self, v: str) -> Load:
        space = self.vehicles[v].limit
        for p in self.parcels.values():
            x = p.exchange
            if p.holder == v or (
                x and x.state != "offered" and v in (x.sender, x.receiver)
            ):
                space = space.minus(p.load, self.vehicles[v].legs + 1)
        return space

    def unassigned(self) -> dict[str, str]:
        out = {}
        for k, p in self.parcels.items():
            if p.status == "scheduled":
                out[k] = "awaiting allocation"
            if p.holder in self.vehicles and not self.vehicles[p.holder].available:
                out[k] = "unavailable"
            if p.status == "return_due":
                out[k] = "return required"
            if p.exchange:
                out[k] = p.exchange.state
        for v, van in self.vehicles.items():
            remaining = [k for k in van.route if k not in out]
            if remaining and not van.moving:
                try:
                    plan(self, v, remaining)
                except ValueError as exc:
                    out.update(dict.fromkeys(remaining, str(exc)))
        return out

    def travel_time(self, a: str, b: str) -> int:
        if a == b:
            return 0
        if b not in self.travel[a]:
            raise ValueError("unreachable")
        return self.travel[a][b]


def plan(f: Fleet, v: str, items: list[str]) -> int:
    van = f.vehicles[v]
    if not items or len(set(items)) != len(items):
        raise ValueError("invalid manifest")
    if van.node == "Depot" and not f.depot_open <= f.tick <= f.depot_close:
        raise ValueError("depot closed")
    space = f.free(v)
    if any(
        other.driver == van.driver and other.route
        for name, other in f.vehicles.items()
        if name != v
    ):
        raise ValueError("driver overlap")
    for key in items:
        p = f.parcels[key]
        if p.cold and not van.cold:
            raise ValueError("handling")
        if p.status == "scheduled":
            if van.node != "Depot":
                raise ValueError("pickup requires depot")
            space = space.minus(p.load, 1)
        elif p.holder != v or p.status not in ("loaded", "attempted") or p.exchange:
            raise ValueError("not deliverable")
    return _schedule(f, van, items)


def _schedule(f: Fleet, van: Van, items: list[str]) -> int:
    tick, node = f.tick, van.node
    for key in items:
        p = f.parcels[key]
        arrival = tick + f.travel_time(node, p.destination)
        if arrival > tick:
            van.check(tick, arrival)
        tick = max(arrival, p.opens) + 60
        van.check(tick - 60, tick)
        if tick > p.closes:
            raise ValueError(f"deadline {p.closes}, completion {tick}")
        node = p.destination
    return tick


def generate(f: Fleet) -> tuple[dict[str, list[str]], dict[str, str]]:
    """First feasible insertion in deadline order, leaving active routes intact."""
    routes: dict[str, list[str]] = {}
    reasons = f.unassigned()
    assigned: dict[str, str] = {}
    for key, p in sorted(f.parcels.items(), key=lambda pair: pair[1].closes):
        if p.status != "scheduled":
            continue
        reasons[key] = "no idle vehicle"
        for v, van in f.vehicles.items():
            if van.route or van.moving or assigned.get(van.driver, v) != v:
                continue
            trial = [*routes.get(v, []), key]
            try:
                plan(f, v, trial)
            except ValueError as exc:
                reasons[key] = str(exc)
                continue
            assigned[van.driver] = v
            routes[v] = trial
            del reasons[key]
            break
    return routes, reasons


class Action(Record):
    kind: Literal[
        "load",
        "depart",
        "move",
        "delay",
        "close",
        "absent",
        "breakdown",
        "attempt",
        "deliver",
        "cancel",
        "return",
        "extend",
        "observe",
        "offer",
        "accept",
        "reject",
        "release",
        "dispute",
        "receive",
        "restore",
    ]
    vehicle: Name
    items: list[Name] = Field(default_factory=list, max_length=64)
    other: Name | None = None
    node: Name | None = None
    seconds: PositiveInt = Field(default=300, le=86400)


def require(ok: bool, why: str) -> None:
    if not ok:
        raise ValueError(why)


def exchange(f: Fleet, a: Action, k: str, p: Parcel) -> None:
    v = a.vehicle
    x = p.exchange
    if a.kind == "offer":
        if not a.other or a.other == v or a.other not in f.vehicles:
            raise ValueError("receiver")
        require(not x and p.holder == v and p.status == "loaded", "not transferable")
        p.exchange = Exchange(sender=v, receiver=a.other, expires=f.tick + a.seconds)
        return
    if not x:
        raise ValueError("no exchange")
    sender, receiver = f.vehicles[x.sender], f.vehicles[x.receiver]
    if a.kind == "reject":
        require(
            v in (x.sender, x.receiver) and x.state in ("offered", "reserved"),
            "already released",
        )
        p.exchange = None
    elif a.kind in ("accept", "release"):
        require(
            f.tick < x.expires and sender.node == receiver.node,
            "expired or different site",
        )
        receiver.check(f.tick, f.tick + 1)
        require(receiver.cold or not p.cold, "handling")
        if a.kind == "accept":
            require(v == x.receiver and x.state == "offered", "not offered")
            x.state = "reserved"
        else:
            require(v == x.sender and x.state == "reserved", "not reserved")
            x.state = "released"
            p.holder = f"transfer:{x.sender}:{x.receiver}"
            sender.route.remove(k)
            sender.revision += 1
            if not sender.route:
                sender.moving = False
    elif a.kind == "dispute":
        require(v in (x.sender, x.receiver) and x.state == "released", "not released")
        x.state = "disputed"
    else:
        require(
            x.state in ("released", "disputed")
            and v == (x.receiver if a.kind == "receive" else x.sender),
            "wrong receipt",
        )
        p.holder = v
        p.exchange = None
        f.vehicles[v].route.append(k)
        f.vehicles[v].revision += 1


def transition(state: Fleet, a: Action) -> Fleet:
    f = state.model_copy(deep=True)
    v = a.vehicle
    require(
        v in f.vehicles
        and set(a.items) <= f.parcels.keys()
        and len(set(a.items)) == len(a.items),
        "unknown or duplicate ID",
    )
    van = f.vehicles[v]
    op = a.kind
    require(
        bool(a.items)
        == (
            op
            not in (
                "depart",
                "move",
                "delay",
                "close",
                "absent",
                "breakdown",
                "observe",
            )
        ),
        "items",
    )
    require(
        (op == "offer") == bool(a.other)
        and (op in ("move", "close", "observe")) == bool(a.node),
        "action fields",
    )
    if op == "observe":
        require(not van.moving and a.node == van.node, "confirm stationary location")
        van.observed = f.tick
    elif op == "extend":
        require(len(a.items) == 1, "single commitment")
        parcel = f.parcels[a.items[0]]
        require(
            parcel.holder == v
            and parcel.status == "loaded"
            and not parcel.exchange
            and a.seconds > parcel.closes,
            "invalid extension",
        )
        parcel.original_closes = parcel.original_closes or parcel.closes
        parcel.closes = a.seconds
        van.revision += 1
    elif op == "load":
        require(
            not van.moving
            and not van.route
            and all(f.parcels[k].status == "scheduled" for k in a.items),
            "overlap",
        )
        plan(f, v, a.items)
        van.route = list(a.items)
        van.legs = 0
        van.revision += 1
        for k in a.items:
            f.parcels[k].holder = v
            f.parcels[k].status = "loaded"
    elif op in ("absent", "breakdown"):
        van.available = van.moving = False
    elif op == "depart":
        require(not van.moving, "overlap")
        require(van.available, "unavailable")
        if any(f.parcels[k].status == "return_due" for k in van.route):
            require(van.node != "Depot", "return before departure")
            van.check(f.tick, f.tick + f.travel_time(van.node, "Depot"))
        else:
            plan(f, v, van.route)
        van.moving = True
    elif op in ("move", "close"):
        if not a.node or a.node == van.node:
            raise ValueError("invalid destination")
        duration = f.travel_time(van.node, a.node)
        if op == "close":
            del f.travel[van.node][a.node]
        else:
            require(van.moving and bool(van.route), "not departed")
            require(
                not any(
                    p.exchange
                    and p.exchange.state != "offered"
                    and v in (p.exchange.sender, p.exchange.receiver)
                    for p in f.parcels.values()
                ),
                "held",
            )
            dest = (
                "Depot"
                if any(f.parcels[k].status == "return_due" for k in van.route)
                else f.parcels[van.route[0]].destination
            )
            require(a.node == dest, "out of order")
            van.check(f.tick, f.tick + duration)
            f.tick += duration
            van.legs += 1
            van.observed = f.tick
            van.node = a.node
    elif op == "delay":
        f.tick += a.seconds
    else:
        for k in a.items:
            p = f.parcels[k]
            if op in (
                "offer",
                "accept",
                "release",
                "reject",
                "dispute",
                "receive",
                "restore",
            ):
                exchange(f, a, k, p)
                continue
            require(not p.exchange, "held")
            if op == "cancel" and p.status == "scheduled":
                p.status = "cancelled"
                continue
            require(p.holder == v, "wrong holder")
            if op == "cancel":
                p.status = "return_due"
                van.revision += 1
                continue
            if op == "return":
                require(
                    van.node == "Depot"
                    and p.status == "return_due"
                    and f.depot_open <= f.tick <= f.depot_close,
                    "return",
                )
                p.holder, p.status = "Depot", "returned"
                van.moving = False
            else:
                require(
                    van.moving
                    and van.route[0] == k
                    and van.node == p.destination
                    and p.status in ("loaded", "attempted"),
                    "wrong stop",
                )
                if op == "attempt":
                    p.status = "attempted"
                    continue
                finish = max(f.tick, p.opens) + 60
                van.check(finish - 60, finish)
                require(finish <= p.closes, f"deadline {p.closes}, completion {finish}")
                f.tick = finish
                p.delivered_at = finish
                p.holder, p.status = "customer:" + k, "delivered"
            van.route.remove(k)
            van.revision += 1
            if not van.route:
                van.moving = False
    if op in ("accept", "release"):
        # Validate the combined destination route before committing a transfer.
        for target in {x.receiver for k in a.items if (x := f.parcels[k].exchange)}:
            receiver = f.vehicles[target]
            f.free(target)
            incoming = [
                k
                for k, p in f.parcels.items()
                if p.exchange
                and p.exchange.receiver == target
                and p.exchange.state != "offered"
            ]
            # Explicit batch order wins. JSON object order is unstable across storage.
            batch = [k for k in a.items if k in incoming]
            others = sorted(set(incoming) - set(batch))
            pending = batch + others if op == "release" else others + batch
            _schedule(f, receiver, receiver.route + pending)
    if f.tick != state.tick:
        for p in f.parcels.values():
            if p.exchange and f.tick >= p.exchange.expires:
                if p.exchange.state in ("offered", "reserved"):
                    p.exchange = None
                else:
                    p.exchange.state = "disputed"
    for vehicle in f.vehicles:
        f.free(vehicle)
    return f
