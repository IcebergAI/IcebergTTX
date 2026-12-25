"""Optional draft plans and private in-app notice receipts."""

from datetime import UTC, datetime

from sqlalchemy import CheckConstraint, Column, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel


class ExercisePlan(SQLModel, table=True):
    __table_args__ = (
        CheckConstraint("revision > 0", name="ck_exerciseplan_revision"),
        CheckConstraint("duration_minutes BETWEEN 1 AND 1440", name="ck_exerciseplan_duration"),
        CheckConstraint(
            "reminder_minutes IS NULL OR "
            "(starts_at IS NOT NULL AND reminder_minutes IN (15, 60, 1440))",
            name="ck_exerciseplan_reminder",
        ),
    )

    exercise_id: int = Field(primary_key=True, foreign_key="exercise.id", ondelete="CASCADE")
    revision: int = 1
    starts_at: datetime | None = None
    timezone: str = "UTC"
    duration_minutes: int = 60
    reminder_minutes: int | None = None
    required_checks: list[str] = Field(
        default_factory=list, sa_column=Column(JSONB, nullable=False)
    )
    updated_by: int = Field(foreign_key="user.id")
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class PreparationNotice(SQLModel, table=True):
    __table_args__ = (
        UniqueConstraint(
            "exercise_id", "recipient_id", "revision", "kind", name="uq_preparationnotice_delivery"
        ),
        CheckConstraint("revision >= 0", name="ck_preparationnotice_revision"),
        CheckConstraint("kind IN ('rehearsal', 'reminder')", name="ck_preparationnotice_kind"),
        CheckConstraint(
            "outcome IN ('delivered', 'unavailable')", name="ck_preparationnotice_outcome"
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    exercise_id: int = Field(foreign_key="exercise.id", ondelete="CASCADE")
    recipient_id: int = Field(foreign_key="user.id", ondelete="CASCADE", index=True)
    revision: int
    kind: str
    outcome: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
