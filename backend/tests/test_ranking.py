from fractions import Fraction

import pytest

from dropmend.examples import EXPENSES, POLICY, TIES
from dropmend.recovery.ranking import Sample, compare, rank, settle, trial
from dropmend.recovery.search import solve
from dropmend.recovery.validation import Route, validate
from tests.test_planning import tiny


def test_c15_joint():
    scores = {
        k: {
            i: Sample(cost, missed=frozenset({"a", "b"}) if i >= pct else frozenset())
            for i in range(100)
        }
        for k, (cost, pct) in POLICY.items()
    }
    for floor, winner in [
        (0, "B"),
        (90, "split"),
        (94, "split"),
        (95, "partner"),
        (98, None),
    ]:
        r = rank(scores, {"a", "b"}, floor)
        assert r.best == winner
        assert r.rows["split"].reliability == Fraction(94, 100)
        assert r.rows["split"].mean == 48000
        if winner is None:
            assert r.status == "NO_ELIGIBLE_PLAN"
    assert rank(scores, {"a", "b"}, 94, lower_bound=True).best is None
    scores["split"].pop(99)
    with pytest.raises(ValueError, match="paired"):
        rank(scores, {"a"}, 90)


def test_c35_reprice():
    for loss, winner in [(0, "B"), (1500, "B"), (80000, "split")]:
        scores = {
            k: {0: Sample(sum(terms) * 100 + (loss if k == "B" else 0), *TIES[k])}
            for k, terms in EXPENSES.items()
        }
        r = rank(scores, set(), 100)
        assert r.best == winner and r.rows[winner].reliability is None
        assert {k: s.mean for k, s in r.rows.items()} == {
            "B": 38500 + loss,
            "C": 50000,
            "partner": 64000,
            "split": 40000,
        }
    assert (
        rank(
            {k: {1: Sample(10, 0, n)} for k, n in [("z", 2), ("b", 1), ("a", 1)]},
            set(),
            0,
        ).best
        == "a"
    )


def test_c02_windows():
    p = tiny()
    route = (Route("A", after=("P1",)),)
    for t in (561, 560, 559):
        p.fleet.parcels["P1"].closes = t
        if t == 559:
            with pytest.raises(ValueError, match="cutoff"):
                validate(p, route)
        else:
            assert validate(p, route).delay == 0
    p.soft = {"P1"}
    assert validate(p, route).delay == 100
    p.confirmed_until = {"P1": 560}
    plan = validate(p, route)
    assert plan.original_late == {"P1": 1} and not plan.late and plan.delay == 0


def test_c17_displacement():
    p = tiny()
    for key in ("B1", "B2"):
        p.fleet.parcels[key] = p.fleet.parcels["P1"].model_copy(
            update={"holder": "B", "destination": "Depot", "closes": 120}
        )
    p.fleet.vehicles["B"].route = ["B1", "B2"]
    p.soft = {"B1", "B2"}
    p.offers["B"].pay = 0
    p.rate = 0
    p.regular_end = {"B": 1000}
    p.overtime_rate = 2
    r = solve(p)
    plans = {
        "wait": r.controls["wait"].routes,
        "divert": (Route("B", (), ("P1",), ("P1", "B1", "B2")),),
    }
    q = p.model_copy(deep=True)
    q.delays = {("Gate", "Depot"): (690, 60)}
    table = compare(plans, [p, q], 90)
    row = table.rows["divert"]
    assert row.late_counts == (2, 2) and row.savings == -row.mean < 0
    assert row.tail > row.mean and row.overtime == 380
    assert table.best == "wait"
    q.urgent = set()
    with pytest.raises(ValueError, match="commitments"):
        compare(plans, [p, q], 90)


def test_c17_terminal():
    x = settle({"x", "y", "z"}, 100, {"x": 300, "y": 200}, {"y": 850}, {"z"}, 900)
    assert x.cost == 2150 and x.missed == {"x", "y", "z"}
    with pytest.raises(ValueError):
        settle({"z"}, 0, {}, {"z": 1}, {"z"}, 900)


def test_c36_responses():
    p = tiny()
    p.offers["C"].expires = 60
    p.offers["C"].external = True
    for pay, expected in [(10000, False), (15000, True), (20000, True)]:
        x = trial(p, "B", pay, 10000, 70, 59, "C")
        assert x.earned == (pay if expected else 0)
        assert x.elapsed == 59 and x.accepted == expected
        assert x.plan.ends["P1"] == (749 if expected else 449)
        assert x.plan.total == (pay + 600 if expected else 500)
    x = trial(p, "B", 10000, 10000, 70, 60, "C")
    assert not x.plan and "expired" in x.reason and x.earned == 0
    assert trial(p, "B", 15000, 10000, None, 60, "C").accepted is None
    with pytest.raises(ValueError, match="minimum"):
        trial(p, "B", 5000, 10000, 70, 59, "C")
    assert p.fleet.tick == 0


def test_c15_paired_planner():
    p = tiny()
    p.soft = {"P1"}
    p.fleet.parcels["P1"].closes = 600
    q = p.model_copy(deep=True)
    q.repair = 600
    plans = {k: v.routes for k, v in solve(p).valid.items()}
    r = compare(plans, [p, q], 90)
    assert r.rows["wait"].reliability == Fraction(1, 2)
    assert r.best == "nearest/C" and r.rows[r.best].mean == 800
    q.delays = {("Market", "Gate"): (0, 300)}
    assert compare(plans, [p, q], 90).status == "NO_ELIGIBLE_PLAN"


def test_c36_expired_and_paid_wait():
    p = tiny()
    p.regular_end = {"B": 0}
    p.overtime_rate = 1
    assert trial(p, "B", 10000, 10000, 0, 59, "C").plan.overtime == 749
    p.offers["B"].expires = 1
    p.fleet.tick = 1
    with pytest.raises(ValueError, match="expired"):
        trial(p, "B", 10000, 10000, 99, 10, "C")


def test_c02_revised():
    p = tiny()
    p.fleet.parcels["P1"].closes = 559
    p.confirmed_until = {"P1": 560}
    r = compare({"wait": (Route("A", after=("P1",)),)}, [p], 100)
    assert r.rows["wait"].original_counts == (1,) and r.rows["wait"].late_counts == (0,)


def test_c36_late_acceptance():
    p = tiny()
    p.offers["B"].expires = 30
    for seconds in (30, 59):
        x = trial(p, "B", 10000, 10000, 0, seconds, "C")
        assert (
            x.accepted is None and x.earned == 0 and x.plan.ends["P1"] == seconds + 390
        )
        assert "expired" in x.reason
    p.offers["C"].expires = 30
    assert trial(p, "B", 10000, 10000, 0, 30, "C").plan is None


def test_c15_evidence():
    p = tiny()
    plans = {"wait": solve(p).best.routes}
    r = compare(plans, [p], 100)
    assert (
        r.best is None
        and r.rows["wait"].reliability is None
        and r.rows["wait"].bound is None
    )
    assert r.rows["wait"].mean == 0
    p.fleet.parcels["P1"].closes = 380
    r = compare(plans, [p, p.model_copy(deep=True)], 90)
    assert "sample 0" in r.excluded["wait"] and "sample 1" in r.excluded["wait"]


def test_math_reliability():
    from fractions import Fraction

    from dropmend.recovery.ranking import Sample, rank

    for n in range(2, 12):
        for good in range(n + 1):
            samples = {
                "one": {
                    i: Sample(i, missed=frozenset() if i < good else frozenset({"p"}))
                    for i in range(n)
                }
            }
            for threshold in {good * 100 // n, min(100, good * 100 // n + 1)}:
                r = rank(samples, {"p"}, threshold)
                assert bool(r.eligible) == (good * 100 >= threshold * n)
                assert r.rows["one"].mean == Fraction(n - 1, 2)
