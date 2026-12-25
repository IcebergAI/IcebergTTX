"""Add the exercise improvement register and its revision history (#313)."""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "c91a65b30e24"
down_revision: str | None = "e1a2b3c4d5f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "improvementaction",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("exercise_id", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(7), nullable=False),
        sa.Column("source_label", sa.String(), nullable=False),
        sa.Column("source_inject_id", sa.Integer()),
        sa.Column("source_excerpt", sa.String(500)),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("due_date", sa.Date(), nullable=False),
        sa.Column("priority", sa.String(6), nullable=False),
        sa.Column("objective", sa.String(240)),
        sa.Column("evidence", sa.String(2000)),
        sa.Column("status", sa.String(11), nullable=False),
        sa.Column("blocker", sa.String(500)),
        sa.Column("retest_exercise_id", sa.Integer()),
        sa.Column("retest_outcome", sa.String(1000)),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_by", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["exercise_id"], ["exercise.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["source_inject_id"], ["inject.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["owner_id"], ["user.id"]),
        sa.ForeignKeyConstraint(["retest_exercise_id"], ["exercise.id"]),
        sa.ForeignKeyConstraint(["updated_by"], ["user.id"]),
        sa.CheckConstraint("source IN ('report', 'debrief', 'inject')", name="ck_action_source"),
        sa.CheckConstraint("priority IN ('low', 'normal', 'high')", name="ck_action_priority"),
        sa.CheckConstraint(
            "status IN ('identified', 'in_progress', 'closed', 'validated')",
            name="ck_action_status",
        ),
        sa.CheckConstraint("revision > 0", name="ck_action_revision"),
        sa.CheckConstraint("retest_exercise_id <> exercise_id", name="ck_action_distinct_retest"),
    )
    for column in ("exercise_id", "source_inject_id", "retest_exercise_id"):
        op.create_index(f"ix_improvementaction_{column}", "improvementaction", [column])

    op.create_table(
        "improvementrevision",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("action_id", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("snapshot", postgresql.JSONB(), nullable=False),
        sa.ForeignKeyConstraint(["action_id"], ["improvementaction.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["actor_id"], ["user.id"]),
        sa.UniqueConstraint("action_id", "revision", name="uq_improvementrevision_action_revision"),
        sa.CheckConstraint("revision > 0", name="ck_improvementrevision_positive"),
    )


def downgrade() -> None:
    op.drop_table("improvementrevision")
    op.drop_table("improvementaction")
