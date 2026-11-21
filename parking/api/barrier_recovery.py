"""Fail-closed reconciliation for workflows interrupted by process restart."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from parking.database.models import BarrierWorkflow


def recover_unfinished_workflows(db: Session) -> int:
    """Mark every nonterminal workflow unknown; never release its reservation."""
    rows = db.scalars(
        select(BarrierWorkflow)
        .where(BarrierWorkflow.state != "COMPLETED")
        .with_for_update()
    ).all()
    for workflow in rows:
        workflow.state = "RECOVERY_REQUIRED"
        workflow.controller_state = "UNKNOWN"
        workflow.recovery_reason = "Backend restarted; controller and vehicle position require reconciliation"
    if rows:
        db.commit()
    return len(rows)
