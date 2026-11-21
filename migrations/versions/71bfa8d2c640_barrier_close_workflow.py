"""Add CLOSE and durable virtual barrier workflow state.

Revision ID: 71bfa8d2c640
Revises: 0c05495809a6

Forward-only: PostgreSQL enum labels are not safely removable in place.
The enum preflight intentionally aborts if the historical type is absent in
the active schema. The actual database schema must be inspected before apply.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "71bfa8d2c640"
down_revision: Union[str, Sequence[str], None] = "0c05495809a6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # The initial migration names this native enum barrier_command_type_choices.
    # Do not guess/rename a differently named live type without a schema audit.
    op.execute(sa.text("""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_type t
                JOIN pg_namespace n ON n.oid = t.typnamespace
                WHERE t.typname = 'barrier_command_type_choices'
                  AND n.nspname = current_schema()
            ) THEN
                RAISE EXCEPTION 'Expected enum barrier_command_type_choices in current_schema(); inspect actual schema before applying';
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM pg_type t
                JOIN pg_namespace n ON n.oid = t.typnamespace
                WHERE t.typname = 'vehicle_event_status_choices'
                  AND n.nspname = current_schema()
            ) THEN
                RAISE EXCEPTION 'Expected enum vehicle_event_status_choices in current_schema(); inspect actual schema before applying';
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM pg_type t
                JOIN pg_namespace n ON n.oid = t.typnamespace
                WHERE t.typname = 'vehicle_event_status_choices'
                  AND n.nspname = current_schema()
            ) THEN
                RAISE EXCEPTION 'Expected enum vehicle_event_status_choices in current_schema(); inspect actual schema before applying';
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM pg_enum e
                JOIN pg_type t ON t.oid = e.enumtypid
                JOIN pg_namespace n ON n.oid = t.typnamespace
                WHERE t.typname = 'barrier_command_type_choices'
                  AND n.nspname = current_schema()
                  AND e.enumlabel = 'OPEN'
            ) THEN
                RAISE EXCEPTION 'barrier_command_type_choices does not contain OPEN; migration aborted';
            END IF;
        END $$;
    """))
    op.execute("ALTER TYPE barrier_command_type_choices ADD VALUE IF NOT EXISTS 'CLOSE'")

    op.create_table(
        "barrier_workflow",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("event_id", sa.Integer(), sa.ForeignKey("vehicle_event.id"), nullable=False, unique=True),
        sa.Column("barrier_id", sa.Integer(), sa.ForeignKey("barrier.id"), nullable=False),
        sa.Column("state", sa.String(length=32), nullable=False),
        sa.Column("controller_state", sa.String(length=24), nullable=False),
        sa.Column("passage_confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("passage_source", sa.String(length=80), nullable=True),
        sa.Column("zone_clear_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("zone_clear_source", sa.String(length=80), nullable=True),
        sa.Column("obstacle_detected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("recovery_reason", sa.String(length=250), nullable=True),
        sa.Column("close_attempt", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "state IN ('PENDING','OPENED','PASSAGE_CONFIRMED','COMPLETED','RECOVERY_REQUIRED')",
            name="ck_barrier_workflow_state",
        ),
        sa.CheckConstraint(
            "controller_state IN ('UNKNOWN','OPENING','OPEN','PASSAGE_CONFIRMED','CLOSING','CLOSED','BLOCKED')",
            name="ck_barrier_workflow_controller_state",
        ),
        sa.CheckConstraint("close_attempt >= 0", name="ck_barrier_workflow_close_attempt"),
    )
    op.create_index("ix_barrier_workflow_state", "barrier_workflow", ["state"])
    op.create_table(
        "barrier_sensor_observation",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("workflow_id", sa.Integer(), sa.ForeignKey("barrier_workflow.id"), nullable=False),
        sa.Column("event_id", sa.Integer(), sa.ForeignKey("vehicle_event.id"), nullable=False),
        sa.Column("barrier_id", sa.Integer(), sa.ForeignKey("barrier.id"), nullable=False),
        sa.Column("signal", sa.String(length=32), nullable=False),
        sa.Column("asserted", sa.Boolean(), nullable=False),
        sa.Column("source", sa.String(length=80), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=120), nullable=False, unique=True),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("barrier_id", "source", "sequence", name="uq_sensor_source_sequence"),
        sa.CheckConstraint("signal IN ('PASSAGE_COMPLETED','ZONE_CLEAR','OBSTACLE')",
                           name="ck_barrier_sensor_signal"),
        sa.CheckConstraint("sequence >= 0", name="ck_barrier_sensor_sequence"),
    )
    op.create_index("ix_barrier_sensor_event_signal", "barrier_sensor_observation",
                    ["event_id", "signal", "observed_at"])
    # Existing OPEN work cannot be inferred as physically closed after deploy.
    # Carry every historical event without an acknowledged CLOSE into recovery.
    op.execute(sa.text("""
        INSERT INTO barrier_workflow
            (event_id, barrier_id, state, controller_state, passage_confirmed_at,
             passage_source, recovery_reason)
        SELECT DISTINCT ON (e.id)
            e.id, bc.barrier_id, 'RECOVERY_REQUIRED', 'UNKNOWN',
            e.passage_confirmed_at, e.passage_source,
            'Pre-migration OPEN state requires controller reconciliation'
        FROM vehicle_event e
        JOIN barrier_command bc ON bc.event_id = e.id
        WHERE bc.command = 'OPEN'
          AND NOT EXISTS (
              SELECT 1 FROM barrier_command cc
              WHERE cc.event_id = e.id AND cc.command = 'CLOSE'
                AND cc.status = 'ACKNOWLEDGED'
          )
        ORDER BY e.id, bc.id DESC
    """))


def downgrade() -> None:
    raise RuntimeError(
        "This revision is forward-only: CLOSE is a PostgreSQL enum label and "
        "workflow rows may contain safety evidence. Restore from a reviewed backup instead."
    )
