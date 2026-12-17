from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import event, text

from dropmend.operations.ledger import Ledger, migrate
from dropmend.recovery import workflow
from tests.test_api import post
from tests.test_dispatch import begin, expire_worker, send
from tests.test_recovery_api import call, choose, connect, report, setup, view, vote


def test_eng01_versions(database):
    c, u = setup(database)
    report(c, u)
    assert view(c, u)["schema_version"] == 1
    with database.begin() as db:
        db.execute(
            text("UPDATE recovery SET document=document-'schema_version'-'checksum'")
        )
    assert view(c, u)["schema_version"] == 1
    call(c, u, "tick", seconds=1)
    with database.begin() as db:
        db.execute(
            text(
                "UPDATE recovery SET document=jsonb_set(document,'{schema_version}','999')"
            )
        )
    assert c.get(u + "/recovery").status_code == 409
    call(c, u, "tick", seconds=1, status=409)
    assert post(c, u, 3, "absent", "B").status_code == 409


def test_eng02_approved_snapshot(database, monkeypatch):
    c, u = setup(database)
    option = choose(report(c, u))
    d = vote(c, u, option, key="saved")
    monkeypatch.setattr(workflow, "POLICY", "future")
    assert vote(c, u, option, key="saved") == d
    assert view(c, u)["winner"]["approval"] == option["approval"]
    k = d["effect_ids"][0]
    call(connect(database, "worker"), u, "claim", effect=k, status=409)
    with database.begin() as db:
        db.execute(
            text(
                "UPDATE recovery SET document=jsonb_set(document, ARRAY['effects',:key,'action','pay'],'1')"
            ),
            {"key": k},
        )
    assert c.get(u + "/recovery").status_code == 409


def test_eng03_clocks(database, monkeypatch):
    c, u, (k,) = begin(database)
    w = connect(database, "worker")
    monkeypatch.setattr(workflow, "lease_time", lambda _: 1000.0)
    lease = call(w, u, "claim", effect=k)
    assert lease["lease_until"] == 1030
    call(c, u, "tick", seconds=40)
    assert view(c, u)["tick"] == 40
    monkeypatch.setattr(workflow, "lease_time", lambda _: 999.0)
    call(w, u, "send", effect=k, generation=1, status=409)
    monkeypatch.setattr(workflow, "lease_time", lambda _: 1030.0)
    call(w, u, "send", effect=k, generation=1, status=409)
    assert call(w, u, "claim", effect=k)["generation"] == 2


def test_eng04_migration_failure(database):
    migrate(database, "003")

    def stop(conn, cursor, statement, *args):
        if "CREATE TABLE recovery_requests" in statement:
            raise RuntimeError("stop DDL")

    event.listen(database, "before_cursor_execute", stop)
    try:
        with pytest.raises(RuntimeError, match="stop DDL"):
            migrate(database)
    finally:
        event.remove(database, "before_cursor_execute", stop)
    with database.begin() as db:
        assert db.scalar(text("SELECT to_regclass('recovery')")) is None
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == "003"
    migrate(database)
    migrate(database, "003", rollback=True)


def test_eng04_partial_restore(database):
    c, u, (k,) = begin(database)
    send(connect(database, "worker"), u, k)
    with database.begin() as db:
        db.execute(text("DELETE FROM sandbox_receipts"))
    assert c.get(u + "/recovery").status_code == 409
    with database.begin() as db:
        db.execute(text("DELETE FROM recovery"))
    call(c, u, "report", vehicle="A", safe=True, status=409)
    assert post(c, u, 3, "load", "C", ["P3"]).status_code == 409


def test_eng04_uncertain_restore(database):
    c, u, (k,) = begin(database)
    send(connect(database, "worker"), u, k, "lost")
    with database.begin() as db:
        db.execute(text("DELETE FROM sandbox_receipts"))
    assert c.get(u + "/recovery").status_code == 409
    call(
        c,
        u,
        "resolve",
        effect=k,
        generation=1,
        evidence="case",
        applied=False,
        status=409,
    )


def test_eng05_guard(database):
    _c, u, (k,) = begin(database)
    send(connect(database, "worker"), u, k)
    with database.begin() as db:
        db.execute(text("DELETE FROM recovery"))
    for table in ("recovery_requests", "sandbox_receipts"):
        with database.connect() as db, db.begin():
            db.execute(
                text(
                    "DELETE FROM "
                    + (
                        "sandbox_receipts"
                        if table == "recovery_requests"
                        else "recovery_requests"
                    )
                )
            )
            with pytest.raises(RuntimeError, match="preserve"):
                from alembic import command
                from alembic.config import Config

                cfg = Config()
                cfg.set_main_option("script_location", "migrations")
                cfg.attributes["connection"] = db
                command.downgrade(cfg, "003")
            assert db.scalar(text("SELECT count(*) FROM " + table))
            db.rollback()


def test_eng06_resolution(database):
    for outcome in ("lost", "unknown"):
        c, u, (k,) = begin(database)
        w = connect(database, "worker")
        send(w, u, k, outcome)
        msg = {
            "effect": k,
            "generation": 3,
            "evidence": "case-1048",
            "applied": outcome == "lost",
        }
        call(c, u, "resolve", **msg, status=409)
        for _ in range(2):
            expire_worker(database, k)
            call(w, u, "claim", effect=k)
        expire_worker(database, k)
        call(w, u, "claim", effect=k)
        database.dispose()
        assert view(c, u)["locked"]
        call(w, u, "resolve", **msg, status=403)
        call(c, u, "resolve", **{**msg, "applied": outcome != "lost"}, status=409)
        r = call(c, u, "resolve", key="resolved", **msg)
        assert r == call(c, u, "resolve", key="resolved", **msg)
        assert r["attempts"] == 1 and r["resolution"]["evidence"] == "case-1048"
        for reader in (w, connect(database, "B")):
            assert "case-1048" not in reader.get(u + "/recovery").text
        assert view(c, u)["events"][-1]["request"]["evidence"] == "case-1048"
        assert not view(c, u)["locked"]
        call(w, u, "send", effect=k, generation=3, status=409)


def test_eng07_fork(database):
    c, u = setup(database)
    body = {
        "cursor": c.get(u + "/state").json()["cursor"],
        "scenario": {"horizon": 100},
    }

    def fork(key):
        return c.post(u + "/forks", json=body, headers={"Idempotency-Key": key})

    with ThreadPoolExecutor(2) as pool:
        a, b = list(pool.map(fork, ["same", "same"]))
    assert a.status_code == b.status_code == 201 and a.json() == b.json()
    database.dispose()
    assert fork("same").json() == a.json()
    assert fork("new").json()["branch"] != a.json()["branch"]
    body["scenario"]["horizon"] = 101
    assert fork("same").status_code == 409
    with database.begin() as db:
        assert db.scalar(text("select count(*) from replay_states")) == 2


def test_eng08_limits(database, monkeypatch):
    from dropmend.simulation import store

    c, u = setup(database)
    body = {
        "cursor": c.get(u + "/state").json()["cursor"],
        "scenario": {"horizon": 100},
    }
    with store.work_slot(), store.work_slot():
        assert c.post(u + "/forks", json=body).status_code == 503
        call(c, u, "report", vehicle="A", safe=True, status=503)
        assert c.get(u + "/state").is_success
    monkeypatch.setattr(store, "MAX_BYTES", 100)
    assert c.post(u + "/forks", json=body).status_code == 413
    with database.begin() as db:
        assert db.scalar(text("select count(*) from replay_states")) == 0
    assert report(c, u)["options"]


def test_eng09_trace(database):
    from tests.test_dispatch import driver

    c, u, (k,) = begin(database)
    send(connect(database, "worker"), u, k)
    b = connect(database, "B")
    driver(b, u, k, "accept", ["P1"])
    call(c, u, "tick", seconds=30)
    driver(connect(database, "A"), u, k, "release", ["P1"])
    driver(b, u, k, "receive", ["P1"])
    d = view(c, u)
    trace = d["round"]["round_id"]
    assert d["events"][0]["round_id"] == trace == d["events"][-1]["round_id"]
    assert d["round"]["evidence"]["event_id"] == "evt-2"
    assert d["effects"][k]["decision"] == d["winner"]["decision_id"]
    assert d["payments"][k + "/P1"]["effect_id"] == k
    assert d["outcome"]["round_id"] == trace
    assert "payments" not in view(b, u)


def test_eng12_agent_denied(database):
    from fastapi.testclient import TestClient

    from dropmend.main import create_app

    c, u, (k,) = begin(database)
    s = view(c, u)
    agent = TestClient(
        create_app(Ledger(database), {"bot": "demo"}, roles={"bot": ("agent", "test")}),
        headers={"Authorization": "Bearer bot", "X-Branch-ID": "root"},
    )
    for op, payload in [
        ("report", {"vehicle": "A", "safe": True}),
        ("claim", {"effect": k}),
        ("tick", {"seconds": 100}),
        ("decide", dict(**s["winner"]["approval"], disposition="approve")),
        (
            "resolve",
            {"effect": k, "generation": 3, "evidence": "fake", "applied": False},
        ),
    ]:
        call(agent, u, op, status=403, **payload)
    assert post(agent, u, 3, "breakdown", "B").status_code == 403
    assert view(c, u) == s


def test_arc01_legacy(database):
    c, u, _ = begin(database)
    with database.begin() as db:
        db.execute(
            text(
                """UPDATE recovery SET document=jsonb_set(document-'checksum'-'schema_version','{locked}','false')"""
            )
        )
    before = c.get(u + "/state").json()
    assert post(c, u, 3, "load", "C", ["P3"]).status_code == 409
    assert c.get(u + "/state").json() == before
    c, u = setup(database)
    report(c, u)
    with database.begin() as db:
        db.execute(
            text("UPDATE recovery SET document=document-'checksum'-'schema_version'")
        )
    assert post(c, u, 3, "load", "C", ["P3"]).is_success


def test_arc02_history(database):
    c, u = setup(database, 1)
    opt = choose(report(c, u))
    a = vote(c, u, opt, key="old")
    send(connect(database, "worker"), u, a["effect_ids"][0], "reject")
    vote(c, u, choose(report(c, u)), key="new")
    assert vote(c, u, opt, key="old") == a
    for key in ("old", "new"):
        with database.begin() as db:
            db.execute(
                text(
                    "UPDATE recovery_requests SET result=jsonb_set(result,'{effect_ids}','[]') WHERE request_key=:k"
                ),
                {"k": key},
            )
        current = opt if key == "old" else choose(view(c, u)["round"])
        vote(c, u, current, key=key, status=409)


def test_arc04_split(database):
    for order in (("unknown", "ok"), ("ok", "lost")):
        c, u, ids = begin(database, 2, "BC")
        w = connect(database, "worker")
        for k, outcome in zip(ids, order, strict=True):
            send(w, u, k, outcome)
        d = view(c, u)
        assert d["status"] == "reconcile" and d["locked"]
        assert post(c, u, 3, "load", "C", ["P3"]).status_code == 409
        if order[1] == "lost":
            call(w, u, "lookup", effect=ids[1], generation=1)
            assert view(c, u)["status"] == "awaiting_response"


def test_arc05_extension(database):
    c, u, (k,) = begin(database, window=True)
    send(connect(database, "worker"), u, k)
    call(connect(database, "gate"), u, "reply", effect=k, until=15500)
    database.dispose()
    evidence = view(c, u)["round"]["evidence"]
    state = c.get(u + "/state").json()
    assert (evidence["cursor"], evidence["event_id"]) == (
        state["cursor"],
        state["event_id"],
    )


def test_arc06_late(database):
    c, u, (k,) = begin(database, window=True)
    old = view(c, u)["round"]["round_id"]
    send(connect(database, "worker"), u, k)
    gate = connect(database, "gate")
    call(gate, u, "reply", effect=k, until=15500)
    report(c, u)
    current = view(c, u)["round"]
    assert call(gate, u, "reply", effect=k, until=16000)["status"] == "ignored"
    d = view(c, u)
    assert d["events"][-1]["round_id"] == old and d["round"] == current

    with database.begin() as db:
        db.execute(
            text(
                """UPDATE recovery SET document=jsonb_set(document-'checksum'-'schema_version','{history}','[]')"""
            )
        )
    assert c.get(u + "/recovery").status_code == 409
    call(gate, u, "reply", effect=k, until=16000, status=409)
