from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import text

from tests.test_dispatch import begin, driver, send
from tests.test_recovery_api import call, choose, connect, report, setup, view, vote


def test_gap04_reconnect(database):
    c, u, (k,) = begin(database, 3)
    e = send(connect(database, "worker"), u, k)
    a, b = connect(database, "A"), connect(database, "B")
    items = e["action"]["parcels"]
    driver(b, u, k, "accept", items)
    call(c, u, "tick", seconds=30)
    driver(a, u, k, "release", items)
    old = driver(b, u, k, "receive", items[:1], key="offline")
    call(c, u, "tick", seconds=10000)
    database.dispose()
    b = connect(database, "B")
    d = view(b, u)["resume"]
    assert d["disputed"] == items[1:]
    assert d["custody"] == items[:1] and d["manual_handoff"]
    assert (
        next(r for r in view(c, u)["choices"] if r["choice"] == "approve")["outcome"]
        == "unresolved"
    )
    assert d["pending"] == {k: items[1:]} and d["route"] == items[:1]
    assert (
        "offline" in d["confirmed_keys"]
        and "offline" not in view(a, u)["resume"]["confirmed_keys"]
    )
    assert driver(b, u, k, "receive", items[:1], key="offline") == old
    assert view(connect(database, "C"), u)["resume"]["pending"] == {}
    driver(b, u, k, "receive", items[1:])
    assert view(b, u)["resume"]["pending"] == {}
    assert view(b, u)["resume"]["manual_handoff"]
    assert len(view(c, u)["payments"]) == 3


def test_gap05_review(database):
    c, u, (k,) = begin(database)
    send(connect(database, "worker"), u, k)
    d = view(c, u)
    fields = {
        "round_id": d["round"]["round_id"],
        "cursor": d["cursor"],
        "evidence": "private-123",
    }
    call(c, u, "review", **fields, status=409)
    driver(connect(database, "B"), u, k, "reject", ["P1"])
    call(c, u, "review", **fields, status=409)
    fields["cursor"] = view(c, u)["cursor"]
    call(connect(database, "B"), u, "review", **fields, status=403)
    result = call(c, u, "review", key="close", **fields)
    assert call(c, u, "review", key="close", **fields) == result
    call(c, u, "review", **fields, status=409)
    assert view(c, u)["status"] == "reviewed" and view(c, u)["outcome"][
        "unresolved"
    ] == ["P1"]
    assert "private-123" not in connect(database, "B").get(u + "/recovery").text
    report(c, u)
    assert view(c, u)["history"][0]["review"]["evidence"] == "private-123"


def test_gap06_accounting(database):
    c, u, (k,) = begin(database, 7)
    w = connect(database, "worker")
    e = send(w, u, k)
    items = e["action"]["parcels"]
    b = connect(database, "B")
    driver(b, u, k, "accept", items)
    call(c, u, "tick", seconds=30)
    driver(connect(database, "A"), u, k, "release", items)
    for i, item in enumerate(items, 1):
        driver(b, u, k, "receive", [item])
        assert view(c, u)["outcome"]["paid_paise"] == i * (15000 // 7) + min(
            i, 15000 % 7
        )
    d = view(c, u)
    assert d["costs"][0]["recorded_expenses_paise"] is None
    args = {
        "decision_id": d["winner"]["decision_id"],
        "reference": "invoice-123",
        "category": "fuel",
        "paise": 1234,
    }
    call(b, u, "expense", status=403, **args)
    call(c, u, "expense", status=422, **{**args, "paise": -1})
    with ThreadPoolExecutor(2) as pool:
        results = list(
            pool.map(lambda _: call(c, u, "expense", key="same", **args), range(2))
        )
    assert results[0] == results[1]
    call(c, u, "expense", status=409, **args)
    costs = view(c, u)["costs"][0]
    assert costs["recorded_expenses_paise"] == 1234 and costs["earned_paise"] == 15000
    assert costs["estimate_paise"] == choose(d["round"])["cost_paise"]
    assert "invoice-123" not in b.get(u + "/recovery").text
    limit = 2**53 - 1
    call(c, u, "expense", **{**args, "reference": "max", "paise": limit - 1234})
    call(c, u, "expense", status=409, **{**args, "reference": "overflow", "paise": 2})
    assert view(c, u)["costs"][0]["recorded_expenses_paise"] == limit
    with database.begin() as db:
        db.execute(
            text(
                """UPDATE recovery SET document=jsonb_set(document-'checksum'-'schema_version','{payments}','{}')"""
            )
        )
    assert c.get(u + "/recovery").status_code == 409


def test_gap07_choices(database):
    c, u = setup(database)
    d = report(c, u, note="private")
    call(
        c,
        u,
        "decide",
        **choose(d, "B")["approval"],
        disposition="reject",
        reason="sensitive",
    )
    k = vote(c, u, choose(d, "C"))["effect_ids"][0]
    send(connect(database, "worker"), u, k, "reject")
    report(c, u)
    latest = view(c, u)
    assert "next_review" not in latest and "owner" not in latest
    old = latest["history"][0]
    call(
        c,
        u,
        "review",
        round_id=d["round_id"],
        cursor=latest["cursor"],
        evidence="stale",
        status=409,
    )
    call(
        c,
        u,
        "expense",
        decision_id=old["winner"]["decision_id"],
        reference="zero",
        category="fuel",
        paise=0,
    )
    assert view(c, u)["costs"][0]["recorded_expenses_paise"] == 0
    rows = [r for r in view(c, u)["choices"] if r["round_id"] == d["round_id"]]
    assert len(rows) == len(d["options"]) == len({r["proposal_digest"] for r in rows})
    assert sum(r["choice"] == "reject" for r in rows) == 1
    assert sum(r["choice"] == "approve" for r in rows) == 1
    assert all(
        r["outcome"] == ("failed" if r["choice"] == "approve" else None) for r in rows
    )
    assert "sensitive" not in str(rows) and "private" not in str(rows)
    assert "choices" not in view(connect(database, "C"), u)


def test_math_earnings():
    from dropmend.operations.ledger import earned_shares

    for size in range(1, 9):
        ids = [str(i) for i in range(size)]
        for extra in range(size):
            pay = 137 * size + extra
            for mask in range(1 << size):
                received = [k for i, k in enumerate(ids) if mask >> i & 1]
                effect = {
                    "id": "e",
                    "received": received[::-1],
                    "action": {"parcels": ids, "driver": "B", "pay": pay},
                }
                shares = earned_shares(effect)
                assert (
                    sum(x["paise"] for x in shares.values())
                    == 137 * len(received) + (mask & ((1 << extra) - 1)).bit_count()
                )
                assert shares == earned_shares({**effect, "received": received})
