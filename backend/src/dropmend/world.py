"""Version one synthetic fleet. All times are offsets from start_utc."""

import json
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
    PositiveInt,
    model_validator,
)
from typing_extensions import Self


def valid_text(value: str) -> str:
    if "\x00" in value:
        raise ValueError("NUL is not supported")
    return value


Text = Annotated[str, AfterValidator(valid_text)]
Name = Annotated[str, Field(min_length=1, pattern=r"^\S+$"), AfterValidator(valid_text)]


class Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


def unique_properties(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate scenario property")
    return obj


class ScenarioInput(Record):
    @classmethod
    def model_validate_json(
        cls, json_data: str | bytes | bytearray, **kwargs: Any
    ) -> Self:
        # Check the original pairs before Pydantic collapses duplicate fields.
        json.loads(json_data, object_pairs_hook=unique_properties)
        return super().model_validate_json(json_data, **kwargs)


class Driver(Record):
    node: Name
    slots: PositiveInt
    shift_start: int
    shift_end: PositiveInt
    ready: NonNegativeInt
    consent: bool
    offer_until: PositiveInt
    pay: NonNegativeInt


class Parcel(Record):
    id: Name
    holder: Name
    units: PositiveInt
    destination: Name
    deadline: PositiveInt
    service: PositiveInt
    hard: bool


class World(ScenarioInput):
    id: Literal["BLR-01F"]
    revision: Literal[1]
    source: Literal["synthetic"]
    start_utc: str
    zone: Literal["Asia/Kolkata"]
    time: Literal["seconds"]
    money: Literal["paise"]
    load: Literal["slot"]
    drivers: dict[Name, Driver]
    parcels: list[Parcel] = Field(min_length=1)
    travel: dict[Name, dict[Name, NonNegativeInt]]
    breakdown: Name
    safe_transfer: bool
    handover: PositiveInt
    travel_cost_per_second: NonNegativeInt
    late_per_started_minute: NonNegativeInt

    def free(self) -> dict[str, int]:
        remaining = {k: d.slots for k, d in self.drivers.items()}
        for p in self.parcels:
            remaining[p.holder] -= p.units
        return remaining

    @model_validator(mode="after")
    def consistent(self) -> "World":
        instant = datetime.fromisoformat(self.start_utc.removesuffix("Z") + "+00:00")
        if (
            self.start_utc[10:11] != "T"
            or not self.start_utc.endswith("Z")
            or instant.utcoffset() != timedelta(0)
        ):
            raise ValueError("UTC required")
        if self.breakdown not in self.drivers or self.drivers[self.breakdown].consent:
            raise ValueError("broken vehicle unavailable")
        for d in self.drivers.values():
            if (
                d.node not in self.travel
                or not d.shift_start <= d.ready < d.offer_until <= d.shift_end
            ):
                raise ValueError("invalid driver location or bounds")
        if len({p.id for p in self.parcels}) != len(self.parcels):
            raise ValueError("duplicate parcel")
        for p in self.parcels:
            if p.holder not in self.drivers or p.destination not in self.travel:
                raise ValueError("unknown holder or destination")
        if min(self.free().values()) < 0:
            raise ValueError("over capacity")
        for node, row in self.travel.items():
            if row.keys() != self.travel.keys() or any(
                (node == dest) != (seconds == 0) for dest, seconds in row.items()
            ):
                raise ValueError("incomplete or inconsistent directed graph")
        return self
