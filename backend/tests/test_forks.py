from fastapi.testclient import TestClient
from sqlalchemy import text

from dropmend.main import create_app
from dropmend.operations.fleet import Action
from dropmend.operations.ledger import Ledger, Observation, migrate


def client(db, ro=False, owner="demo"):
    return TestClient(
        create_app(Ledger(db), {"key": owner}, read_only=ro),
        headers={"Authorization": "Bearer key", "X-Branch-ID": "root"},
    )


def test_c51_scope(database):
    migrate(database)
    store = Ledger(database)
    s = store.create("demo")
    first = store.submit(
        s,
        Observation(
            event_id="load",
            source_sequence=1,
            action=Action(kind="load", vehicle="A", items=["P1"]),
        ),
    )
    original = store.state(s)
    c = client(database)
    base = f"/v1/runs/{s.run}"
    body = {"cursor": first.cursor, "scenario": {"horizon": 100}}
    response = c.post(base + "/forks", json=body)
    assert response.status_code == 201, response.text
    branch = response.json()
    assert branch["branch"] != "root"
    database.dispose()
    c = client(database)
    header = {"X-Branch-ID": branch["branch"]}
    job = {
        "cursor": branch["cursor"],
        "until": 30,
        "events": [
            {"tick": 10, "key": "fail", "action": {"kind": "breakdown", "vehicle": "A"}}
        ],
    }
    assert (
        client(database, True)
        .post(base + "/advance", headers=header, json=job)
        .status_code
        == 403
    )
    assert (
        client(database, owner="other")
        .post(base + "/advance", headers=header, json=job)
        .status_code
        == 404
    )
    assert c.post(base + "/advance", json=job).status_code == 404
    r = c.post(base + "/advance", headers=header, json=job)
    assert r.status_code == 200, r.text
    assert r.json()["outcome"]["destination"] == "sandbox"
    assert r.json()["log"][-1]["result"] == "applied"
    database.dispose()
    assert (
        client(database).post(base + "/advance", headers=header, json=job).json()
        == r.json()
    )
    assert (
        c.post(base + "/advance", headers=header, json={**job, "until": 31}).status_code
        == 409
    )
    assert (
        c.post(
            base + "/observations",
            headers=header,
            json={
                "source_sequence": 1,
                "event_id": "wrong",
                "action": {"vehicle": "A", "kind": "absent"},
            },
        ).status_code
        == 404
    )
    assert store.state(s) == original
    assert [p[0] for p in store.pending(s)] == [first]
    assert (
        c.get(
            base + "/replay", headers=header, params={"cursor": branch["cursor"]}
        ).json()
        == branch
    )
    with database.connect() as db:
        assert db.scalar(text("select count(*) from events where pending")) == 1


def test_c51_shadow(database):
    migrate(database)
    c = client(database)
    run = c.post("/v1/runs", json={"scenario": "depot-v1"}).json()["run"]
    path = "/v1/runs/" + run
    cursor = c.get(path + "/state").json()["cursor"]
    res = c.post(
        path + "/forks",
        json={"cursor": cursor, "scenario": {"horizon": 100}, "mode": "shadow"},
    ).json()
    h = {"X-Branch-ID": res["branch"]}
    job = {
        "cursor": res["cursor"],
        "until": 50,
        "events": [
            {
                "tick": 0,
                "key": "dispatch",
                "action": {"kind": "load", "vehicle": "A", "items": ["P1"]},
            }
        ],
    }
    database.dispose()
    resumed = client(database)
    out = resumed.post(path + "/advance", json=job, headers=h).json()
    assert (
        out["log"][0]["result"] == "manual_handoff"
        and out["outcome"]["destination"] == "none"
    )
    assert (
        resumed.post(
            path + "/forks",
            json={"cursor": out["cursor"], "mode": "simulation"},
            headers=h,
        ).status_code
        == 422
    )
    with database.connect() as db:
        assert db.scalar(text("select count(*) from events where pending")) == 0


def test_c13_rewind(database):
    migrate(database)
    c = client(database)
    run = c.post("/v1/runs", json={"scenario": "depot-v1"}).json()["run"]
    path = "/v1/runs/" + run
    origin = c.get(path + "/state").json()
    parent = c.post(
        path + "/forks", json={"cursor": origin["cursor"], "scenario": {"horizon": 100}}
    ).json()
    h = {"X-Branch-ID": parent["branch"]}
    mid = c.post(
        path + "/advance",
        headers=h,
        json={
            "cursor": parent["cursor"],
            "until": 10,
            "events": [
                {
                    "key": "request",
                    "tick": 2,
                    "kind": "request",
                    "expires": 80,
                    "action": {"kind": "load", "vehicle": "A", "items": ["P1"]},
                }
            ],
        },
    ).json()
    assert mid["decisions"]["request"]["result"] == "pending"
    branches = []
    for variation in (
        [],
        [{"tick": 30, "key": "approval", "kind": "approve", "ref": "request"}],
    ):
        fork = c.post(path + "/forks", headers=h, json={"cursor": mid["cursor"]}).json()
        child = {"X-Branch-ID": fork["branch"]}
        result = c.post(
            path + "/advance",
            headers=child,
            json={"cursor": fork["cursor"], "until": 100, "events": variation},
        ).json()
        assert result["parent"] == mid["digest"]
        branches.append(result)
    a, b = branches
    assert a["decisions"]["request"]["result"] == "expired"
    assert b["decisions"]["request"]["result"] == "acknowledged"
    diff = c.get(
        path + "/comparison",
        headers={"X-Branch-ID": a["branch"]},
        params={
            "cursor": a["cursor"],
            "other": b["branch"],
            "other_cursor": b["cursor"],
        },
    ).json()
    assert diff["first_difference"]["after"]["key"] == "approval"
    assert (
        c.get(path + "/replay", headers=h, params={"cursor": mid["cursor"]}).json()
        == mid
    )
    assert c.get(path + "/state").json() == origin


def test_c51_worker(database):
    import json
    import subprocess
    import sys

    migrate(database)
    c = client(database)
    run = c.post("/v1/runs", json={"scenario": "depot-v1"}).json()["run"]
    base = f"/v1/runs/{run}"
    snap = c.get(base + "/state").json()
    with database.connect() as db:
        schema = db.scalar(text("select current_schema()"))
    script = """import sys,os,json
from sqlalchemy import create_engine
from dropmend.operations.ledger import Ledger,Scope
from dropmend.simulation.store import Advance,advance
db=create_engine(os.environ["DROPMEND_DATABASE_URL"],connect_args={"options":"-csearch_path="+sys.argv[1]})
scope=Scope(run=sys.argv[2],branch=sys.argv[3],owner="demo")
print(json.dumps(advance(Ledger(db),scope,Advance.model_validate_json(sys.stdin.read()))))
"""
    outputs = []
    for mode in ("simulation", "simulation", "shadow"):
        branch = c.post(
            base + "/forks",
            json={"cursor": snap["cursor"], "mode": mode, "scenario": {"horizon": 40}},
        ).json()
        job = {
            "cursor": branch["cursor"],
            "until": 40,
            "events": [
                {
                    "key": "sim",
                    "tick": 1,
                    "action": {"kind": "load", "vehicle": "B", "items": ["P1"]},
                }
            ],
        }
        result = json.loads(
            subprocess.check_output(
                [sys.executable, "-c", script, schema, run, branch["branch"]],
                input=json.dumps(job),
                text=True,
            )
        )
        assert result["fleet"]["parcels"]["P1"]["holder"] == (
            "B" if mode == "simulation" else "Depot"
        )
        outputs.append(result)
    assert outputs[0]["branch"] != outputs[1]["branch"]
    for key in ("input_hash", "state_hash", "outcome_hash"):
        assert outputs[0][key] == outputs[1][key]
    assert c.get(base + "/state").json() == snap
    with database.connect() as db:
        assert db.scalar(text("select count(*) from events where pending")) == 0


def test_c51_failed_run(database, monkeypatch):
    from dropmend.simulation.engine import Replay

    migrate(database)
    c = client(database)
    run = c.post("/v1/runs", json={"scenario": "depot-v1"}).json()["run"]
    path = "/v1/runs/" + run
    cursor = c.get(path + "/state").json()["cursor"]
    fork = c.post(
        path + "/forks", json={"cursor": cursor, "scenario": {"horizon": 100}}
    ).json()

    def fail(self, event):
        self.fleet.vehicles["A"].available = False
        raise RuntimeError("private error")

    monkeypatch.setattr(Replay, "_apply", fail)
    h = {"X-Branch-ID": fork["branch"]}
    body = {
        "cursor": fork["cursor"],
        "until": 20,
        "events": [{"tick": 1, "key": "fault", "kind": "timer"}],
    }
    failed = c.post(path + "/advance", headers=h, json=body).json()
    assert failed["outcome"] == {"status": "failed", "quarantined": True}
    assert failed["fleet"] == fork["fleet"]
    assert failed["manifest"]["failure"] == {
        "key": "fault",
        "tick": 1,
        "kind": "timer",
        "error": "RuntimeError",
    }
    assert "private error" not in str(failed)
    assert (
        c.get(path + "/replay", headers=h, params={"cursor": failed["cursor"]}).json()
        == failed
    )
