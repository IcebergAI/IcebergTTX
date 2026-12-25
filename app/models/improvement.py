"""Exercise-owned actions and their append-only, attributed revisions."""

from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import CheckConstraint, Column, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel


class ImprovementAction(SQLModel, table=True):
    __table_args__ = (
        CheckConstraint("source IN ('report', 'debrief', 'inject')", name="ck_action_source"),
        CheckConstraint("priority IN ('low', 'normal', 'high')", name="ck_action_priority"),
        CheckConstraint(
            "status IN ('identified', 'in_progress', 'closed', 'validated')",
            name="ck_action_status",
        ),
        CheckConstraint("revision > 0", name="ck_action_revision"),
        CheckConstraint("retest_exercise_id <> exercise_id", name="ck_action_distinct_retest"),
    )

    id: int | None = Field(default=None, primary_key=True)
    # Only the original exercise owns this record. A retest is a reference.
    exercise_id: int = Field(foreign_key="exercise.id", ondelete="CASCADE", index=True)
    source: str = Field(max_length=7)
    source_label: str
    source_inject_id: int | None = Field(
        default=None, foreign_key="inject.id", ondelete="SET NULL", index=True
    )
    source_excerpt: str | None = Field(default=None, max_length=500)
    title: str = Field(max_length=200)
    owner_id: int = Field(foreign_key="user.id")
    due_date: date
    priority: str = Field(default="normal", max_length=6)
    objective: str | None = Field(default=None, max_length=240)
    evidence: str | None = Field(default=None, max_length=2000)
    status: str = Field(default="identified", max_length=11)
    blocker: str | None = Field(default=None, max_length=500)
    retest_exercise_id: int | None = Field(default=None, foreign_key="exercise.id", index=True)
    retest_outcome: str | None = Field(default=None, max_length=1000)
    revision: int = 1
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_by: int = Field(foreign_key="user.id")


class ImprovementRevision(SQLModel, table=True):
    __table_args__ = (
        UniqueConstraint("action_id", "revision", name="uq_improvementrevision_action_revision"),
        CheckConstraint("revision > 0", name="ck_improvementrevision_positive"),
    )

    id: int | None = Field(default=None, primary_key=True)
    action_id: int = Field(foreign_key="improvementaction.id", ondelete="CASCADE")
    revision: int
    actor_id: int = Field(foreign_key="user.id")
    at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    snapshot: dict[str, Any] = Field(sa_column=Column(JSONB, nullable=False))
