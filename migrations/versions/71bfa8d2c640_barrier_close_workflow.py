"""Align legacy PostgreSQL ENUM names with the current ORM.

Revision ID: 71bfa8d2c640
Revises: 0c05495809a6

This revision does not create barrier workflow tables or issue CLOSE commands.
The physical controller owns automatic closing; the backend only issues OPEN.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "71bfa8d2c640"
down_revision: Union[str, Sequence[str], None] = "0c05495809a6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


ENUM_MAPPINGS = (
    ("vehicleeventstatuschoices", "vehicle_event_status_choices",
     "vehicle_event", "processing_status",
     {"PENDING", "RECOGNIZED", "NEEDS_REVIEW", "REJECTED"}),
    ("parkingsessionstatuschoices", "parking_session_status_choices",
     "parking_session", "status", {"ACTIVE", "CLOSED"}),
    ("barriercommandstatuschoices", "barrier_command_status_choices",
     "barrier_command", "status",
     {"PENDING", "SENT", "ACKNOWLEDGED", "FAILED", "TIMEOUT"}),
    ("barriercommandtypechoices", "barrier_command_type_choices",
     "barrier_command", "command", {"OPEN", "CLOSE"}),
)


def _enum_exists(bind, schema: str, type_name: str) -> bool:
    return bool(bind.execute(sa.text("""
        SELECT EXISTS (
            SELECT 1 FROM pg_type t
            JOIN pg_namespace n ON n.oid = t.typnamespace
            WHERE n.nspname = :schema AND t.typname = :type_name
        )
    """), {"schema": schema, "type_name": type_name}).scalar())


def _reconcile_enum(bind, schema: str, old_name: str, new_name: str,
                    table_name: str, column_name: str,
                    expected_labels: set[str]) -> None:
    old_exists = _enum_exists(bind, schema, old_name)
    new_exists = _enum_exists(bind, schema, new_name)
    if old_exists and new_exists:
        raise RuntimeError(
            f"Both ENUM types {old_name} and {new_name} exist; refusing ambiguous rename"
        )
    if not old_exists and not new_exists:
        raise RuntimeError(f"Neither ENUM type {old_name} nor {new_name} exists")

    actual_name = old_name if old_exists else new_name
    bound_name = bind.execute(sa.text("""
        SELECT udt_name FROM information_schema.columns
        WHERE table_schema = :schema AND table_name = :table_name
          AND column_name = :column_name
    """), {"schema": schema, "table_name": table_name,
          "column_name": column_name}).scalar()
    if bound_name != actual_name:
        raise RuntimeError(
            f"{table_name}.{column_name} is bound to {bound_name}, expected {actual_name}"
        )

    labels = set(bind.execute(sa.text("""
        SELECT e.enumlabel FROM pg_enum e
        JOIN pg_type t ON t.oid = e.enumtypid
        JOIN pg_namespace n ON n.oid = t.typnamespace
        WHERE n.nspname = :schema AND t.typname = :type_name
    """), {"schema": schema, "type_name": actual_name}).scalars())
    if table_name == "barrier_command" and column_name == "command":
        if labels not in ({"OPEN"}, {"OPEN", "CLOSE"}):
            raise RuntimeError(f"Unexpected command ENUM labels: {sorted(labels)}")
    elif labels != expected_labels:
        raise RuntimeError(
            f"Unexpected ENUM labels for {table_name}.{column_name}: {sorted(labels)}"
        )

    bindings = set(bind.execute(sa.text("""
        SELECT table_name, column_name FROM information_schema.columns
        WHERE table_schema = :schema AND udt_name = :type_name
    """), {"schema": schema, "type_name": actual_name}).all())
    if bindings != {(table_name, column_name)}:
        raise RuntimeError(
            f"ENUM {actual_name} has unexpected column bindings: {sorted(bindings)}"
        )

    if old_exists:
        preparer = bind.dialect.identifier_preparer
        qualified = f"{preparer.quote_schema(schema)}.{preparer.quote(old_name)}"
        op.execute(sa.text(
            f"ALTER TYPE {qualified} RENAME TO {preparer.quote(new_name)}"
        ))


def upgrade() -> None:
    bind = op.get_bind()
    schema = bind.execute(sa.text("SELECT current_schema()")).scalar()
    if not schema:
        raise RuntimeError("No current PostgreSQL schema; refusing ENUM reconciliation")

    for mapping in ENUM_MAPPINGS:
        _reconcile_enum(bind, schema, *mapping)

    # Do not add a CLOSE label here. Historical databases may already have it;
    # fresh databases need only OPEN because automatic CLOSE belongs to the
    # controller. Keeping this migration transactional also avoids enum-label
    # visibility hazards.


def downgrade() -> None:
    raise RuntimeError(
        "ENUM reconciliation is forward-only; do not remove labels or rename types back"
    )
