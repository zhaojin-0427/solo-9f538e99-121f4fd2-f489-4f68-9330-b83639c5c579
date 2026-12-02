"""Pydantic request/response models."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from .scheduling import WEEKDAY_NUMBER


class ShowCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    timezone: str = Field(description="IANA timezone name, e.g. America/New_York")
    first_week_start: date = Field(
        description="Any date inside the first week; normalized to that week's Monday"
    )
    num_weeks: int = Field(gt=0, le=10_000)
    weekday: Literal[
        "monday", "tuesday", "wednesday", "thursday",
        "friday", "saturday", "sunday",
    ]
    hour: int = Field(ge=0, le=23)
    minute: int = Field(ge=0, le=59)

    @property
    def weekday_number(self) -> int:
        return WEEKDAY_NUMBER[self.weekday]


class SlotUpdate(BaseModel):
    """Change the regular slot starting from ``valid_from_week`` (inclusive)."""

    valid_from_week: int = Field(ge=1)
    weekday: Literal[
        "monday", "tuesday", "wednesday", "thursday",
        "friday", "saturday", "sunday",
    ]
    hour: int = Field(ge=0, le=23)
    minute: int = Field(ge=0, le=59)

    @property
    def weekday_number(self) -> int:
        return WEEKDAY_NUMBER[self.weekday]


class OverrideUpsert(BaseModel):
    """Single-episode override. The episode number itself never changes."""

    action: Literal["reschedule", "cancel", "clear"]
    air_utc: datetime | None = Field(
        default=None,
        description="Required for reschedule; timezone-aware instant (UTC / Z)",
    )
    note: str | None = None

    @field_validator("air_utc")
    @classmethod
    def _aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("air_utc must be timezone-aware (e.g. 2026-03-15T23:00:00Z)")
        return value


class ShowOut(BaseModel):
    id: int
    name: str
    timezone: str
    first_monday: date
    num_weeks: int


class SlotRuleOut(BaseModel):
    valid_from_week: int
    weekday: int
    hour: int
    minute: int


class EpisodeOut(BaseModel):
    show_id: int
    show_name: str | None = None
    episode_no: int
    status: str
    air_utc: datetime | None
    local_date: date | None


class ScheduleRow(BaseModel):
    show_id: int
    show_name: str
    episode_no: int
    status: str
    air_utc: datetime
    local_date: date | None
