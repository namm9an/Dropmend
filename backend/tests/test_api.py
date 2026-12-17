import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from dropmend.main import create_app
from dropmend.operations.adapters import Feed, RecordedFleet, normalize
from dropmend.operations.ledger import Ledger, Missing, Receipt, migrate


def client(database, read=False):
    return TestClient(
        create_app(
            Ledger(database), {"token": "demo", "outsider": "another"}, read_only=read
        ),
        headers={"Authorization": "Bearer token", "X-Branch-ID": "root"},
    )


def start(c):
    response = c.post("/v1/runs", json={"scenario": "depot-v1"})
    assert response.status_code == 201, response.text
    return "/v1/runs/" + response.json()["run"]


def post(c, url, n, kind, vehicle="A", items=(), **fields):
    return c.post(
        url + "/observations",
        json={
            "source_sequence": n,
            "event_id": f"evt-{n}",
            "action": dict(kind=kind, vehicle=vehicle, items=list(items), **fields),
        },
    )


def test_c54_compatibility(database):
    migrate(database, "001")
    c = client(database)
    url = start(c)
    initial = c.get(url + "/state").json()
    cursor = initial["cursor"]
    for i, (op, v) in enumerate(
        [
            ("load", "A"),
            ("offer", "A"),
            ("accept", "B"),
            ("release", "A"),
            ("receive", "B"),
        ],
        1,
    ):
        r = post(c, url, i, op, v, ["P1"], **({"other": "B"} if op == "offer" else {}))
        assert r.status_code == 200, r.text
    assert post(c, url, 6, "depart", "B").is_success
    assert post(c, url, 7, "move", "B", node="Gate").is_success
    assert post(c, url, 8, "deliver", "B", ["P1"]).is_success
    before = c.get(url + "/state").json()
    assert before["fleet"]["parcels"]["P1"]["holder"] == "customer:P1"
    history = c.get(url + "/events", params={"cursor": cursor}).text
    assert history.count("data: ") == 8 and "release" in history
    migrate(database)
    database.dispose()
    assert c.get(url + "/state").json() == before
    start_receipt = Receipt.model_validate_json(
        json.dumps({k: initial[k] for k in Receipt.model_fields})
    )
    feed = Feed(
        minutes={
            "Depot": {"Gate": 10.0, "Market": 7.0},
            "Gate": {"Depot": 9.0, "Market": 4.0},
            "Market": {"Gate": 5.0, "Depot": 8.0},
        },
        seen=dict.fromkeys("ABC", 0),
    )
    rows = [
        json.loads(line[6:])
        for line in history.splitlines()
        if line.startswith("data: ")
    ]
    recorded = RecordedFleet(start_receipt, feed, rows)
    recorded.state(recorded.scope).fleet.tick = 999
    recorded.events(recorded.scope, cursor)[0]["tick"] = 123
    assert recorded.state(recorded.scope).fleet.tick == 660
    assert recorded.events(recorded.scope, cursor)[0]["tick"] == 0
    with pytest.raises(Missing):
        RecordedFleet(
            start_receipt,
            feed,
            [*rows[:-1], {**rows[-1], "occurred_at": rows[0]["occurred_at"]}],
        )
    with pytest.raises(Missing):
        RecordedFleet(start_receipt, feed, rows[1:])
    with pytest.raises(ValueError, match="graph"):
        RecordedFleet(start_receipt, Feed(minutes={}, seen={}), [])
    with pytest.raises(Missing):
        RecordedFleet(
            start_receipt,
            feed,
            [
                rows[0],
                dict(
                    rows[1],
                    observation=rows[0]["observation"],
                    event_id=rows[0]["event_id"],
                ),
            ],
        )
    ro = TestClient(
        create_app(RecordedFleet(start_receipt, feed, rows), {"token": "demo"}),
        headers={"Authorization": "Bearer token", "X-Branch-ID": "root"},
    )
    assert post(ro, url, 9, "load", items=["P2"]).status_code == 403
    assert ro.get(url + "/state").json()["fleet"] == before["fleet"]
    assert ro.get(url + "/events", params={"cursor": cursor}).text == history
    migrate(database, "001", rollback=True)
    assert c.get(url + "/state").json() == before
    migrate(database)
    assert c.get(url + "/state").json() == before


def test_c30_readonly(database):
    migrate(database)
    url = start(client(database))
    ro = client(database, True)
    assert ro.get(url + "/export").json()["mode"] == "manual_handoff"
    assert post(ro, url, 1, "load", items=["P1"]).status_code == 403
    assert ro.get(url + "/state").json()["position"] == 0
    with database.connect() as db:
        assert db.scalar(text("select count(*) from events where pending")) == 0


def test_c31_scope(database):
    migrate(database)
    c = client(database)
    a, b = start(c), start(c)
    cursor = c.get(a + "/state").json()["cursor"]
    assert c.get(b + "/events", params={"cursor": cursor}).status_code == 410
    assert c.get(a + "/state", headers={"X-Branch-ID": "fork"}).status_code == 404
    assert (
        c.get(a + "/state", headers={"Authorization": "Bearer outsider"}).status_code
        == 404
    )
    assert (
        c.get(a + "/export", headers={"Authorization": "Bearer invalid"}).status_code
        == 401
    )
    assert post(c, a, 1, "load", items=["P1"]).is_success
    assert c.get(b + "/state").json()["position"] == 0
    export = c.get(a + "/export").text
    assert "driver-A" not in export and "demo" not in export and "token" not in export
    with database.begin() as db:
        db.execute(
            text("delete from events where pos=0 and cursor_id=:cursor"),
            {"cursor": cursor},
        )
    assert c.get(a + "/events", params={"cursor": cursor}).status_code == 410
    assert c.get(a + "/state").json()["position"] == 1


def test_c05_stale(database):
    migrate(database)
    c = client(database)
    url = start(c)
    assert post(c, url, 1, "close", node="Gate").is_success
    assert post(c, url, 2, "delay", seconds=301).is_success
    view = c.get(url + "/state").json()
    assert (
        view["gps"]["A"]["age_seconds"] == 301 and view["gps"]["A"]["reason"] == "stale"
    )
    assert view["edges"]["Depot"]["Gate"] == {"seconds": None, "reason": "unreachable"}
    assert (
        normalize(Feed(minutes={"Gate": {"Depot": 1.5}}, seen={"A": None}), 301)["gps"][
            "A"
        ]["reason"]
        == "unknown"
    )
    with pytest.raises(ValueError):
        Feed(minutes={"Gate": {"Depot": -1.0}}, seen={})


def test_c07_http(database):
    migrate(database)
    c = client(database)
    url = start(c)
    assert post(c, url, 1, "load", items=["P1"]).is_success
    assert post(c, url, 1, "load", items=["P2"]).status_code == 409
    assert post(c, url, 3, "depart").status_code == 409
    snapshot = c.get(url + "/state").json()
    assert post(c, url, 2, "depart").status_code == 409
    body = {
        "event_id": "evt-2",
        "source_sequence": 2,
        "expected_cursor": snapshot["cursor"],
        "action": {"kind": "depart", "vehicle": "A"},
    }
    assert c.post(url + "/observations", json=body).is_success
    assert (
        c.post(url + "/observations", json={**body, "owner": "other"}).status_code
        == 422
    )
    assert (
        c.get(url + "/state", params={"cursor": snapshot["cursor"]}).json() == snapshot
    )
    assert post(c, url, 3, "move", node="Gate").is_success


def test_c54_openapi(database):
    import hashlib

    schema = client(database).get("/openapi.json").json()
    assert (
        hashlib.sha256(
            json.dumps(schema, indent=2, sort_keys=True).encode()
        ).hexdigest()
        == "a8fdd7fee930ee1b3dc3e78f0fca5bc39027feedfda052a7a474f89f3f5f0943"
    )
    r = schema["paths"]["/v1/runs/{run}/recovery"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    del schema["components"]["schemas"]["Adjust"]
    r["oneOf"].remove({"$ref": "#/components/schemas/Adjust"})
    del r["discriminator"]["mapping"]["adjust"]
    assert (
        hashlib.sha256(
            json.dumps(schema, indent=2, sort_keys=True).encode()
        ).hexdigest()
        == "a5aa1f93f25224d64b530c7b11fbb814252da3921c0c26a6fdb8f7598c7b544b"
    )
    del schema["components"]["schemas"]["Report"]["properties"]["exposure"]
    del schema["components"]["schemas"]["Exposure"]
    assert (
        hashlib.sha256(
            json.dumps(schema, indent=2, sort_keys=True).encode()
        ).hexdigest()
        == "6f22d2ffd54d629957dbb08b3aeed395b03da8e9626f6c7a50ffae9915c0ef2b"
    )
    body = schema["paths"]["/v1/runs/{run}/recovery"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    for name in ("Review", "Expense"):
        del schema["components"]["schemas"][name]
        body["oneOf"].remove({"$ref": "#/components/schemas/" + name})
        del body["discriminator"]["mapping"][name.lower()]
    assert (
        hashlib.sha256(
            json.dumps(schema, indent=2, sort_keys=True).encode()
        ).hexdigest()
        == "eab06ef40d4bbff638ddd65015ab43c222741fbb63e5966d5d78b21ebc186775"
    )
    params = schema["paths"]["/v1/runs/{run}/forks"]["post"]["parameters"]
    params[:] = [k for k in params if k["name"] != "Idempotency-Key"]
    del schema["components"]["schemas"]["Resolve"]
    body = schema["paths"]["/v1/runs/{run}/recovery"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    body["oneOf"].remove({"$ref": "#/components/schemas/Resolve"})
    del body["discriminator"]["mapping"]["resolve"]
    assert (
        hashlib.sha256(
            json.dumps(schema, indent=2, sort_keys=True).encode()
        ).hexdigest()
        == "f6790099cf5c914caa2e05ac6612bcb0123ef7275adc3ef52239b669f3a4441e"
    )
    models = schema["components"]["schemas"]
    models["Action"]["properties"]["kind"]["enum"].remove("observe")
    for name in ("original_closes", "delivered_at"):
        del models["Parcel"]["properties"][name]
    assert (
        hashlib.sha256(
            json.dumps(schema, indent=2, sort_keys=True).encode()
        ).hexdigest()
        == "36b8bee31f4256eff0f7bdefe4a6c65cde9f9f3f3a46e67365c4d5b5cbb01004"
    )
    for suffix in ("", "/preview"):
        del schema["paths"]["/v1/runs/{run}/recovery" + suffix]
    for name in ("Attest", "Decision", "Relay", "Report", "Reply", "Tick"):
        del schema["components"]["schemas"][name]
    schema["components"]["schemas"]["Action"]["properties"]["kind"]["enum"].remove(
        "extend"
    )
    assert (
        hashlib.sha256(
            json.dumps(schema, indent=2, sort_keys=True).encode()
        ).hexdigest()
        == "a85a6c96e47be6fd8a509731644262f06093bc3a57c9168cc64aea93820cdf2a"
    )
    # Reconstruct the original contract by removing only the approved additions.
    for name in ("forks", "advance", "replay", "comparison"):
        del schema["paths"]["/v1/runs/{run}/" + name]
    for name in ("Fact", "Scenario", "Advance", "Fork", "Event"):
        del schema["components"]["schemas"][name]
    encoded = json.dumps(schema, indent=2, sort_keys=True).encode()
    assert (
        hashlib.sha256(encoded).hexdigest()
        == "540850907ad90493c6d508a507d7006af58ccb6cc29499d297e6bc92783d505f"
    )
    assert (
        "text/event-stream"
        in schema["paths"]["/v1/runs/{run}/events"]["get"]["responses"]["200"][
            "content"
        ]
    )


def test_c30_obligations(database):
    migrate(database)
    c = client(database)
    url = start(c)
    assert post(c, url, 1, "load", items=["P1", "P2"]).is_success
    assert post(c, url, 2, "cancel", items=["P1"]).is_success
    assert post(c, url, 3, "absent").is_success
    unassigned = c.get(url + "/export").json()["unassigned"]
    assert unassigned["P1"] == "return required" and unassigned["P2"] == "unavailable"


def test_fix02_overflow():
    with pytest.raises(ValueError):
        normalize(Feed(minutes={"Depot": {"Gate": 1e308}}, seen={}), 0)
