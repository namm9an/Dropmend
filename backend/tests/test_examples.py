from dropmend.examples import (
    DISPLAY,
    INCIDENT,
    Incident,
    choose,
    costs,
    lateness,
    warehouse,
    whitefield,
)
from tests.generators import incident_bytes


def incident():
    return Incident.model_validate_json(incident_bytes())


def test_c01_whitefield():
    assert whitefield(incident()) == (8, "11:40", 600, None)
    assert whitefield(incident().model_copy(update={"travel_seconds": 240})) == (
        8,
        "11:30",
        0,
        None,
    )


def test_c02_inclusive():
    assert [lateness(delta, hard=True) for delta in (-1, 0, 1)] == [0, 0, None]
    assert [lateness(delta, hard=False) for delta in (-1, 0, 1)] == [0, 0, 100]


def test_c01_unknowns():
    assert tuple(incident().unknown) == (
        "other routes and service",
        "partner availability, pickup and expiry",
        "driver consent",
        "cutoff type and extension",
    )
    assert lateness(600, hard=None) is None
    assert lateness(600, hard=False) == 1000
    assert choose(90, split_confirmed=False) == "partner"
    assert choose(95, partner_available=False) is None


def test_c15_policy():
    assert [choose(f) for f in (0, 90, 94, 95, 98)] == [
        "B",
        "split",
        "split",
        "partner",
        None,
    ]


def test_c35_reprice():
    assert costs(0) == ({"B": 38500, "C": 50000, "partner": 64000, "split": 40000}, "B")
    assert costs(1500)[1] == "B"
    assert costs(80000) == (
        {"B": 118500, "C": 50000, "partner": 64000, "split": 40000},
        "split",
    )


def test_warehouse_unknown():
    assert INCIDENT == (995, 960, 4200000, 85000)
    assert list(DISPLAY.values()) == [(85000, 91), (11000, 22), (28000, 8), (0, 35)]
    assert warehouse() == (
        35,
        ("failure definition", "loss inclusion", "reply delay"),
        None,
    )
