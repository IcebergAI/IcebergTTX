"""The facilitator's draft plan, including explicit per-run roster choices."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.user import UserRole
from app.schemas.scenario_json import ParticipantTeam

RecordId = Annotated[int, Field(gt=0, le=2_147_483_647)]
CheckCode = Literal["participants", "audience", "invitations", "timing", "conflicts", "delivery"]
Invitation = Literal["untracked", "pending", "accepted", "declined"]


class PlanUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0, le=2_147_483_647)
    local_start: str | None
    timezone: str = Field(min_length=1, max_length=100)
    fold: Literal[0, 1] | None = None
    duration_minutes: int = Field(strict=True, ge=1, le=1440)
    reminder_minutes: Literal[15, 60, 1440] | None = None
    required_checks: list[CheckCode] = Field(max_length=6)

    @field_validator("required_checks")
    @classmethod
    def distinct_checks(cls, value: list[CheckCode]) -> list[CheckCode]:
        if len(set(value)) != len(value):
            raise ValueError("Choose each check once")
        return value


class PlanRead(PlanUpdate):
    starts_at: datetime | None


class Check(BaseModel):
    code: CheckCode
    label: str
    passed: bool
    detail: str
    required: bool


class MemberRead(BaseModel):
    member_id: int
    user_id: int
    name: str
    role: UserRole
    group_id: str | None
    active: bool
    invitation_state: Invitation


class InvitationUpdate(BaseModel):
    member_id: RecordId
    expected_state: Invitation
    invitation_state: Invitation


class RosterSource(BaseModel):
    id: int
    title: str


class Candidate(BaseModel):
    user_id: int
    name: str
    prior_role: UserRole
    role: UserRole
    prior_group_id: str | None
    already_enrolled: bool


class RosterChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: RecordId
    role: UserRole
    group_id: str | None


class RosterImport(BaseModel):
    members: list[RosterChoice] = Field(min_length=1, max_length=50)


class NoticeRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    kind: Literal["rehearsal", "reminder"]
    outcome: Literal["delivered", "unavailable"]
    created_at: datetime
    revision: int


class PreparationRead(BaseModel):
    exercise_id: int
    title: str
    plan: PlanRead
    teams: list[ParticipantTeam]
    members: list[MemberRead]
    sources: list[RosterSource]
    checks: list[Check]
    notices: list[NoticeRead]


class AgendaItem(BaseModel):
    exercise_id: int
    starts_at: datetime
    timezone: str
    reminded: bool
