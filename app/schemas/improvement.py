"""Facilitator improvement register requests and responses."""

from datetime import date, datetime
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

type PositiveId = Annotated[int, Field(strict=True, gt=0, le=2_147_483_647)]
type ActionSource = Literal["report", "debrief", "inject"]


class _ActionFields(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=200)
    owner_id: PositiveId
    due_date: date
    priority: Literal["low", "normal", "high"] = "normal"
    objective: str | None = Field(default=None, max_length=240)
    evidence: str | None = Field(default=None, max_length=2000)

    @field_validator("due_date", mode="before")
    @classmethod
    def calendar_date(cls, value):
        # Pydantic also accepts Unix timestamps and midnight datetimes by default.
        if isinstance(value, str) and len(value) == 10 and value[4] == value[7] == "-":
            return value
        if type(value) is date:
            return value
        raise ValueError("Use YYYY-MM-DD for the target date")

    @field_validator(
        "title",
        "objective",
        "evidence",
        "source_excerpt",
        "blocker",
        "retest_outcome",
        mode="before",
        check_fields=False,
    )
    @classmethod
    def clean_text(cls, value):
        if isinstance(value, str):
            if "\x00" in value:
                raise ValueError("Text cannot contain NUL")
            return value.strip() or None
        return value


class ActionCreate(_ActionFields):
    source: ActionSource
    source_inject_id: PositiveId | None = None
    source_excerpt: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def check_source(self) -> Self:
        if (self.source == "inject") != (self.source_inject_id is not None):
            raise ValueError("Only an inject source requires an inject ID")
        if (self.source == "debrief") != (self.source_excerpt is not None):
            raise ValueError("Only a debrief source requires a saved excerpt")
        return self


class ActionUpdate(_ActionFields):
    revision: PositiveId
    status: Literal["identified", "in_progress", "closed", "validated"]
    blocker: str | None = Field(default=None, max_length=500)
    retest_exercise_id: PositiveId | None = None
    retest_outcome: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def check_outcome(self) -> Self:
        if (self.retest_exercise_id is None) != (self.retest_outcome is None):
            raise ValueError("Provide both the retest exercise and its outcome")
        if self.status in ("closed", "validated") and (not self.evidence or self.blocker):
            raise ValueError("Closure requires evidence and no blocker")
        if self.status == "validated" and self.retest_exercise_id is None:
            raise ValueError("Validation requires a recorded retest")
        return self


class ActionRead(ActionUpdate):
    id: int
    exercise_id: int
    source: ActionSource
    source_inject_id: int | None
    source_excerpt: str | None
    source_label: str
    owner_name: str
    owner_active: bool
    overdue: bool
    updated_at: datetime
    updated_by: int


class ActionHistoryEntry(BaseModel):
    revision: int
    actor_id: int
    actor_name: str
    at: datetime
    snapshot: dict[str, Any]


class ActionOwner(BaseModel):
    id: int
    name: str


class ActionRetest(BaseModel):
    id: int
    title: str


class ActionRegister(BaseModel):
    actions: list[ActionRead]
    owners: list[ActionOwner]
    retests: list[ActionRetest]
