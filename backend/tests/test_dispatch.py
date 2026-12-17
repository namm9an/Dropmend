import pytest
from sqlalchemy import text

from dropmend.operations.ledger import migrate
from tests.test_recovery_api import call, choose, connect, report, setup, view, vote


def begin(db, n=1, drivers="B", window=False):
    c, u = setup(db, n)
    doc = report(c, u, window="P1" if window else None)
    opt = choose(doc, "", "window") if window else choose(doc, drivers)
    return c, u, vote(c, u, opt)["effect_ids"]


def send(w, u, k, outcome="ok"):
    lease = call(w, u, "claim", effect=k)
    return call(w, u, "send", effect=k, generation=lease["generation"], outcome=outcome)


def driver(c, u, e, kind, items=(), **kw):
    return call(c, u, "attest", effect=e, kind=kind, items=list(items), **kw)


def test_c10_restart_settlement(database):
    c, u, (k,) = begin(database)
    database.dispose()
    w = connect(database, "worker")
    assert send(w, u, k)["receipt"]
    b = connect(database, "B")
    a = connect(database, "A")
    driver(c, u, k, "receive", ["P1"], status=403)
    driver(a, u, k, "accept", ["P1"], status=403)
    driver(b, u, k, "accept", ["P1"])
    driver(a, u, k, "release", ["P1"], status=409)
    call(c, u, "tick", seconds=30)
    driver(a, u, k, "release", ["P1"])
    driver(b, u, k, "receive", ["P1"])
    driver(b, u, k, "depart")
    driver(b, u, k, "move", node="Gate")
    driver(b, u, k, "deliver", ["P1"])
    d = view(c, u)
    assert d["status"] == "settled" and d["tick"] == 690 and not d["locked"]
    assert sum(x["paise"] for x in d["payments"].values()) == 15000
    assert c.get(u + "/state").json()["fleet"]["parcels"]["P1"]["status"] == "delivered"
    with pytest.raises(RuntimeError, match="preserve"):
        migrate(database, "003", rollback=True)


def test_c46_lease(database):
    c, u, (k,) = begin(database)
    w = connect(database, "worker")
    call(w, u, "claim", effect=k)
    call(c, u, "tick", seconds=10)
    call(w, u, "claim", effect=k, status=409)
    expire_worker(database, k)
    assert call(w, u, "claim", effect=k)["generation"] == 2
    call(w, u, "send", generation=1, effect=k, status=409)
    call(c, u, "tick", seconds=110)
    call(w, u, "send", generation=2, effect=k, status=409)
    assert view(c, u)["effects"][k]["attempts"] == 0 and not view(c, u)["locked"]


def test_c09_lost(database):
    for late in (False, True):
        c, u, (k,) = begin(database)
        w = connect(database, "worker")
        assert send(w, u, k, "lost")["status"] == "uncertain"
        if late:
            call(c, u, "tick", seconds=120)
        call(w, u, "send", effect=k, generation=1, status=409)
        database.dispose()
        e = call(connect(database, "worker"), u, "lookup", generation=1, effect=k)
        assert e["receipt"] and e["attempts"] == 1
        assert e["status"] == ("expired" if late else "offered")
        with database.connect() as db:
            assert (
                db.scalar(
                    text(
                        "select count(*) from sandbox_receipts where effect_id=:effect"
                    ),
                    {"effect": k},
                )
                == 1
            )


def test_c30_unknown(database):
    c, u, (k,) = begin(database)
    w = connect(database, "worker")
    send(w, u, k, "unknown")
    call(c, u, "tick", seconds=121)
    assert call(w, u, "lookup", generation=1, effect=k)["status"] == "uncertain"
    call(c, u, "report", vehicle="A", safe=True, status=409)
    assert view(c, u)["locked"] and view(c, u)["status"] == "reconcile"
    d = view(c, u)
    call(
        c,
        u,
        "review",
        round_id=d["round"]["round_id"],
        cursor=d["cursor"],
        evidence="unknown",
        status=409,
    )
    assert (
        next(r for r in d["choices"] if r["choice"] == "approve")["outcome"]
        == "unknown"
    )


def test_c11_decline(database):
    c, u, ids = begin(database, 2, "BC")
    w = connect(database, "worker")
    for k in ids:
        e = send(w, u, k)
        if e["action"]["driver"] == "B":
            driver(connect(database, "B"), u, k, "accept", e["action"]["parcels"])
    call(c, u, "tick", seconds=5)
    driver(connect(database, "C"), u, ids[1], "reject", e["action"]["parcels"])
    d = view(c, u)
    assert not d["payments"] and not d["locked"] and d["status"] == "manual_handoff"
    assert all(
        p["exchange"] is None
        for p in c.get(u + "/state").json()["fleet"]["parcels"].values()
    )
    assert report(c, u)["revision"] == 2


def test_c47_partial(database):
    for resolution in ("restore", "receive"):
        c, u, (k,) = begin(database, 8)
        e = send(connect(database, "worker"), u, k)
        a, b = connect(database, "A"), connect(database, "B")
        ids = e["action"]["parcels"]
        driver(b, u, k, "accept", ids)
        call(c, u, "tick", seconds=30)
        driver(a, u, k, "release", ids)
        ack = driver(b, u, k, "receive", ids[:7], key="ack")
        assert driver(b, u, k, "receive", ids[:7], key="ack") == ack
        call(c, u, "tick", seconds=90)
        state = c.get(u + "/state").json()
        assert state["fleet"]["parcels"]["P8"]["exchange"]["state"] == "disputed"
        assert state["free"]["A"]["grams"] == 7000 and state["free"]["B"]["grams"] == 0
        assert len(view(c, u)["payments"]) == 7 and view(c, u)["locked"]
        driver(a if resolution == "restore" else b, u, k, resolution, ids[7:])
        final = c.get(u + "/state").json()
        assert final["fleet"]["parcels"]["P8"]["holder"] == (
            "A" if resolution == "restore" else "B"
        )
        assert len(view(c, u)["payments"]) == (7 if resolution == "restore" else 8)
        assert not view(c, u)["locked"]
        assert view(c, u)["costs"][0]["earned_paise"] == (
            13125 if resolution == "restore" else 15000
        )


def test_c37_windows(database):
    for reply in ("yes", "no", "silence", "late"):
        c, u, (k,) = begin(database, window=True)
        assert view(c, u)["hold"]["until"] == 120
        send(connect(database, "worker"), u, k)
        if reply in ("silence", "late"):
            call(c, u, "tick", seconds=120)
        if reply != "silence":
            call(
                connect(database, "gate"),
                u,
                "reply",
                effect=k,
                until=16000 if reply != "no" else None,
            )
        d = view(c, u)
        assert d["windows"] == ({"P1": 16000} if reply == "yes" else {})
        chosen = next(row for row in d["choices"] if row["choice"] == "approve")
        assert chosen["consent"] == {"yes": "accepted", "no": "declined"}.get(
            reply, "unconfirmed"
        )
        assert chosen["outcome"] == "unresolved"
        assert not d["hold"] and not d["locked"]
        assert d["round"]["evidence"]["original"]["P1"] == 14400
        if reply in ("yes", "no"):
            assert d["revision"] == 2 and not d["winner"]
            vote(c, u, choose(d["history"][0]["round"]), status=409)
        else:
            assert d["status"] == "manual_handoff"


def test_c40_verified_override(database):
    c, u, (k,) = begin(database, window=True)
    send(connect(database, "worker"), u, k)
    call(c, u, "reply", effect=k, until=16000, status=403)
    assert c.get(u + "/state").json()["fleet"]["parcels"]["P1"]["closes"] == 14400
    answer = call(connect(database, "gate"), u, "reply", effect=k, until=16000)
    assert set(answer) == {"status", "effect", "until"}
    revised = view(c, u)["round"]
    assert c.get(u + "/state").json()["fleet"]["parcels"]["P1"]["closes"] == 16000
    assert revised["evidence"]["original"]["P1"] == 14400
    assert revised["evidence"]["confirmed"]["P1"] == 16000
    assert not view(c, u)["winner"]
    vote(c, u, choose(revised))


def test_c36_serial_transfer(database):
    c, u, ids = begin(database, 2, "BC")
    w = connect(database, "worker")
    a = connect(database, "A")
    batches = []
    for k in ids:
        e = send(w, u, k)
        batches.append(e["action"]["parcels"])
    call(c, u, "tick", seconds=10)
    for k, v, batch in zip(ids, "BC", batches, strict=True):
        driver(connect(database, v), u, k, "accept", batch)
    call(c, u, "tick", seconds=30)
    driver(a, u, ids[0], "release", batches[0])
    call(c, u, "tick", seconds=20)
    driver(a, u, ids[1], "release", batches[1], status=409)
    call(c, u, "tick", seconds=10)
    driver(a, u, ids[1], "release", batches[1])


def test_c04_unsettled(database):
    c, u, (k,) = begin(database)
    send(connect(database, "worker"), u, k)
    b = connect(database, "B")
    driver(b, u, k, "accept", ["P1"])
    call(c, u, "tick", seconds=30)
    driver(connect(database, "A"), u, k, "release", ["P1"])
    driver(b, u, k, "receive", ["P1"])
    call(c, u, "tick", seconds=14500)
    d = view(c, u)
    assert (
        d["status"] == "manual_handoff" and not d["locked"] and len(d["payments"]) == 1
    )
    assert d["outcome"]["unresolved"] == ["P1"]


def test_c40_prior_work(database):
    from tests.test_api import post

    c, u = setup(database, 1)
    assert post(c, u, 3, "load", "B", ["P2"]).is_success
    opt = choose(report(c, u))
    k = vote(c, u, opt)["effect_ids"][0]
    send(connect(database, "worker"), u, k)
    b = connect(database, "B")
    driver(b, u, k, "accept", ["P1"])
    call(c, u, "tick", seconds=30)
    driver(connect(database, "A"), u, k, "release", ["P1"])
    driver(b, u, k, "receive", ["P1"])
    driver(b, u, k, "depart")
    for node, item in [("Market", "P2"), ("Gate", "P1")]:
        driver(b, u, k, "move", node=node)
        driver(b, u, k, "deliver", [item])
    assert view(c, u)["status"] == "settled"


def test_c47_changed_order(database):
    c, u, (k,) = begin(database, 2)
    send(connect(database, "worker"), u, k)
    b = connect(database, "B")
    ids = ["P1", "P2"]
    driver(b, u, k, "accept", ids)
    call(c, u, "tick", seconds=30)
    driver(connect(database, "A"), u, k, "release", ids)
    driver(b, u, k, "receive", ids[::-1])
    assert view(c, u)["status"] == "manual_handoff"
    driver(b, u, k, "depart", status=409)
    report(c, u)
    assert view(c, u)["outcome"]["unresolved"] == ids


def test_c37_earliest_binding(database):
    c, u = setup(database)
    option = choose(report(c, u, window="P1"), "", "window")
    assert option["latest_start"] == 14400 - max(choose(report(c, u))["ends"].values())
    assert option["hold"]["id"] and option["hold"]["opportunity_cost_paise"] >= 0


def expire_worker(database, k):
    with database.begin() as db:
        from dropmend.operations.ledger import encode_document

        run, doc = db.execute(
            text(
                "SELECT run_id,document FROM recovery WHERE document->'effects' ? :key"
            ),
            {"key": k},
        ).one()
        del doc["checksum"]
        doc["effects"][k]["lease_until"] = 0
        db.execute(
            text("UPDATE recovery SET document=CAST(:doc AS jsonb) WHERE run_id=:run"),
            {"doc": encode_document(doc), "run": run},
        )


def test_c46_superseded_lookup(database):
    _c, u, (k,) = begin(database)
    w = connect(database, "worker")
    send(w, u, k, "lost")
    expire_worker(database, k)
    call(w, u, "lookup", effect=k, generation=1, status=409)
    claim = call(w, u, "claim", effect=k)
    assert claim["generation"] == 2
    call(w, u, "lookup", effect=k, generation=1, status=409)
    assert call(w, u, "lookup", effect=k, generation=2)["attempts"] == 1


def test_fix06_busy_helpers(database):
    from tests.test_api import post

    c, u = setup(database, 4)
    assert post(c, u, 3, "load", "B", ["P5"]).is_success
    assert post(c, u, 4, "load", "C", ["P6"]).is_success
    assert choose(report(c, u))["actions"][0]["route"] == ["P5", "P1", "P2", "P3", "P4"]


def test_fix07_split_clock(database):
    c, u = setup(database)
    plan = choose(report(c, u), "BC")
    ids = vote(c, u, plan)["effect_ids"]
    w = connect(database, "worker")
    actions = plan["actions"]
    for k, a in zip(ids, actions, strict=True):
        send(w, u, k)
        driver(connect(database, a["driver"]), u, k, "accept", a["parcels"])
    call(c, u, "tick", seconds=60)
    for k, a in zip(ids, actions, strict=True):
        driver(connect(database, "A"), u, k, "release", a["parcels"])
        driver(connect(database, a["driver"]), u, k, "receive", a["parcels"])
    driver(connect(database, "C"), u, ids[1], "depart", status=409)
    for k, a in zip(ids, actions, strict=True):
        b = connect(database, a["driver"])
        item = a["parcels"][0]
        driver(b, u, k, "depart")
        driver(b, u, k, "move", node="Gate" if item == "P1" else "Market")
        driver(b, u, k, "deliver", [item])
        assert view(c, u)["tick"] == plan["ends"][item]
        assert view(b, u)["resume"]["active_effects"] == []
    assert view(c, u)["status"] == "settled"


def test_fix08_late_consent(database):
    for t, code in [(89, 200), (90, 409), (100, 409)]:
        c, u, (k,) = begin(database)
        send(connect(database, "worker"), u, k)
        call(c, u, "tick", seconds=t)
        driver(connect(database, "B"), u, k, "accept", ["P1"], status=code)
        if code == 409:
            assert view(c, u)["effects"][k]["status"] == "offered"


def test_fix09_unapproved(database):
    c, u = setup(database)
    report(c, u)
    call(c, u, "tick", seconds=120)
    assert view(c, u)["status"] == "expired"


def test_fix10_preview(database):
    c, u, (k,) = begin(database, window=True)
    send(connect(database, "worker"), u, k)
    call(connect(database, "gate"), u, "reply", effect=k, until=15000)
    r = c.post(
        u + "/recovery/preview", json={"op": "report", "vehicle": "A", "safe": True}
    ).json()
    assert r["evidence"]["original"]["P1"] == 14400
    assert r["evidence"]["confirmed"] == {"P1": 15000}


def test_fix11_note(database):
    c, u = setup(database)
    call(c, u, "report", vehicle="A", note="bad\x00scan", status=422)
    assert report(c, u)["revision"] == 1


def test_fix12_observe(database):
    c, u = setup(database)
    call(c, u, "tick", seconds=301)
    assert report(c, u)["missing"] == ["stale GPS A"]

    def observe(n, v, cursor, node="Depot"):
        return c.post(
            u + "/observations",
            json={
                "source_sequence": n,
                "event_id": str(n),
                "expected_cursor": cursor,
                "action": {"kind": "observe", "vehicle": v, "node": node},
            },
        )

    first = c.get(u + "/state").json()["cursor"]
    assert observe(3, "A", first, "Gate").status_code == 422
    for n, v in enumerate("ABC", 3):
        cursor = c.get(u + "/state").json()["cursor"]
        if n == 4:
            assert observe(n, v, first).status_code == 409
        assert observe(n, v, cursor).is_success
    assert report(c, u)["options"]


def test_fix13_interrupt(database):
    from tests.test_api import post

    for stage in ("accepted", "lost", "released"):
        c, u, (k,) = begin(database)
        w = connect(database, "worker")
        send(w, u, k, "lost" if stage == "lost" else "ok")
        b = connect(database, "B")
        if stage != "lost":
            driver(b, u, k, "accept", ["P1"])
        if stage == "released":
            call(c, u, "tick", seconds=30)
            driver(connect(database, "A"), u, k, "release", ["P1"])
        r = post(c, u, 3, "breakdown", "B")
        assert r.is_success and post(c, u, 3, "breakdown", "B").json() == r.json()
        assert not c.get(u + "/state").json()["fleet"]["vehicles"]["B"]["available"]
        d = view(c, u)
        assert d["status"] == "manual_handoff" and d["locked"] == (stage != "accepted")
        if stage == "lost":
            assert call(w, u, "lookup", effect=k, generation=1)["status"] == "expired"
        elif stage == "released":
            driver(connect(database, "A"), u, k, "restore", ["P1"])
        assert not view(c, u)["locked"] and not view(c, u)["payments"]


def test_fix13_atomic(database, monkeypatch):
    from dropmend.recovery import workflow
    from tests.test_api import post

    c, u, (k,) = begin(database)
    send(connect(database, "worker"), u, k)
    original = workflow.interrupt
    before = c.get(u + "/state").json()

    def fail(*args):
        original(*args)
        raise RuntimeError("lost transaction")

    with monkeypatch.context() as patch:
        patch.setattr(workflow, "interrupt", fail)
        with pytest.raises(RuntimeError, match="lost transaction"):
            post(c, u, 3, "breakdown", "B")
    assert c.get(u + "/state").json() == before
    assert view(c, u)["effects"][k]["status"] == "offered"
    assert post(c, u, 3, "breakdown", "B").is_success
    assert not view(c, u)["locked"]


def test_rev01_interrupted_split(database):
    from tests.test_api import post

    for reverse in (False, True):
        c, u, (b, h) = begin(database, 2, "BC")
        w = connect(database, "worker")
        send(w, u, b, "unknown")
        send(w, u, h, "lost")
        assert post(c, u, 3, "breakdown", "B").is_success
        stopped = view(c, u)
        database.dispose()
        w = connect(database, "worker")
        for k in (h, b, b) if reverse else (b, h, b):
            call(w, u, "lookup", effect=k, generation=1)
            d = view(c, u)
            assert d["status"] == "manual_handoff" and d["locked"]
            assert d["reason"] == stopped["reason"]
            assert all(
                p["exchange"] is None
                for p in c.get(u + "/state").json()["fleet"]["parcels"].values()
            )
        assert (
            d["effects"][h]["status"] == "expired"
            and d["effects"][b]["status"] == "uncertain"
        )


def test_rev02_review_deadline(database):
    c, u, (k,) = begin(database, 2)
    items = send(connect(database, "worker"), u, k)["action"]["parcels"]
    driver(connect(database, "B"), u, k, "accept", items)
    call(c, u, "tick", seconds=30)
    driver(connect(database, "A"), u, k, "release", items)
    driver(connect(database, "B"), u, k, "receive", items[:1])
    for t in (90, 59, 1, 60):
        call(c, u, "tick", seconds=t)
        d = view(c, u)
        assert d["locked"] and d["next_review"] == 180
    c, u, (k,) = begin(database)
    for tick in (5, 10):
        send(connect(database, "worker"), u, k)
        call(c, u, "tick", seconds=5)
        driver(connect(database, "B"), u, k, "reject", ["P1"])
        assert view(c, u)["next_review"] == tick + 60
        if tick == 5:
            k = vote(c, u, choose(report(c, u)))["effect_ids"][0]


def test_rev05_hold_during_lookup(database):
    for lookup in (False, True):
        c, u, (k,) = begin(database, window=True)
        w = connect(database, "worker")
        send(w, u, k, "lost")
        for delta, left in ((0, 120), (119, 1), (1, 0), (1, 0)):
            if delta:
                call(c, u, "tick", seconds=delta)
            d = view(c, u)
            assert d["time_left_seconds"] == left and not d["approval_current"]
            if lookup and not delta:
                call(w, u, "lookup", effect=k, generation=1)
                assert view(c, u)["time_left_seconds"] == left
        assert view(c, u)["status"] == "manual_handoff"
