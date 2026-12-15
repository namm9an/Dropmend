from dropmend.operations.fleet import Action, Fleet, transition
from dropmend.simulation.engine import Event, Replay, Scenario
from dropmend.simulation.outcome import compare, summarize


def cmd(t, key, kind, v="B", **kw):
    return Event(tick=t, key=key, action=Action(kind=kind, vehicle=v, **kw))


def rescue(d, key, sender, parcel):
    return [
        cmd(d, key + "-accept", "accept", items=[parcel]),
        cmd(d + 1, key + "-release", "release", sender, items=[parcel]),
        cmd(d + 2, key + "-collect", "receive", items=[parcel]),
    ]


def test_c42_joint():
    f = Fleet.reference()
    f.vehicles["B"].limit.slots = 1
    for i in ("P1", "P2", "P3"):
        f.parcels[i].closes = 700
    for sender, p in [("A", "P1"), ("C", "P2")]:
        for a in [
            Action(kind="load", vehicle=sender, items=[p]),
            Action(kind="breakdown", vehicle=sender),
            Action(kind="offer", vehicle=sender, items=[p], other="B"),
        ]:
            f = transition(f, a)
    original = Replay.start(
        f,
        Scenario(horizon=800),
        [
            cmd(10, "regular", "load", items=["P3"]),
            cmd(11, "depart", "depart"),
            cmd(12, "go", "move", node="Gate"),
        ],
    )
    original.advance(1)
    baseline = original.fork("wait")
    branch = original.fork("joint")
    baseline.schedule(cmd(612, "serve", "deliver", items=["P3"]))
    for event in rescue(2, "first", "A", "P1") + rescue(5, "second", "C", "P2"):
        branch.schedule(event)
    branch.schedule(cmd(612, "serve", "deliver", items=["P1"]))
    for sim in (baseline, branch):
        sim.advance(800)
    delta = compare(baseline, branch)
    assert delta["recovered"] == ["P1"] and delta["new_misses"] == ["P3"]
    assert delta["first_difference"]["after"]["key"] == "first-accept"
    assert delta["parent"] == original.digest() and delta["net"] == 0
    assert len(delta["shipments"]) == 16 and delta["shipments"]["P2"] == [
        "missed",
        "missed",
    ]
    assert any("slots" in r.result for r in branch.log if r.key == "second-accept")
    assert len(delta["unresolved"]) == 13


def test_c27_unfinished():
    sim = Replay.start(Fleet.reference(), Scenario(horizon=10), [])
    sim.advance(10)
    stats = summarize(sim)
    assert stats["on_time_rate"] is None and len(stats["outstanding"]) == 16
    assert stats["terminal_paise"] == 16 * 85000
    assert stats["observed_recovery_rate"] is None


def test_c27_dispute():
    f = Fleet.reference()
    for kind, v in [("load", "A"), ("offer", "A"), ("accept", "B"), ("release", "A")]:
        f = transition(
            f,
            Action(
                kind=kind,
                vehicle=v,
                items=["P8"],
                other="B" if kind == "offer" else None,
            ),
        )
    sim = Replay.start(
        f,
        Scenario(horizon=310),
        [
            Event(
                tick=298,
                key="review",
                kind="request",
                expires=500,
                action=Action(kind="load", vehicle="C", items=["P5"]),
            )
        ],
    )
    sim.advance(310)
    stats = summarize(sim)
    assert stats["pending_confirmations"] == ["P8"] and stats["jobs"] == {
        "review": "pending"
    }
    assert stats["shipments"]["P8"] == "disputed"
    assert sim.fleet.free("A").grams == sim.fleet.free("B").grams == 7000
