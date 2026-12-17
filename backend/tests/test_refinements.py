from concurrent.futures import ThreadPoolExecutor

from tests.test_dispatch import begin, driver, send
from tests.test_recovery_api import call, choose, connect, report, setup, view, vote


def test_ref02_order(database):
    for first, delay, second in [
        (1, 0, 0),
        (1, 0, 59),
        (0, 59, 59),
        (1, 60, 60),
        (0, 0, 89),
        (0, 0, 90),
    ]:
        c, u, ids = begin(database, 2, "BC")
        effects = [send(connect(database, "worker"), u, k) for k in ids]
        if delay:
            call(c, u, "tick", seconds=delay)
        for index, i in enumerate((first, 1 - first)):
            if index and second > delay:
                call(c, u, "tick", seconds=second - delay)
            now = second if index else delay
            start = delay if first == 0 else now
            end = max(start + 30, now) + 30
            before = view(c, u)
            a = effects[i]["action"]
            driver(
                connect(database, a["driver"]),
                u,
                ids[i],
                "accept",
                a["parcels"],
                status=200 if end < 120 else 409,
            )
            d = view(c, u)
            if end >= 120:
                assert d == before
                break
            if index:
                assert [d["effects"][k]["ready"] for k in ids] == [start + 30, end]
            elif first == 1:
                driver(
                    connect(database, "A"),
                    u,
                    ids[1],
                    "release",
                    a["parcels"],
                    status=409,
                )


def test_ref02_send(database):
    c, u, ids = begin(database, 2, "BC")
    call(c, u, "tick", seconds=60)
    e = send(connect(database, "worker"), u, ids[0])
    assert e["attempts"] == 0 and view(c, u)["status"] == "manual_handoff"


def test_ref06_shares(database):
    c, u, (k,) = begin(database, 3)
    items = send(connect(database, "worker"), u, k)["action"]["parcels"]
    b = connect(database, "B")
    assert view(b, u)["resume"]["offer_seconds"] == {k: 120}
    driver(b, u, k, "accept", items)
    call(c, u, "tick", seconds=30)
    driver(connect(database, "A"), u, k, "release", items)
    driver(b, u, k, "receive", items, key="tap")
    database.dispose()
    b = connect(database, "B")
    driver(b, u, k, "receive", items, key="tap")
    driver(b, u, k, "receive", items, key="tap-again", status=422)

    def change(i, action, version, **kw):
        return call(
            c,
            u,
            "adjust",
            effect=k,
            parcel=items[i],
            action=action,
            version=version,
            evidence=f"receipt-{i}-{action}",
            **kw,
        )

    call(
        b,
        u,
        "adjust",
        effect=k,
        parcel=items[0],
        action="pay",
        version=0,
        evidence="x",
        status=403,
    )
    change(0, "reverse", 0, status=409)
    with ThreadPoolExecutor(2) as pool:
        replies = list(
            pool.map(lambda _: change(0, "dispute", 0, key="same"), range(2))
        )
    assert replies[0] == replies[1]
    change(0, "reverse", 1)
    change(1, "dispute", 0)
    change(1, "release", 1)
    change(1, "pay", 0, status=409)
    change(1, "pay", 2)
    change(2, "dispute", 0)
    d = view(c, u)
    amounts = d["costs"][0]["compensation"]
    assert amounts == {"due": 0, "disputed": 5000, "reversed": 5000, "paid": 5000}
    assert sum(amounts.values()) == d["costs"][0]["earned_paise"] == 15000
    assert "receipt-" not in b.get(u + "/recovery").text
    change(2, "release", 1)
    assert view(c, u)["costs"][0]["compensation"]["due"] == 5000


def test_ref03_guidance(database):
    c, u = setup(database)
    d = call(c, u, "report", vehicle="A")
    assert d["diagnosis"] == "missing_facts"
    d = report(c, u, ttl=1)
    assert d["diagnosis"] == "execution_limits"
    d = report(c, u)
    assert d["diagnosis"] == "available"
    assert view(c, u)["time_left_seconds"] == 120
    call(c, u, "tick", seconds=11)
    assert view(c, u)["approval_current"] is False
    assert view(c, u)["time_left_seconds"] == 109
    assert (
        vote(c, u, choose(d), status=409)["detail"]["next_action"]
        == "refresh_and_replan"
    )
    call(c, u, "tick", seconds=109)
    assert view(c, u)["time_left_seconds"] == 0
    assert (
        vote(c, u, choose(d), status=409)["detail"]["next_action"]
        == "request_fresh_proposal"
    )
