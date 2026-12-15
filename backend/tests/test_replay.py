import pytest

from dropmend.operations.fleet import Action, Fleet, transition
from dropmend.simulation.engine import Event, Replay, Scenario


def initial():
    f = Fleet.reference()
    f.parcels["P1"].closes = 660
    for a in (
        Action(kind="load", vehicle="A", items=["P1"]),
        Action(kind="depart", vehicle="A"),
    ):
        f = transition(f, a)
    return f


def cmd(t, key, kind, v="A", **kw):
    return Event(tick=t, key=key, action=Action(kind=kind, vehicle=v, **kw))


def test_c14_ties():
    sim = Replay.start(
        initial(),
        Scenario(horizon=700),
        [
            cmd(0, "go", "move", node="Gate"),
            cmd(600, "service", "deliver", items=["P1"]),
            cmd(660, "block", "close", "B", node="Gate"),
            Event(tick=660, key="metric", kind="sample"),
            cmd(660, "approval", "load", "B", items=["P3"]),
        ],
    )
    sim.advance(660)
    assert [r.priority for r in sim.log if r.tick == 660] == [0, 1, 4, 5]
    assert sim.fleet.parcels["P1"].status == "delivered"
    assert "unreachable" in sim.log[-2].result
    with pytest.raises(ValueError, match="closed"):
        sim.schedule(cmd(660, "late", "absent"))
    assert sim.fleet.tick == 660


def test_c55_pause_resume():
    f = Fleet.reference()
    for a in (
        Action(kind="load", vehicle="A", items=["P1"]),
        Action(kind="offer", vehicle="A", items=["P1"], other="B", seconds=20),
        Action(kind="accept", vehicle="B", items=["P1"]),
    ):
        f = transition(f, a)
    actions = [
        cmd(20, "release", "release", items=["P1"]),
        cmd(20, "stop", "breakdown", "C"),
    ]
    slow = Replay.start(f, Scenario(horizon=50), actions)
    fast = Replay.start(f, Scenario(horizon=50), actions[::-1])
    fast.advance(50)
    slow.advance(10)
    assert slow.fleet.free("B").slots == 7
    saved = slow.checkpoint()
    slow = Replay.restore(saved)
    slow.advance(50, budget=1)
    assert slow.fleet.tick == 20
    slow.advance(50)
    assert fast.digest() == slow.digest()
    assert slow.fleet.free("B").slots == 8
    assert [r.priority for r in slow.log] == [0, 2, 4]
    assert "not offered" in slow.log[-1].result or "exchange" in slow.log[-1].result
    with pytest.raises(ValueError):
        slow.advance(49)


def test_c13_process():
    import os
    import subprocess
    import sys

    root = Replay.start(
        initial(),
        Scenario(horizon=800, seed=124, jitter=17),
        [
            cmd(0, "depart", "move", node="Gate"),
            cmd(630, "drop", "deliver", items=["P1"]),
        ],
    )
    root.play(10)
    before = root.digest()
    root.play(20, 0)
    assert root.digest() == before
    child = root.fork("rescue")
    child.schedule(cmd(40, "incident", "breakdown", "B"))
    child.schedule(cmd(51, "second", "absent", "C"))
    saved = child.checkpoint()
    child.play(79, 10)
    run = """import sys
from dropmend.simulation.engine import Replay
s=Replay.restore(sys.stdin.read())
while s.status=='paused':s.advance(800,budget=1)
print(s.digest())"""
    out = subprocess.check_output(
        [sys.executable, "-c", run],
        text=True,
        input=saved,
        env={**os.environ, "PYTHONHASHSEED": "999"},
    )
    assert (
        out.strip() == child.digest() and child.parent_hash == root.digest() == before
    )
    assert (
        not child.fleet.vehicles["C"].available and root.fleet.vehicles["C"].available
    )
    rewind = Replay.restore(saved)
    rewind.advance(800)
    assert rewind.digest() == child.digest()
    with pytest.raises(ValueError, match="mismatch"):
        Replay.restore(saved.replace('"branch":"rescue"', '"branch":"other"'))


def test_c14_disputed():
    sim = Replay.start(
        initial(),
        Scenario(horizon=700),
        [
            cmd(0, "go", "move", node="Gate"),
            cmd(600, "deliver", "deliver", items=["P1"]),
            cmd(660, "cancel", "cancel", items=["P1"]),
        ],
    )
    sim.advance(700)
    assert (
        sim.conflicts == ["@finish-deliver"] and sim.fleet.parcels["P1"].holder == "A"
    )
    from dropmend.simulation.outcome import summarize

    stats = summarize(sim)
    assert stats["known"] == 0 and stats["shipments"]["P1"] == "disputed"


def test_c55_parallel():
    f = initial()
    f = transition(f, Action(kind="load", vehicle="B", items=["P2"]))
    f = transition(f, Action(kind="depart", vehicle="B"))
    sim = Replay.start(
        f,
        Scenario(horizon=700),
        [cmd(0, "a", "move", node="Gate"), cmd(0, "b", "move", "B", node="Market")],
    )
    sim.advance(420)
    assert (
        sim.fleet.vehicles["B"].node == "Market"
        and sim.fleet.vehicles["A"].node == "Depot"
    )
    sim.advance(600)
    assert sim.fleet.vehicles["A"].node == "Gate"


def test_c55_noise():
    params = Scenario(horizon=500, seed=99, jitter=300)
    draws = {
        name: params.draw(name, "A")
        for name in ("traffic", "outage", "service", "planning")
    }
    assert len(set(draws.values())) == 4
    params.draw("traffic", "another")
    assert params.draw("traffic", "A") == draws["traffic"]
    sim = Replay.start(
        initial(),
        Scenario(horizon=700),
        [
            cmd(0, "move", "move", node="Gate"),
            Event(tick=100, key="timer", kind="timer"),
        ],
    )
    sim.advance(100)
    assert not sim.incidents


def test_c14_approval_at_completion():
    sim = Replay.start(
        initial(),
        Scenario(horizon=750),
        [
            cmd(0, "go", "move", node="Gate"),
            cmd(600, "service", "deliver", items=["P1"]),
            Event(
                tick=601,
                key="review",
                kind="request",
                expires=690,
                action=Action(kind="load", vehicle="B", items=["P3"]),
            ),
            cmd(660, "closure", "close", "B", node="Gate"),
            Event(tick=660, key="approve", kind="approve", ref="review"),
        ],
    )
    sim.advance(659)
    assert sim.jobs["review"].result == "ready"
    sim.advance(660)
    assert sim.jobs["review"].result == "replan"
    assert sim.fleet.parcels["P1"].status == "delivered"
    assert sim.fleet.parcels["P3"].holder == "Depot"


def test_c12_hidden_travel():
    worlds = [
        Replay.start(
            initial(),
            Scenario(horizon=800, seed=seed, jitter=100),
            [cmd(0, "go", "move", node="Gate")],
        )
        for seed in (1, 2)
    ]
    for sim in worlds:
        sim.advance(100)
    assert worlds[0].costs == worlds[1].costs == 100
    assert worlds[0].state_hash() == worlds[1].state_hash()
    for sim in worlds:
        sim.advance(800)
    assert worlds[0].costs != worlds[1].costs


def test_c12_hidden_overrun():
    from tests.test_admission import request

    for kind in ("move", "deliver"):
        jobs = []
        results = set()
        for seed in range(12):
            f = initial()
            f.vehicles["A"].end = 670 if kind == "move" else 100
            if kind == "deliver":
                f.vehicles["A"].node = "Gate"
            event = (
                cmd(0, "go", "move", node="Gate")
                if kind == "move"
                else cmd(0, "go", "deliver", items=["P1"])
            )
            sim = Replay.start(
                f,
                Scenario(seed=seed, horizon=800, jitter=100),
                [event, request("decision", 1, 100)],
            )
            sim.advance(21)
            assert sim.log[0].result == "started"
            jobs.append(sim.jobs["decision"])
            sim.advance(800)
            results.add(next(r.result for r in sim.log if r.event.kind == "finish"))
            assert not sim.busy and not sim.in_transit
        assert all(j == jobs[0] for j in jobs)
        assert results == {"completed", "reconcile"}


def test_c14_moving_sender():
    sim = Replay.start(
        initial(),
        Scenario(horizon=800),
        [
            cmd(0, "offer", "offer", items=["P1"], other="B", seconds=700),
            cmd(1, "go", "move", node="Gate"),
            cmd(100, "accept", "accept", "B", items=["P1"]),
        ],
    )
    sim.advance(601)
    assert "busy" in sim.log[2].result and sim.fleet.free("B").slots == 8


def test_c34_known_delay():
    f = initial()
    f.parcels["P1"].closes = 700
    sim = Replay.start(
        f,
        Scenario(horizon=800),
        [
            cmd(0, "wait", "delay", seconds=100),
            Event(tick=1, key="check", kind="timer"),
        ],
    )
    sim.advance(1)
    assert "earliest 760" in str(sim.incidents)
    assert Replay.restore(sim.checkpoint()).incidents == sim.incidents


def test_c27_pending_finish():
    from dropmend.simulation.outcome import summarize

    sim = Replay.start(
        initial(),
        Scenario(horizon=800),
        [
            cmd(0, "go", "move", node="Gate"),
            cmd(600, "serve", "deliver", items=["P1"]),
            cmd(660, "block", "close", "B", node="Gate"),
        ],
    )
    sim.advance(660, budget=4)
    assert summarize(sim)["shipments"]["P1"] == "unfinished"
    sim.advance(660)
    assert summarize(sim)["shipments"]["P1"] == "on_time"


def test_c34_overdue_movement():
    sim = Replay.start(
        initial(),
        Scenario(horizon=800, seed=1, jitter=100),
        [cmd(0, "go", "move", node="Gate"), Event(tick=601, key="check", kind="timer")],
    )
    sim.advance(601)
    assert "earliest 661" in str(sim.incidents)
