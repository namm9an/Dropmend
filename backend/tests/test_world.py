import json

import pytest

from dropmend.world import World
from tests.generators import outcome_bytes, world_bytes


def test_c53_reload():
    w = World.model_validate_json(world_bytes())
    assert w == World.model_validate(json.loads(world_bytes()))
    assert len(w.parcels) == 16
    assert w.id == "BLR-01F"
    assert w.free() == {"A": 0, "B": 6, "C": 8, "Partner": 8}
    assert "repair_after_seconds" not in w.model_dump()


def test_c01_routes():
    w = World.model_validate_json(world_bytes())
    a, b, c = [w.drivers[k].node for k in "ABC"]
    p, q, *_ = w.parcels
    first = w.handover + w.travel[a][p.destination] + p.service
    own = sum(x.service for x in w.parcels if x.holder == "B" and x.deadline <= 720)
    assert own + w.travel[b][a] + first == 2400 > p.deadline
    assert w.travel[c][a] + first + q.service == 1260 <= q.deadline
    assert w.free()["B"] + 2 == 8


def test_c53_reject():
    for mutate in [
        lambda x: x.pop("time"),
        lambda x: x["travel"]["Gate"].pop("Depot"),
        lambda x: x.update(json.loads(outcome_bytes())),
        lambda x: x["drivers"]["B"].update(slots=4),
        lambda x: x["drivers"]["C"].update(ready=30000),
        lambda x: x["parcels"][0].update(holder="unknown"),
        lambda x: x["parcels"][0].update(units=True),
        lambda x: x["travel"]["Gate"].update(Depot=-1),
    ]:
        raw = json.loads(world_bytes())
        mutate(raw)
        with pytest.raises(ValueError):
            World.model_validate(raw)


def test_c53_duplicate_identity():
    raw = json.loads(world_bytes())
    raw["parcels"][1]["id"] = raw["parcels"][0]["id"]
    with pytest.raises(ValueError, match="duplicate parcel"):
        World.model_validate(raw)


def test_c53_raw_contract():
    from dropmend.examples import Incident
    from tests.generators import incident_bytes

    for cls, raw in [
        (World, world_bytes().replace(b'"slots": 8', b'"slots": 1, "slots": 8', 1)),
        (
            Incident,
            incident_bytes().replace(
                b'"free_slots": 6', b'"free_slots": 4, "free_slots": 6'
            ),
        ),
    ]:
        with pytest.raises(ValueError, match="duplicate"):
            cls.model_validate_json(raw)
    raw = json.loads(world_bytes())
    raw["parcels"][0]["deadline"] = 0
    with pytest.raises(ValueError, match="deadline"):
        World.model_validate(raw)


def test_fix01_utc_separator():
    import pytest

    from dropmend.world import World
    from tests.generators import world_bytes

    with pytest.raises(ValueError):
        World.model_validate_json(world_bytes().replace(b"15T05", b"15X05"))


def test_math_policy():
    from dropmend.examples import choose

    for floor in range(101):
        for split in (False, True):
            for partner in (False, True):
                expected = (
                    "B"
                    if floor <= 72
                    else "C"
                    if floor <= 86
                    else "split"
                    if split and floor <= 94
                    else "partner"
                    if partner and floor <= 97
                    else None
                )
                assert (
                    choose(floor, split_confirmed=split, partner_available=partner)
                    == expected
                )
