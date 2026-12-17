import pytest

from dropmend.operations.fleet import Action, Fleet, plan, transition


def act(f, kind, vehicle="A", items=(), **kw):
    return transition(f, Action(kind=kind, vehicle=vehicle, items=list(items), **kw))


def test_c03_route():
    f = Fleet.reference()
    for field in ("grams", "cm3", "slots"):
        original = getattr(f.vehicles["A"].limit, field)
        setattr(f.vehicles["A"].limit, field, getattr(f.parcels["P1"].load, field))
        with pytest.raises(ValueError, match="leg 1.*" + field):
            plan(f, "A", ["P1", "P2"])
        setattr(f.vehicles["A"].limit, field, original)
    f.vehicles["A"].cold = False
    with pytest.raises(ValueError, match="handling"):
        plan(f, "A", ["P1"])
    f.vehicles["A"].cold = True
    f.vehicles["A"].breaks = [[200, 300]]
    with pytest.raises(ValueError, match="break"):
        plan(f, "A", ["P1"])
    f.vehicles["A"].breaks = []
    f.vehicles["A"].end = 660
    assert plan(f, "A", ["P1"]) == 660
    f.vehicles["A"].end = 659
    with pytest.raises(ValueError, match="shift"):
        plan(f, "A", ["P1"])


def test_c33_cancel():
    f = act(Fleet.reference(), "load", items=["P1", "P2"])
    f = act(f, "cancel", items=["P1"])
    assert f.parcels["P1"].holder == "A" and f.parcels["P1"].status == "return_due"
    f = act(f, "return", items=["P1"])
    assert f.parcels["P1"].holder == "Depot"
    f = act(f, "absent")
    assert "P2" in f.unassigned()
    with pytest.raises(ValueError, match="unavailable"):
        act(f, "depart")


def test_c33_deliver():
    f = act(Fleet.reference(), "load", items=["P1", "P2"])
    f = act(f, "depart")
    f = act(f, "move", node="Gate")
    f = act(f, "attempt", items=["P1"])
    f = act(f, "deliver", items=["P1"])
    f = act(f, "move", node="Market")
    f = act(f, "deliver", items=["P2"])
    assert f.parcels["P1"].holder == "customer:P1"
    assert not f.vehicles["A"].route
    assert f.tick == 960


def test_c47_handover():
    ids = [f"P{i}" for i in range(1, 9)]
    f = act(Fleet.reference(), "load", items=ids)
    f = act(f, "offer", items=ids, other="B")
    f = act(f, "accept", "B", ids)
    f = act(f, "release", "A", ids)
    f = act(f, "receive", "B", ids[:7])
    f = act(f, "dispute", "B", ["P8"])
    assert f.parcels["P8"].holder == "transfer:A:B"
    assert f.free("A").slots == 7 and f.free("B").slots == 0
    assert f.free("A").grams == 7000
    with pytest.raises(ValueError):
        act(f, "deliver", "A", ["P8"])
    with pytest.raises(ValueError):
        act(f, "receive", "B", ids[:7])
    for op, v in [("receive", "B"), ("restore", "A")]:
        end = act(f, op, v, ["P8"])
        assert end.parcels["P8"].holder == v
        assert end.free("A").slots + end.free("B").slots == 8
        assert end.free("A").grams + end.free("B").grams == 9000
        assert all(end.parcels[k].holder == "B" for k in ids[:7])
        for vehicle, expected in [
            ("A", (7, 7000) if v == "A" else (8, 9000)),
            ("B", (1, 2000) if v == "A" else (0, 0)),
        ]:
            free = end.free(vehicle)
            assert (free.slots, free.grams, free.cm3) == (*expected, expected[1])


def test_c03_middle_pickup():
    for dimension in ("grams", "cm3"):
        f = Fleet.reference()
        setattr(f.vehicles["B"].limit, dimension, 2000)
        for v, ids in [("A", ["P3", "P8"]), ("B", ["P1", "P2"])]:
            f = act(f, "load", v, ids)
            f = act(f, "depart", v)
            f = act(f, "move", v, node="Gate")
            f = act(f, "deliver", v, ids[:1])
        f = act(f, "offer", "A", ["P8"], other="B")
        before = f.free("B")
        assert before.slots == 7 and getattr(before, dimension) == 1000
        with pytest.raises(ValueError, match="leg 2.*" + dimension):
            act(f, "accept", "B", ["P8"])
        assert f.free("B") == before
        setattr(f.vehicles["B"].limit, dimension, 3000)
        assert getattr(act(f, "accept", "B", ["P8"]).free("B"), dimension) == 0


def test_c33_overlap():
    f = act(Fleet.reference(), "load", items=["P1"])
    f.vehicles["B"].driver = f.vehicles["A"].driver
    with pytest.raises(ValueError, match="overlap"):
        act(f, "load", "B", ["P2"])


def test_c33_departure():
    closed = act(Fleet.reference(), "load", items=["P1"])
    closed.depot_close = 120
    with pytest.raises(ValueError, match="depot closed"):
        act(act(closed, "delay"), "depart")
    f = Fleet.reference()
    f.parcels["P1"].closes = 660
    f = act(f, "load", items=["P1", "P2"])
    f = act(f, "cancel", items=["P2"])
    f = act(f, "delay")
    with pytest.raises(ValueError, match="return"):
        act(f, "depart")
    f = act(f, "return", items=["P2"])
    with pytest.raises(ValueError, match="deadline"):
        act(f, "depart")


def test_c04_expiry():
    f = act(Fleet.reference(), "load", items=["P1"])
    offer = act(f, "offer", items=["P1"], other="B")
    refused = act(offer, "reject", "B", ["P1"])
    assert refused.parcels["P1"].holder == "A"
    reserve = act(offer, "accept", "B", ["P1"])
    for case in (offer, reserve):
        expired = act(case, "delay", seconds=300)
        assert expired.parcels["P1"].exchange is None and expired.free("B").slots == 8
        assert act(expired, "depart").vehicles["A"].moving
    released = act(reserve, "release", items=["P1"])
    disputed = act(released, "delay", seconds=300)
    assert disputed.parcels["P1"].exchange.state == "disputed"
    assert disputed.free("A").slots == disputed.free("B").slots == 7


def test_c33_plan():
    from dropmend.operations.fleet import generate

    f = Fleet.reference()
    f = act(f, "breakdown", "C")
    routes, reasons = generate(f)
    assert set(routes) == {"A", "B"} and not reasons
    for v, items in routes.items():
        assert plan(f, v, items) <= f.vehicles[v].end
        f = act(f, "load", v, items)
    f = act(f, "close", node="Gate")
    with pytest.raises(ValueError, match="unreachable"):
        act(f, "depart")
    f = Fleet.reference()
    f.depot_close = 5
    f = act(f, "delay", seconds=6)
    assert len(generate(f)[1]) == 16


def test_c33_generated_loads():
    from hypothesis import given, settings
    from hypothesis import strategies as st

    from dropmend.operations.fleet import generate

    @settings(max_examples=35, derandomize=True, database=None)
    @given(st.lists(st.sampled_from("ABC"), min_size=3, max_size=3), st.integers(1, 8))
    def check(drivers, slots):
        f = Fleet.reference()
        for v, driver in zip(f.vehicles.values(), drivers, strict=True):
            v.driver = driver
            v.limit.slots = slots
        routes, reasons = generate(f)
        for v, keys in routes.items():
            f = act(f, "load", v, keys)
        assert reasons.keys() == {
            k for k, p in f.parcels.items() if p.status == "scheduled"
        }

    check()


def test_c33_break_in_wait():
    f = Fleet.reference()
    f.vehicles["A"].breaks = [[610, 720]]
    f.parcels["P1"].opens = 800
    f = act(f, "load", items=["P1"])
    f = act(act(f, "depart"), "move", node="Gate")
    assert act(f, "deliver", items=["P1"]).tick == 860


def test_c47_prospective_route():
    f = act(Fleet.reference(), "delay", seconds=13700)
    f = act(act(f, "load", items=["P1"]), "load", "B", ["P2"])
    f = act(f, "offer", items=["P1"], other="B")
    with pytest.raises(ValueError, match="deadline"):
        act(f, "accept", "B", ["P1"])
    f.parcels["P1"].closes = 14540
    f = act(f, "accept", "B", ["P1"])
    with pytest.raises(ValueError, match="deadline"):
        act(act(f, "delay", seconds=1), "release", items=["P1"])
    released = act(f, "release", items=["P1"])
    received = act(act(released, "delay", seconds=1), "receive", "B", ["P1"])
    assert received.parcels["P1"].holder == "B" and "P1" in received.unassigned()


def test_c47_ordered_holds():
    f = act(Fleet.reference(), "delay", seconds=13500)
    ids = ["P2", "P1"]
    f = act(f, "load", items=ids)
    f = act(f, "offer", items=ids, other="B")
    f = act(f, "accept", "B", ids)
    with pytest.raises(ValueError, match="deadline"):
        act(f, "release", items=ids[::-1])
    f = act(f, "release", items=ids)
    assert act(f, "receive", "B", ids).vehicles["B"].route == ids
    f = act(Fleet.reference(), "load", items=["P1", "P2"])
    f = act(act(f, "delay", seconds=13930), "offer", items=["P1"], other="B")
    assert f.unassigned()["P1"] == "offered" and "deadline" in f.unassigned()["P2"]


def test_math_manifest():
    from itertools import combinations

    from dropmend.operations.fleet import Action, Fleet, transition

    f = Fleet.reference()
    for n in range(1, 9):
        for items in combinations(list(f.parcels)[:8], n):
            loaded = transition(f, Action(kind="load", vehicle="A", items=list(items)))
            free = loaded.free("A")
            assert (free.slots, free.grams, free.cm3) == (
                8 - n,
                9000 - 1000 * (n + ("P8" in items)),
                9000 - 1000 * (n + ("P8" in items)),
            )
            assert sum(p.holder == "A" for p in loaded.parcels.values()) == n
