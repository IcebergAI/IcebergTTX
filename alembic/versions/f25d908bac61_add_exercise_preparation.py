"""Add optional exercise plans, invitation tracking and notice receipts (#314)."""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "f25d908bac61"
down_revision: str | None = "c91a65b30e24"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "exerciseplan",
        sa.Column("exercise_id", sa.Integer(), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True)),
        sa.Column("timezone", sa.String(), nullable=False),
        sa.Column("duration_minutes", sa.Integer(), nullable=False),
        sa.Column("reminder_minutes", sa.Integer()),
        sa.Column("required_checks", postgresql.JSONB(), nullable=False),
        sa.Column("updated_by", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["exercise_id"], ["exercise.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["updated_by"], ["user.id"]),
        sa.CheckConstraint("revision > 0", name="ck_exerciseplan_revision"),
        sa.CheckConstraint("duration_minutes BETWEEN 1 AND 1440", name="ck_exerciseplan_duration"),
        sa.CheckConstraint(
            "reminder_minutes IS NULL OR "
            "(starts_at IS NOT NULL AND reminder_minutes IN (15, 60, 1440))",
            name="ck_exerciseplan_reminder",
        ),
    )
    op.create_table(
        "preparationnotice",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("exercise_id", sa.Integer(), nullable=False),
        sa.Column("recipient_id", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("outcome", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["exercise_id"], ["exercise.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["recipient_id"], ["user.id"], ondelete="CASCADE"),
        sa.UniqueConstraint(
            "exercise_id", "recipient_id", "revision", "kind", name="uq_preparationnotice_delivery"
        ),
        sa.CheckConstraint("revision >= 0", name="ck_preparationnotice_revision"),
        sa.CheckConstraint("kind IN ('rehearsal', 'reminder')", name="ck_preparationnotice_kind"),
        sa.CheckConstraint(
            "outcome IN ('delivered', 'unavailable')", name="ck_preparationnotice_outcome"
        ),
    )
    op.create_index("ix_preparationnotice_recipient_id", "preparationnotice", ["recipient_id"])

    # Keep the default for enrolments made by older replicas during rolling upgrades.
    op.add_column(
        "exercisemember",
        sa.Column("invitation_state", sa.String(), nullable=False, server_default="untracked"),
    )
    op.create_check_constraint(
        "ck_exercisemember_invitation_state",
        "exercisemember",
        "invitation_state IN ('untracked', 'pending', 'accepted', 'declined')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_exercisemember_invitation_state", "exercisemember", type_="check")
    op.drop_column("exercisemember", "invitation_state")
    op.drop_table("preparationnotice")
    op.drop_table("exerciseplan")
