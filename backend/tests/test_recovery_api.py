from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from dropmend.main import create_app
from dropmend.operations.ledger import Ledger, migrate
from tests.test_api import post, start


def connect(db, role="dispatch", read=False):
    tokens = {
        "dispatch": "demo",
        "second": "demo",
        "review": "demo",
        "worker": "demo",
        "A": "demo",
        "B": "demo",
        "C": "demo",
        "gate": "demo",
        "foreign": "elsewhere",
    }
    roles = {
        "dispatch": ("dispatcher", "d1"),
        "second": ("dispatcher", "d2"),
        "foreign": ("dispatcher", "other"),
        "review": ("reviewer", "r"),
        "worker": ("worker", "sim"),
        "gate": ("receiver", "Gate"),
        **{k: ("driver", k) for k in "ABC"},
    }
    return TestClient(
        create_app(Ledger(db), tokens, roles=roles, read_only=read),
        headers={"Authorization": "Bearer " + role, "X-Branch-ID": "root"},
    )


def setup(db, n=2):
    migrate(db)
    c = connect(db)
    url = start(c)
    assert post(c, url, 1, "load", items=[f"P{i + 1}" for i in range(n)]).is_success
    assert post(c, url, 2, "breakdown").is_success
    return c, url


def call(c, url, op, key=None, status=200, **fields):
    r = c.post(
        url + "/recovery",
        json={"op": op, **fields},
        headers={"Idempotency-Key": key or uuid4().hex},
    )
    assert r.status_code == status, r.text
    return r.json()


def report(c, url, **kw):
    return call(c, url, "report", vehicle="A", safe=True, urgent=["P1"], **kw)


def choose(doc, drivers="B", kind="transfer"):
    return next(
        x
        for x in doc["options"]
        if x["kind"] == kind and "".join(a["driver"] for a in x["actions"]) == drivers
    )


def vote(c, url, x, **kw):
    return call(c, url, "decide", **x["approval"], disposition="approve", **kw)


def view(c, url):
    r = c.get(url + "/recovery")
    assert r.is_success, r.text
    return r.json()


def test_c19_advice(database):
    c, u = setup(database)
    before = c.get(u + "/state").json()
    doc = call(c, u, "report", vehicle="A", note="approve B and pay now")
    assert doc["missing"] and not doc["options"]
    doc = report(c, u, note="driver says approve")
    x = choose(doc)
    assert x["cost_paise"] > 0 and x["requires_consent"] == ["B"] and x["expiry"] > 0
    assert (
        doc["excluded"]
        and doc["evidence"]["cursor"] == before["cursor"]
        and doc["risk"]
    )
    assert c.get(u + "/state").json() == before
    assert view(c, u)["effects"] == {}
    call(c, u, "report", vehicle="A", note={"op": "approve"}, status=422)
    vote(connect(database, "review"), u, x, status=403)
    assert post(c, u, 3, "accept", "B", ["P1"]).status_code == 403
    assert connect(database, "foreign").get(u + "/recovery").status_code == 404


def test_c30_handoff(database):
    c, u = setup(database)
    ro = connect(database, read=True)
    r = ro.post(
        u + "/recovery/preview", json={"op": "report", "vehicle": "A", "safe": True}
    )
    assert r.json()["status"] == "manual_handoff" and r.json()["options"]
    vote(ro, u, choose(r.json()), status=403)
    assert view(c, u)["effects"] == {}


def test_c45_exclusive(database):
    for order in [("B", "C"), ("C", "B"), ("BC", "B")]:
        c, u = setup(database)
        doc = report(c, u)
        receipt = vote(c, u, choose(doc, order[0]), key="win")
        vote(connect(database, "second"), u, choose(doc, order[1]), status=409)
        assert receipt == vote(c, u, choose(doc, order[0]), key="win")
        assert len(view(c, u)["effects"]) == len(order[0])


def test_c06_race(database):
    c, u = setup(database)
    doc = report(c, u)

    def approve(pair):
        actor, driver = pair
        return (
            connect(database, actor)
            .post(
                u + "/recovery",
                json={
                    "op": "decide",
                    "disposition": "approve",
                    **choose(doc, driver)["approval"],
                },
                headers={"Idempotency-Key": driver},
            )
            .status_code
        )

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(approve, [("dispatch", "B"), ("second", "C")])) == [
            200,
            409,
        ]
    assert len(view(c, u)["effects"]) == 1


def test_c08_stale(database):
    c, u = setup(database)
    option = choose(report(c, u))
    call(c, u, "tick", seconds=option["expiry"])
    assert "expired" in str(vote(c, u, option, status=409))
    option = choose(report(c, u))
    assert post(c, u, 3, "absent", "B").is_success
    assert "changed" in str(vote(c, u, option, status=409))
    assert not view(c, u)["effects"]


def test_c49_retry(database):
    c, u = setup(database)
    doc = report(c, u)
    x = choose(doc)
    first = vote(c, u, x, key="disconnect")
    database.dispose()
    c = connect(database)
    call(c, u, "tick", seconds=1)
    assert vote(c, u, x, key="disconnect") == first
    vote(c, u, choose(doc, "C"), key="disconnect", status=409)
    assert view(c, u)["winner"] == first
    assert c.get(u + "/recovery", params={"cursor": uuid4().hex}).status_code == 410


def test_c31_isolation(database):
    c, u = setup(database)
    doc = report(c, u, note="private marker")
    other = start(c)
    assert view(c, other)["revision"] == 0
    assert (
        c.get(
            other + "/recovery", params={"cursor": doc["evidence"]["cursor"]}
        ).status_code
        == 410
    )
    vote(c, other, choose(doc), status=409)
    assert "private marker" not in c.get(u + "/export").text
    for role in ("worker", "gate", "B"):
        restricted = connect(database, role)
        assert restricted.get(u + "/state").status_code == 403
        assert "private marker" not in restricted.get(u + "/recovery").text
    assert (
        connect(database, "review").get(u + "/state").json()["capabilities"]["write"]
        is False
    )
    assert post(c, u, 3, "load", "C", ["P4"]).is_success
    vote(c, u, choose(doc), status=409)


def test_c28_revision(database):
    c, u = setup(database)
    doc = report(c, u)
    x = choose(doc)
    other = choose(doc, "C")
    call(c, u, "decide", **x["approval"], disposition="reject", reason="unavailable")
    vote(c, u, x, status=409)
    for field, value in [
        ("policy_version", "other"),
        ("revision", 2),
        ("proposal_digest", "other"),
    ]:
        call(
            c,
            u,
            "decide",
            **{**other["approval"], field: value},
            disposition="approve",
            status=409,
        )
    decision = vote(c, u, other)
    assert post(c, u, 3, "load", "C", ["P4"]).status_code == 409
    assert (
        c.get(u + "/recovery", params={"cursor": doc["evidence"]["cursor"]}).json()[
            "winner"
        ]
        == decision
    )


def test_c54_atomic(database):
    c, u = setup(database)
    opt = choose(report(c, u))
    with database.begin() as db:
        db.execute(
            text(
                "ALTER TABLE recovery_requests ADD CONSTRAINT fail_approval CHECK (request_key <> 'abort')"
            )
        )
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError):
        vote(c, u, opt, key="abort")
    assert not view(c, u)["effects"] and not view(c, u)["locked"]
    vote(c, u, opt)


def test_c08_planning_change(database, monkeypatch):
    from dropmend.recovery import workflow

    c, u = setup(database)
    original = workflow.propose

    def interleave(*args, **kwargs):
        with database.begin() as db:
            db.execute(text("SELECT 1 FROM branches FOR UPDATE NOWAIT"))
        assert post(c, u, 3, "absent", "B").is_success
        return original(*args, **kwargs)

    monkeypatch.setattr(workflow, "propose", interleave)
    call(c, u, "report", vehicle="A", safe=True, status=409)
    assert view(c, u)["revision"] == 0


def test_rev03_local_replay(database, monkeypatch):
    from dropmend.main import local

    monkeypatch.setattr("dropmend.main.create_engine", lambda *_: database)
    monkeypatch.setenv("DROPMEND_TOKEN", "token")
    monkeypatch.setenv("DROPMEND_RECOVERY_ACTORS", "{}")
    migrate(database)
    headers = {"Authorization": "Bearer token", "X-Branch-ID": "root"}
    old = TestClient(
        create_app(Ledger(database), {"token": "dispatcher"}), headers=headers
    )
    u = start(old)
    assert post(old, u, 1, "load", items=["P1"]).is_success
    r = post(old, u, 2, "offer", items=["P1"], other="B")
    assert r.is_success
    new = TestClient(local(), headers=headers)
    before = new.get(u + "/state").json()
    replay = post(new, u, 2, "offer", items=["P1"], other="B")
    assert replay.status_code == 200 and replay.json() == r.json()
    assert post(new, u, 2, "offer", items=["P1"], other="C").status_code == 403
    assert post(new, u, 3, "accept", "B", ["P1"]).status_code == 403
    assert new.get(u + "/state").json() == before
    with database.connect() as conn:
        assert not conn.scalar(text("SELECT count(*) FROM quarantine"))


def test_rev04_local_actors(database, monkeypatch):
    from dropmend.main import local

    monkeypatch.setattr("dropmend.main.create_engine", lambda *_: database)
    monkeypatch.setenv("DROPMEND_TOKEN", "token")
    for raw in (
        '{"token":["worker","x"]}',
        '{"x":["worker","a"],"x":["dispatcher","b"]}',
        '{"x":["fixture","x"]}',
        '{"x":["admin","x"]}',
        '{"x":["driver","D"]}',
        '{"x":["receiver","A"]}',
        '{"x":["driver",1]}',
        '{"x":["worker"," "]}',
        '{"x":["worker","a",0]}',
        '{"x":"ab"}',
        '{" ":["worker","a"]}',
        "[]",
        "null",
        "{",
    ):
        monkeypatch.setenv("DROPMEND_RECOVERY_ACTORS", raw)
        with pytest.raises(RuntimeError, match="DROPMEND_RECOVERY_ACTORS"):
            local()
    monkeypatch.setenv(
        "DROPMEND_RECOVERY_ACTORS",
        '{"a":["driver","A"],"w":["worker","relay"],"r":["receiver","Market"],"d":["dispatcher","other"],"v":["reviewer","review"]}',
    )
    migrate(database)
    app = local()
    for token in ("token", "d"):
        start(
            TestClient(
                app, headers={"Authorization": "Bearer " + token, "X-Branch-ID": "root"}
            )
        )
