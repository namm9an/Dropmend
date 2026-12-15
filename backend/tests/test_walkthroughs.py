"""Small independent state tables for later adapter and database tests."""

from itertools import product


def test_c45_round():
    actions = {"split": ("send-B", "send-C"), "B": ("send-B",)}
    for first, other in (("B", "split"), ("split", "B")):
        rounds = {}
        effects = []
        receipts = []
        for plan in (first, other, first):
            key = ("BLR-01F", 1)
            if key not in rounds:
                rounds[key] = plan
                effects.extend(actions[plan])
            receipts.append(plan if rounds[key] == plan else "conflict")
        assert receipts == [first, "conflict", first]
        assert tuple(effects) == actions[first]


def test_c46_expiry():
    def relay(t, attempted=False, lease=2):
        if lease != 2:
            return "ignore"
        if attempted:
            return "reconcile"
        return "send" if t < 300 else "expired"

    assert [relay(t) for t in (299, 300, 301)] == ["send", "expired", "expired"]
    assert relay(300, True) == "reconcile"
    assert relay(301, True, 1) == "ignore"


def test_c47_partial():
    loads = [2, 1, 1, 1, 1, 1, 1, 1]
    for flags in product((True, False), repeat=8):
        confirmed = [i for i, f in enumerate(flags) if f]
        receipts = set(confirmed + confirmed)
        pending = set(range(8)) - receipts
        sender_hold = sum(loads[i] for i in pending)
        recipient_hold = sum(loads) - sum(loads[i] for i in receipts)
        assert sender_hold == recipient_hold
        if flags == (True,) * 7 + (False,):
            assert pending == {7} and sender_hold == 1
        for resolution in ("return", "receipt"):
            holders = [
                "B" if i in receipts or resolution == "receipt" else "A"
                for i in range(8)
            ]
            assert holders.count("A") == (len(pending) if resolution == "return" else 0)
            assert sum(loads[i] for i, h in enumerate(holders) if h in ("A", "B")) == 9


def test_c48_visibility():
    occurred, visible, cursor, processed = 100, 120, 5, 130

    def seen(tick, offset):
        return occurred <= tick and visible <= tick and cursor <= offset

    assert not seen(110, 4)
    assert not seen(120, 4)
    assert seen(120, 5)
    assert seen(processed, 6)
