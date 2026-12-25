"""Add optional narrative minutes and freeze them on exact launch (#328)."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a5931fb86b70"
down_revision: str | None = "f25d908bac61"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("inject", sa.Column("scenario_time_offset_minutes", sa.Integer(), nullable=True))
    # Extend the launch guard without replacing the existing function or changing
    # how legacy runs and runtime additions are classified.
    op.execute(
        """
        CREATE FUNCTION reject_exact_launch_scenario_time_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM exercise
                WHERE id = OLD.exercise_id AND launch_provenance = 'exact'
            ) THEN
                RAISE EXCEPTION 'launch-configured inject fields are immutable';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER exact_launch_scenario_time_immutable
        BEFORE UPDATE OF scenario_time_offset_minutes ON inject
        FOR EACH ROW WHEN (
            OLD.created_during_run IS FALSE AND
            NEW.scenario_time_offset_minutes IS DISTINCT FROM OLD.scenario_time_offset_minutes
        )
        EXECUTE FUNCTION reject_exact_launch_scenario_time_mutation()
        """
    )


def downgrade() -> None:
    # Take the eventual DROP COLUMN lock before checking, so no writer can add
    # a narrative offset between the check and the end of this transaction.
    op.execute("LOCK TABLE inject IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM inject WHERE scenario_time_offset_minutes IS NOT NULL) THEN
                RAISE EXCEPTION 'Downgrade would discard stored inject scenario times.'
                    USING HINT = 'Keep the current schema.';
            END IF;
        END;
        $$
        """
    )
    op.execute("DROP TRIGGER exact_launch_scenario_time_immutable ON inject")
    op.execute("DROP FUNCTION reject_exact_launch_scenario_time_mutation()")
    op.drop_column("inject", "scenario_time_offset_minutes")
