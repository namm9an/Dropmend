from dropmend.operations.fleet import Action, Fleet
from dropmend.simulation.engine import Event, Replay, Scenario
from dropmend.simulation.models import Fact


def report(
    key,
    visible,
    source,
    text,
    *,
    vehicle="A",
    category="stop",
    occurred=100,
    since=0,
    revision=0,
):
    return Event(
        tick=visible,
        key=key,
        kind="report",
        fact=Fact(
            vehicle=vehicle,
            revision=revision,
            source=source,
            text=text,
            category=category,
            occurred=occurred,
            since=since,
        ),
    )


def test_c14_long_key():
    key = "q" * 128
    sim = Replay.start(
        Fleet.reference(),
        Scenario(horizon=100),
        [request(key, 1, 99), Event(tick=25, key="a" * 128, kind="approve", ref=key)],
    )
    sim.advance(100)
    assert sim.jobs[key].result == "acknowledged"
    assert not any(r.result.startswith("rejected") for r in sim.log)
    assert sim.fleet.parcels["P1"].holder == "B"


def test_c48_live_cutoff():
    sim = Replay.start(
        Fleet.reference(),
        Scenario(horizon=200),
        [report("a", 120, "scanner", "one"), report("b", 120, "driver", "two")],
    )
    sim.advance(120, budget=1)
    before = sim.capture(request("first", 120))
    sim.advance(120)
    after = sim.capture(request("second", 120))
    before.evaluate()
    after.evaluate()
    assert (before.cursor, after.cursor) == (1, 2) and before.tick == after.tick == 120
    assert '"two"' not in before.visible and '"two"' in after.visible
    assert before.candidate_hash != after.candidate_hash


def request(key, t, expiry=200):
    return Event(
        tick=t,
        key=key,
        kind="request",
        expires=expiry,
        action=Action(kind="load", vehicle="B", items=["P1"]),
    )


def test_c12_twin_worlds():
    worlds = []
    for seed, secret in [(12, "repair"), (93, "outage")]:
        sim = Replay.start(
            Fleet.reference(),
            Scenario(seed=seed, horizon=200),
            [request("decision", 110), report("later", 120, "shop", secret)],
        )
        sim.advance(130)
        job = sim.jobs["decision"]
        assert (
            job.result == "ready" and secret not in job.visible and job.candidate_hash
        )
        worlds.append(job)
    assert worlds[0] == worlds[1]


def test_c48_admission():
    sim = Replay.start(
        Fleet.reference(),
        Scenario(horizon=300),
        [
            request("old", 110),
            report("late", 120, "gps", "stopped"),
            request("new", 120),
            Event(tick=131, key="confirm", kind="approve", ref="old"),
            Event(tick=141, key="confirm-new", kind="approve", ref="new"),
        ],
    )
    sim.advance(130)
    old, new = sim.jobs["old"], sim.jobs["new"]
    assert (
        "stopped" not in old.visible
        and "stopped" in new.visible
        and old.cursor < new.cursor
    )
    assert old.tick == 110 and old.result == "ready" and new.result == "pending"
    sim.advance(142)
    assert old.result == "replan" and new.result == "awaiting_ack"
    assert old.candidate_hash != new.candidate_hash
    sim.advance(146)
    assert new.result == "acknowledged" and sim.fleet.parcels["P1"].holder == "B"


def test_c48_cursor():
    events = [
        report("first", 120, "operator", "original"),
        report("second", 120, "driver", "revised"),
        request("check", 120),
    ]
    sim = Replay.start(Fleet.reference(), Scenario(horizon=200), events)
    sim.advance(120, budget=1)
    assert "second" not in sim.incidents["first"].facts
    sim.advance(120)
    assert sim.jobs["check"].cursor == 2 and "revised" in sim.jobs["check"].visible


def test_c34_incidents():
    sim = Replay.start(
        Fleet.reference(),
        Scenario(horizon=1800),
        [
            report("gps", 1020, "gps", "stationary 17 minutes", occurred=1020),
            report("active", 1021, "tms", "active", occurred=1000),
            report("voice", 1022, "driver", "mechanic aa raha hai", occurred=1021),
            report("window", 1023, "customer", "receive by 1 PM", occurred=1022),
            report("separate", 1024, "scanner", "lost item", category="loss"),
            report("another", 1025, "gps", "late", vehicle="B"),
            report("next", 1026, "gps", "next route", revision=1),
            report("later", 1150, "gps", "new stop", since=1100, occurred=1150),
        ],
    )
    sim.advance(1200)
    assert len(sim.incidents) == 5
    main = sim.incidents["gps"]
    assert list(main.facts) == ["gps", "active", "voice", "window"]
    assert main.severity == "watch" and "repair_eta" not in main.model_dump_json()


def test_c34_timer():
    f = Fleet.reference()
    f.parcels["P1"].closes = 660
    sim = Replay.start(
        f,
        Scenario(horizon=200),
        [
            Event(
                tick=0,
                key="load",
                action=Action(kind="load", vehicle="A", items=["P1"]),
            ),
            Event(tick=1, key="timer", kind="timer"),
            Event(tick=2, key="broken", action=Action(kind="breakdown", vehicle="A")),
        ],
    )
    sim.advance(1)
    incident = next(iter(sim.incidents.values()))
    assert incident.severity == "risk"
    sim.advance(2)
    assert incident.severity == "blocked" and len(incident.facts) == 2


def test_c14_expired():
    sim = Replay.start(
        Fleet.reference(),
        Scenario(horizon=200),
        [
            request("plan", 1, 40),
            Event(tick=40, key="late", kind="approve", ref="plan"),
        ],
    )
    sim.advance(40)
    assert (
        sim.jobs["plan"].result == "expired"
        and sim.fleet.parcels["P1"].holder == "Depot"
    )
