"""Fixed inputs, built afresh for each test. Expected answers live in the tests."""

import json
from typing import Any

MINUTE = 60
HOUR = 60 * MINUTE


def encode(**data: Any) -> bytes:
    return (json.dumps(data, indent=2) + "\n").encode()


def incident_bytes() -> bytes:
    return encode(
        id="BLR-01",
        source="synthetic",
        start_utc="2026-12-15T05:30:00+00:00",
        zone="Asia/Kolkata",
        free_slots=6,
        released_slots=2,
        urgent_deadline_seconds=30 * MINUTE,
        own_stops_seconds=12 * MINUTE,
        travel_seconds=14 * MINUTE,
        handover_seconds=5 * MINUTE,
        first_drop_seconds=9 * MINUTE,
        partner_quote_paise=600 * 100,
        unknown=[
            "other routes and service",
            "partner availability, pickup and expiry",
            "driver consent",
            "cutoff type and extension",
        ],
    )


def world_bytes() -> bytes:
    nodes = ("Whitefield", "Marathahalli", "Indiranagar", "Gate", "Depot")
    minutes = (
        (0, 15, 22, 8, 12),
        (14, 0, 11, 12, 9),
        (6, 10, 0, 18, 11),
        (9, 13, 20, 0, 5),
        (8, 12, 14, 6, 0),
    )
    drivers = {}
    parcels = []
    for driver, node, count, slots, pay in (
        ("A", nodes[0], 8, 8, 0),
        ("B", nodes[1], 5, 11, 150),
        ("C", nodes[2], 3, 11, 100),
        ("Partner", nodes[4], 0, 8, 600),
    ):
        partner = driver == "Partner"
        drivers[driver] = {
            "node": node,
            "slots": slots,
            "shift_start": -HOUR,
            "shift_end": 8 * HOUR,
            "ready": 2 * MINUTE if partner else 0,
            "consent": driver != "A",
            "offer_until": (5 if partner else 30) * MINUTE,
            "pay": pay * 100,
        }
        for i in range(1, count + 1):
            deadline = 8 * HOUR
            destination = node
            if driver == "A":
                destination = "Gate" if i <= 2 else "Depot"
                if i <= 5:
                    deadline = (30 if i <= 2 else 90) * MINUTE
            elif driver == "B" and i <= 2:
                deadline = 12 * MINUTE
            parcels.append(
                {
                    "id": f"{'P' if driver == 'A' else driver}{i}",
                    "holder": driver,
                    "units": 1,
                    "destination": destination,
                    "deadline": deadline,
                    "service": (6 if driver == "B" else 1) * MINUTE,
                    "hard": True,
                }
            )
    travel = {
        src: {dst: m * MINUTE for dst, m in zip(nodes, row, strict=True)}
        for src, row in zip(nodes, minutes, strict=True)
    }
    return encode(
        id="BLR-01F",
        revision=1,
        source="synthetic",
        start_utc="2026-12-15T05:30:00Z",
        zone="Asia/Kolkata",
        time="seconds",
        money="paise",
        load="slot",
        drivers=drivers,
        parcels=parcels,
        travel=travel,
        breakdown="A",
        safe_transfer=True,
        handover=5 * MINUTE,
        travel_cost_per_second=1,
        late_per_started_minute=100,
    )


def outcome_bytes() -> bytes:
    return encode(id="BLR-01F", source="synthetic", repair_after_seconds=90 * MINUTE)


GENERATORS = {
    "blr01.json": incident_bytes,
    "blr01f.json": world_bytes,
    "outcome.json": outcome_bytes,
}
