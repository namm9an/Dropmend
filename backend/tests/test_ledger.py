from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import text

from dropmend.operations.fleet import Action
from dropmend.operations.ledger import Conflict, Ledger, Observation, migrate


def event(n, kind, v="A", items=(), **kw):
    return Observation(
        event_id=f"e{n}",
        source_sequence=n,
        action=Action(kind=kind, vehicle=v, items=list(items), **kw),
    )


def setup(db):
    migrate(db)
    ledger = Ledger(db)
    return ledger, ledger.create("demo")


def test_c06_race(database):
    ledger, s = setup(database)
    for e in [
        event(1, "load", "B", [f"P{i}" for i in range(1, 8)]),
        event(2, "load", "A", ["P9"]),
        event(3, "load", "C", ["P10"]),
        event(4, "offer", "A", ["P9"], other="B"),
        event(5, "offer", "C", ["P10"], other="B"),
    ]:
        ledger.submit(s, e)
    gate = Barrier(2)

    def claim(i):
        e = event(1, "accept", "B", [f"P{i}"])
        e.source = e.event_id = f"scanner{i}"
        gate.wait(timeout=10)
        try:
            Ledger(database).submit(s, e)
            return "ok"
        except ValueError as exc:
            assert "slots" in str(exc)
            return "full"

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(claim, [9, 10])) == ["full", "ok"]
    state = ledger.state(s)
    assert state.fleet.free("B").slots == 0
    assert (
        sum(
            p.exchange is not None and p.exchange.state == "reserved"
            for p in state.fleet.parcels.values()
        )
        == 1
    )
    assert state.position == 6


def test_c07_duplicate_gap(database):
    ledger, s = setup(database)
    e = event(1, "load", items=["P1"])
    receipt = ledger.submit(s, e)
    assert ledger.submit(s, e) == receipt
    with pytest.raises(Conflict, match="mismatch"):
        ledger.submit(s, event(1, "load", items=["P2"]))
    with pytest.raises(Conflict, match="snapshot"):
        ledger.submit(s, event(3, "depart"))
    with pytest.raises(Conflict, match="snapshot"):
        ledger.submit(s, event(2, "depart"))
    current = ledger.state(s)
    assert current.position == 1
    with pytest.raises(Conflict, match="snapshot"):
        ledger.submit(s, event(2, "depart"))
    retry = event(2, "depart")
    retry.expected_cursor = current.cursor
    ledger.submit(s, retry)
    with database.connect() as c:
        assert c.scalar(text("select count(*) from quarantine")) == 1


def test_c10_restart(database):
    ledger, s = setup(database)
    receipt = ledger.submit(s, event(1, "load", items=["P1"]))
    database.dispose()
    other = Ledger(database)
    consumer = {}
    for work, observation in other.pending(s):
        consumer[work.cursor] = observation
        other.ack(s, work.cursor)
    assert consumer == {receipt.cursor: event(1, "load", items=["P1"])}
    database.dispose()
    assert other.pending(s) == []
    assert other.state(s).fleet.parcels["P1"].holder == "A"


def test_c47_rollback(database):
    migrate(database, "001")
    ledger = Ledger(database)
    s = ledger.create("demo")
    ids = [f"P{i}" for i in range(1, 9)]
    for e in [
        event(1, "load", items=ids),
        event(2, "offer", "A", ids, other="B"),
        event(3, "accept", "B", ids),
        event(4, "release", "A", ids),
    ]:
        ledger.submit(s, e)
    e = event(5, "receive", "B", ids[:7])
    assert ledger.submit(s, e) == ledger.submit(s, e)
    ledger.submit(s, event(6, "dispute", "B", ["P8"]))
    for target, down in [("head", False), ("001", True), ("head", False)]:
        migrate(database, target, rollback=down)
        assert ledger.submit(s, e).position == 5
        assert ledger.state(s).fleet.free("B").slots == 0
        assert len(ledger.pending(s)) == 6
    with pytest.raises(ValueError):
        ledger.submit(s, event(7, "restore", "A", ["P8", "P1"]))
    database.dispose()
    state = Ledger(database).state(s)
    assert state.position == 6 and len(ledger.pending(s)) == 6
    assert state.fleet.parcels["P8"].holder == "transfer:A:B"
    assert state.fleet.free("A").slots == 7 and state.fleet.free("B").slots == 0
    assert sum(p.holder == "B" for p in state.fleet.parcels.values()) == 7


def test_c06_write_failure(database):
    from sqlalchemy.exc import IntegrityError

    ledger, s = setup(database)
    ledger.submit(s, event(1, "load", items=["P1"]))
    ledger.submit(s, event(2, "offer", "A", ["P1"], other="B"))
    before = ledger.state(s)
    with database.begin() as c:
        c.execute(
            text("ALTER TABLE branches ADD CONSTRAINT fail_commit CHECK(high_water<3)")
        )
    e = event(3, "accept", "B", ["P1"])
    with pytest.raises(IntegrityError, match="fail_commit"):
        ledger.submit(s, e)
    assert ledger.state(s) == before and len(ledger.pending(s)) == 2
    with database.begin() as c:
        c.execute(text("ALTER TABLE branches DROP CONSTRAINT fail_commit"))
    assert (
        ledger.submit(s, e).position == 3 and ledger.state(s).fleet.free("B").slots == 7
    )
