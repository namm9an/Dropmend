import pytest

from dropmend.examples import Incident
from dropmend.operations.fleet import Fleet
from dropmend.recovery.search import partial, solve
from dropmend.recovery.validation import (
    Offer,
    Problem,
    Route,
    from_world,
    observe,
    validate,
)
from dropmend.simulation.models import projection
from dropmend.world import World
from tests.generators import incident_bytes, world_bytes


def tiny():
    f = Fleet.reference()
    f.parcels = {"P1": f.parcels["P1"]}
    f.parcels["P1"].holder = "A"
    f.parcels["P1"].status = "loaded"
    f.vehicles["A"].route = ["P1"]
    f.vehicles["A"].available = False
    f.vehicles["A"].node = "Gate"
    f.vehicles["C"].node = "Market"
    return Problem(
        fleet=f,
        broken="A",
        handover=30,
        safe=True,
        urgent={"P1"},
        repair=500,
        offers={
            "B": Offer(pay=100, expires=900, accepted=True),
            "C": Offer(pay=500, expires=900, accepted=True),
        },
        rate=1,
        tariff=100,
    )


def full():
    return from_world(
        World.model_validate_json(world_bytes()), {"B1", "B2", "P1", "P2"}
    )


def test_c01_report_and_full():
    result = partial(Incident.model_validate_json(incident_bytes()))
    assert result.status == "INSUFFICIENT_DATA" and result.best is None
    assert "11:40" in str(result.excluded) and "consent" in str(result.excluded)
    p = full()
    assert p.fleet.free("B").slots == 6
    result = solve(p)
    assert result.status == "FEASIBLE" and result.best
    assert "P1" in result.excluded["urgent/B"] and "2400" in result.excluded["urgent/B"]
    assert result.controls["nearest"].routes[0].driver == "C"
    assert all(validate(p, x.routes) == x for x in result.valid.values())
    assert result.omitted


def test_c56_oracle():
    # A waits at Gate. B travels 600 s to Gate. C travels 300 s.
    p = tiny()
    r = solve(p)
    assert r.status == "OPTIMAL"
    assert sorted((v.total, v.ends["P1"]) for v in r.valid.values()) == [
        (0, 560),
        (700, 690),
        (800, 390),
    ]
    assert r.controls["nearest"].total == 800
    assert r.controls["wait"] == r.best
    p.fleet.parcels["P1"].closes = 380
    r = solve(p)
    assert r.status == "PROVEN_INFEASIBLE" and not r.best
    assert any("390" in e for e in r.excluded.values())


def test_c05_visible_only():
    p = tiny()
    v = projection(p.fleet, {}, {})
    assert observe(v, p) == p
    with pytest.raises(ValueError, match="busy"):
        observe(projection(p.fleet, {}, {"B": "in-service"}), p)
    p.fleet.vehicles["A"].observed = None
    assert solve(p).status == "INSUFFICIENT_DATA"
    p = tiny()
    del p.fleet.travel["Market"]["Gate"]
    assert "unreachable" in str(solve(p).excluded)
    p.fleet.tick = 601
    assert "stale" in str(solve(p).excluded)


def test_c03_middle_leg():
    p = tiny()
    for unit in ("grams", "cm3"):
        limit = p.fleet.vehicles["B"].limit
        setattr(limit, unit, 999)
        with pytest.raises(ValueError, match=f"leg 1 exceeds {unit}"):
            validate(p, (Route("B", (), ("P1",), ("P1",)),))
        setattr(limit, unit, 9000)
    p.fleet.vehicles["B"].cold = False
    assert "cold" in str(solve(p).excluded)


def test_c11_offer():
    p = tiny()
    p.offers["B"].accepted = False
    p.offers["C"].external = True
    p.offers["C"].expires = 1
    p.fleet.tick = 1
    r = solve(p)
    assert r.best == r.controls["wait"]
    assert "expired" in str(r.excluded) and "consent" in str(r.excluded)
    assert p.fleet.parcels["P1"].holder == "A"


def test_c16_budgets():
    p = tiny()
    assert solve(p, budget=0).status == "TIMEOUT_NO_FEASIBLE_FOUND"
    r = solve(p, budget=1)
    assert r.status == "TIMEOUT_WITH_INCUMBENT" and validate(p, r.best.routes) == r.best
    p.fleet.parcels["P1"].closes = 1
    assert solve(p, budget=1).status == "TIMEOUT_NO_FEASIBLE_FOUND"
    assert solve(full(), solver_seconds=0).status == "TIMEOUT_WITH_INCUMBENT"


def test_c03_synchronized_split():
    p = tiny()
    p.fleet.parcels.update(
        {k: p.fleet.parcels["P1"].model_copy(deep=True) for k in ("P2", "P3", "P4")}
    )
    p.fleet.vehicles["A"].route = list(p.fleet.parcels)
    for v in ("B", "C"):
        p.fleet.vehicles[v].limit.slots = 2
    p.repair = None
    p.ready["C"] = 300
    r = solve(p)
    assert r.status == "FEASIBLE"
    assert any(k.startswith("solver/") for k in r.valid)
    assert sorted(r.best.transfers.values()) == [(600, 630), (630, 660)]
    assert r.best.total == 1500
    p.fleet.vehicles["A"].breaks = [[630, 665]]
    assert sorted(solve(p).best.transfers.values()) == [(600, 630), (665, 695)]
    p.fleet.vehicles["A"].breaks = []
    p.safe = False
    assert not solve(p).best


def test_c11_missing_consent():
    p = tiny()
    del p.offers["B"]
    r = solve(p)
    assert r.best and "consent" in str(r.excluded)
    p.fleet.vehicles["C"].route = ["P1"]
    assert solve(p).status == "INSUFFICIENT_DATA"


def test_c56_custody():
    p = tiny()
    for before, load, after in [
        (("P1",), (), ()),
        ((), ("P1", "P1"), ("P1",)),
        ((), ("P1",), ()),
    ]:
        with pytest.raises(ValueError):
            validate(p, (Route("B", before, load, after),))
    p.fleet.vehicles["C"].end = 389
    assert "shift" in str(solve(p).excluded)
    p.fleet.vehicles["C"].end = 390
    assert solve(p).controls["nearest"].ends["P1"] == 390


def test_c56_break_wait():
    p = tiny()
    p.fleet.vehicles["A"].breaks = [[250, 600]]
    p.fleet.parcels["P1"].closes = 670
    assert solve(p).best.ends["P1"] == 660
    p.fleet.vehicles["B"].breaks = [[100, 910]]
    assert "expired quote B" in str(solve(p).excluded)
    p.fleet.parcels["P1"].status = "attempted"
    assert "not transferable" in str(solve(p).excluded)


def test_c11_conditional_window():
    p = tiny()
    p.fleet.parcels["P1"].closes = 380
    r = solve(p)
    assert r.best is None and r.requests["nearest/C"] == ("P1", 390)
    p.confirmed_until = {"P1": 390}
    assert solve(p).best.ends == {"P1": 390}
    p.fleet.vehicles["C"].breaks = [[5, 20]]
    p.delays = {("Market", "Gate"): (10, 30)}
    assert solve(p).requests["nearest/C"] == ("P1", 440)


def test_c53_conversion():
    w = World.model_validate_json(world_bytes().replace(b"2026-12-15", b"2026-12-16"))
    p = from_world(w, set())
    assert p.fleet.origin == w.start_utc
    assert p.fleet.vehicles["A"].route == [f"P{i}" for i in range(1, 9)]


def test_c11_unconfirmed():
    p = tiny()
    p.repair = None
    p.offers = {"C": Offer(pay=500, expires=900, external=True)}
    assert solve(p).best is None
    p.offers["C"].accepted = True
    assert solve(p).status == "FEASIBLE"
    p.repair = 500
    assert solve(p).status == "FEASIBLE"


def test_c05_inconsistent():
    for route in ([], ["P1", "P1"], ["unknown"]):
        p = tiny()
        p.fleet.vehicles["A"].route = route
        with pytest.raises(ValueError, match="route"):
            observe(projection(p.fleet, {}, {}), p)
        assert solve(p).status == "INSUFFICIENT_DATA"


def test_c56_random_oracle():
    from hypothesis import given, settings
    from hypothesis import strategies as st

    @settings(max_examples=60, derandomize=True, database=None)
    @given(
        st.integers(1, 950),
        st.integers(0, 850),
        st.integers(0, 700),
        st.integers(0, 700),
    )
    def check(cutoff, repair, b, c):
        p = tiny()
        p.fleet.parcels["P1"].closes = cutoff
        p.repair = repair
        p.offers["B"].pay = b
        p.offers["C"].pay = c
        r = solve(p)
        expected = sorted(
            (cost, t)
            for cost, t in [(0, repair + 60), (600 + b, 690), (300 + c, 390)]
            if t <= cutoff
        )
        assert (
            sorted((plan.total, plan.ends["P1"]) for plan in r.valid.values())
            == expected
        )
        assert (r.best.total if r.best else None) == (
            expected[0][0] if expected else None
        )

    check()


def test_c47_reference_handover():
    from dropmend.operations.fleet import Action, transition
    from dropmend.recovery.validation import rehearse
    from dropmend.simulation.engine import Replay, Scenario

    p = tiny()
    p.repair = None
    with pytest.raises(ValueError, match="rendezvous"):
        rehearse(p, solve(p).best)
    f = Fleet.reference()
    for action in [
        Action(kind="load", vehicle="A", items=["P1"]),
        Action(kind="breakdown", vehicle="A"),
    ]:
        f = transition(f, action)
    sim = Replay.start(f, Scenario(horizon=1000), [])
    p.fleet = sim.fleet
    snapshot = observe(projection(sim.fleet, sim.incidents, sim.busy), p)
    plan = solve(snapshot).best
    end = rehearse(snapshot, plan)
    assert (
        end.parcels["P1"].status == "delivered" and end.tick == plan.ends["P1"] == 690
    )
    assert sim.fleet.parcels["P1"].holder == "A" and sim.fleet.tick == 0


def test_fix07_serial_window():
    from dropmend.operations.fleet import Action, transition

    f = Fleet.reference()
    f = transition(f, Action(kind="load", vehicle="A", items=["P2", "P1"]))
    f = transition(f, Action(kind="breakdown", vehicle="A"))
    f.parcels["P2"].closes = 1199
    p = tiny().model_copy(update={"fleet": f})
    routes = (
        Route("B", pickup=("P1",), after=("P1",)),
        Route("C", pickup=("P2",), after=("P2",)),
    )
    assert validate(p, routes).ends == {"P1": 690, "P2": 540}
    p.serial_depot = True
    with pytest.raises(ValueError, match="completion 1200"):
        validate(p, routes)
    f.parcels["P2"].closes = 1200
    assert validate(p, routes).ends == {"P1": 720, "P2": 1200}
