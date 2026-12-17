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


def test_fix03_fix04_reordered_queue():
    import json

    s = Replay.start(
        Fleet.reference(),
        Scenario(horizon=50),
        [Event(kind="sample", key=str(i), tick=i) for i in (10, 20)],
    )
    data = json.loads(s.checkpoint())
    data["state"]["queue"].reverse()
    r = Replay.restore(json.dumps(data))
    for t, expected in [(15, [10]), (25, [10, 20])]:
        r.advance(t)
        s.advance(t)
        assert [e.tick for e in r.log] == expected
        assert r.digest() == s.digest()


def test_fix05_original_deadline():
    f = Fleet.reference()
    f.parcels["P1"].closes = 670
    s = Replay.start(
        f,
        Scenario(horizon=900),
        [
            cmd(0, "load", "load", items=["P1"]),
            cmd(2, "go", "depart"),
            cmd(3, "move", "move", node="Gate"),
            cmd(700, "serve", "deliver", items=["P1"]),
        ],
    )
    a, b = s.fork("a"), s.fork("b")
    b.schedule(cmd(1, "extend", "extend", items=["P1"], seconds=850))
    for x in (a, b):
        x.advance(900)
    assert compare(a, b)["recovered"] == []
    assert summarize(b)["shipments"]["P1"] == "missed"
    assert summarize(b)["revised_shipments"]["P1"] == "on_time"


def test_eng10_dimensions():
    s = Replay.start(Fleet.reference(), Scenario(horizon=100), [])
    a, b = s.fork("a"), s.fork("b")
    b.schedule(cmd(1, "wait", "delay", seconds=10))
    for x in a, b:
        x.advance(100)
    m = compare(a, b)["metrics"]
    assert m["simulated_travel_savings_paise"] == 0
    assert m["intervention_commands"] == [0, 1]
    assert m["customer_dissatisfaction"] is None
    assert m["driver_busy_seconds"][1]["B"] == 10
    assert m["net_savings_paise"] is None


def test_eng11_label_gate():
    import pytest

    from dropmend.simulation.outcome import training_labels

    f = Fleet.reference()
    f.parcels["P1"].closes = 670
    s = Replay.start(
        f,
        Scenario(horizon=900),
        [
            cmd(0, "load", "load", items=["P1"]),
            cmd(1, "extend", "extend", items=["P1"], seconds=850),
            cmd(2, "go", "depart"),
            cmd(3, "move", "move", node="Gate"),
            cmd(700, "serve", "deliver", items=["P1"]),
        ],
    )
    with pytest.raises(ValueError):
        training_labels(s)
    s.advance(900)
    assert training_labels(s) == {"P1": False}
    changed = s.model_copy(deep=True)
    changed.log[-1].tick -= 1
    with pytest.raises(ValueError):
        training_labels(changed)
    s.fleet.parcels["P1"].delivered_at = 901
    with pytest.raises(ValueError):
        training_labels(s)


def test_arc03_incomplete_evidence():
    import pytest

    from dropmend.simulation.outcome import training_labels

    f = Fleet.reference()
    f.parcels["P1"].closes = 670
    s = Replay.start(
        f,
        Scenario(horizon=900),
        [
            cmd(0, "load", "load", items=["P1"]),
            cmd(1, "extend", "extend", items=["P1"], seconds=850),
            cmd(2, "go", "depart"),
            cmd(3, "move", "move", node="Gate"),
            cmd(700, "serve", "deliver", items=["P1"]),
        ],
    )
    s.advance(900)
    assert training_labels(Replay.restore(s.checkpoint())) == {"P1": False}
    inherited = Replay.start(s.fleet, Scenario(horizon=1000), [])
    inherited.advance(1000)
    assert training_labels(inherited) == {}
    for fault in ("start", "deadline", "extension", "finish"):
        broken = s.model_copy(deep=True)
        if fault == "start":
            broken.log = [row for row in broken.log if row.key != "serve"]
        elif fault == "deadline":
            broken.fleet.parcels["P1"].original_closes = None
        else:
            broken.log.pop(1 if fault == "extension" else -1)
        with pytest.raises(ValueError):
            training_labels(broken)


def test_math_clock_partition():
    from dropmend.simulation.outcome import busy_seconds

    for t in (1, 30, 299, 300, 301, 600, 601):
        base = Replay.start(
            Fleet.reference(),
            Scenario(horizon=800),
            [
                cmd(0, "load", "load", items=["P1"]),
                cmd(1, "go", "depart"),
                cmd(2, "move", "move", node="Gate"),
            ],
        )
        base.advance(t)
        assert base.costs == max(0, t - 2)
        resumed = Replay.restore(base.checkpoint())
        resumed.advance(800)
        assert busy_seconds(resumed)["B"] == resumed.costs == 600
        base.advance(800)
        assert base.digest() == resumed.digest()
