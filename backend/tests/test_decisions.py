from tests.test_dispatch import begin, driver, send
from tests.test_recovery_api import call, choose, connect, report, setup, view, vote


def test_dec02_wait(database):
    c, u = setup(database)
    doc = report(c, u, repair=500)
    assert doc["wait"]["approvable"] is False
    assert all(o["kind"] != "wait" for o in doc["options"])
    assert "wait" not in report(c, u)


def test_dec03_floor(database):
    from dropmend.recovery.proposals import Exposure

    for loss in range(1, 101):
        for limit in range(loss + 1):
            floor = Exposure(loss_paise=loss, limit_paise=limit).floor()
            assert 90 <= floor <= 100 and (100 - floor) * loss <= 100 * limit
            assert floor == 90 or (101 - floor) * loss > 100 * limit
    c, u = setup(database)
    risk = {"loss_paise": 101, "limit_paise": 1}
    assert report(c, u, exposure=risk)["evidence"]["floor_percent"] == 100
    call(c, u, "report", vehicle="A", safe=True, exposure=risk, status=422)


def test_dec04_budget(database):
    from dropmend.operations.ledger import Ledger, Scope
    from dropmend.recovery.proposals import Report, propose

    _, u = setup(database)
    state = Ledger(database).state(Scope(owner="demo", run=u.split("/")[-1]))
    msg = Report(op="report", vehicle="A", safe=True)
    for remaining in (0, 9999, 10000, 14999, 15000, 24999, 25000):
        d = propose(
            state,
            msg,
            1,
            {},
            payments={
                "a": {"driver": "B", "effect_id": "e", "paise": 60000 - remaining}
            },
        )
        costs = {sum(a["pay"] for a in o["actions"]) for o in d["options"]}
        assert costs == {x for x in (10000, 15000, 25000) if x <= remaining}
        assert d["evidence"]["remaining_paise"] == remaining
        if remaining >= 15000:
            assert choose(d, "B")["workload_review"]
            assert not choose(d, "C")["workload_review"]


def test_dec05_consent(database):
    c, u, (k,) = begin(database, window=True)
    send(connect(database, "worker"), u, k)
    call(connect(database, "gate"), u, "reply", effect=k, until=16000)

    def selected():
        return next(
            x
            for x in view(c, u)["choices"]
            if x["choice"] == "approve" and x["features"]["kind"] == "window"
        )

    row = selected()
    assert row["consent"] == "accepted" and row["outcome"] == "unresolved"
    k = vote(c, u, choose(view(c, u)["round"]))["effect_ids"][0]
    send(connect(database, "worker"), u, k)
    b = connect(database, "B")
    driver(b, u, k, "accept", ["P1"])
    call(c, u, "tick", seconds=30)
    driver(connect(database, "A"), u, k, "release", ["P1"])
    driver(b, u, k, "receive", ["P1"])
    driver(b, u, k, "depart")
    driver(b, u, k, "move", node="Gate")
    driver(b, u, k, "deliver", ["P1"])
    assert selected()["outcome"] == "completed"


def test_dec07_handoff(database):
    c, u = setup(database)
    d = report(c, u, ttl=1)
    assert not d["options"]
    doc = view(c, u)
    assert doc["owner"] == "demo" and doc["next_review"] == 60 and doc["reason"]
    call(
        c,
        u,
        "review",
        cursor=doc["cursor"],
        round_id=d["round_id"],
        evidence="dispatch",
    )


def test_dec08_freshness(database):
    for age in (270, 271, 300, 301):
        c, u = setup(database)
        report(c, u)
        call(c, u, "tick", seconds=age)
        d = report(c, u)
        assert bool(d["options"]) == (age == 270)
        if age == 270:
            assert choose(d)["expiry"] == 301
            k = vote(c, u, choose(d))["effect_ids"][0]
            call(c, u, "tick", seconds=31)
            call(connect(database, "worker"), u, "claim", effect=k, status=409)
            assert not view(c, u)["locked"]


def test_dec05_provider(database):
    c, u, (k,) = begin(database, window=True)
    send(connect(database, "worker"), u, k, "reject")
    row = next(x for x in view(c, u)["choices"] if x["choice"] == "approve")
    assert row["consent"] == "unconfirmed"
    assert row["outcome"] == "unresolved"


def test_dec06_repeat(database):
    c, u, (k,) = begin(database, 2)
    ids = send(connect(database, "worker"), u, k)["action"]["parcels"]
    a, b = connect(database, "A"), connect(database, "B")
    driver(b, u, k, "accept", ids)
    call(c, u, "tick", seconds=30)
    driver(a, u, k, "release", ids)
    driver(b, u, k, "receive", ids[:1])
    call(c, u, "tick", seconds=90)
    driver(a, u, k, "restore", ids[1:])
    d = report(c, u)
    assert d["evidence"]["remaining_paise"] == 52500
    opt = choose(d)
    assert opt["assignment_gap"] == 2
    vote(c, u, opt, status=409)
    vote(c, u, opt, reason="only helper at depot")
