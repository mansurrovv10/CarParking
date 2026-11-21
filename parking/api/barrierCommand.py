import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session
from parking.database.db import get_db
from parking.database.models import (Barrier, BarrierCommand, BarrierCommandStatusChoices,
                                     BarrierCommandTypeChoices, DirectionChoices,
                                     BarrierSensorObservation, BarrierWorkflow,
                                     ParkingSession, ParkingSessionStatusChoices, VehicleEvent,
                                     VehicleEventStatusChoices)
from parking.database.schema import BarrierCommandOut
from parking.anpr.plate_parser import parse_plate
from parking.api.barrier_state_machine import (BarrierStateMachine, ControllerState,
                                               WorkflowState)

barrier_command_router = APIRouter(prefix="/barrier-commands", tags=["Barrier commands"])
SENSOR_FRESHNESS_SECONDS = 5


def close_workflow_enabled() -> bool:
    """Keep the migrated workflow opt-in until its schema is applied and reviewed."""
    return os.getenv("AUTO_BARRIER_CLOSE_ENABLED", "0") == "1"


def create_open_command(db: Session, barrier: Barrier, idempotency_key: str,
                        event_id: Optional[int] = None, session_id: Optional[int] = None) -> BarrierCommand:
    existing = db.scalar(select(BarrierCommand).where(BarrierCommand.idempotency_key == idempotency_key))
    if existing:
        if (
            existing.barrier_id != barrier.id
            or existing.command != BarrierCommandTypeChoices.OPEN
            or existing.event_id != event_id
            or existing.session_id != session_id
        ):
            raise HTTPException(status.HTTP_409_CONFLICT, "Ключ команды уже использован в другом контексте")
        return existing

    if not barrier.is_active or event_id is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "OPEN требует активный барьер и доверенное событие")

    event = db.get(VehicleEvent, event_id)
    if (
        event is None
        or event.processing_status != VehicleEventStatusChoices.RECOGNIZED
        or not event.plate_number
        or event.confidence is None
        or event.confidence < Decimal("0.80")
        or event.passage_confirmed_at is not None
    ):
        raise HTTPException(status.HTTP_409_CONFLICT, "Событие не прошло backend-проверку допуска")

    parsed = parse_plate(event.plate_number)
    camera = event.camera
    if (
        parsed is None
        or parsed["plate_number"] != event.plate_number
        or camera.barrier_id != barrier.id
        or camera.zone_id != barrier.zone_id
        or camera.direction != barrier.direction
    ):
        raise HTTPException(status.HTTP_409_CONFLICT, "Событие не соответствует барьеру или формату номера")

    if barrier.direction == DirectionChoices.ENTRY:
        if session_id is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, "ENTRY OPEN не должен ссылаться на будущую сессию")
    else:
        session = db.get(ParkingSession, session_id) if session_id is not None else None
        if (
            session is None
            or session.plate_number != event.plate_number
            or session.zone_id != barrier.zone_id
            or session.status != ParkingSessionStatusChoices.ACTIVE
        ):
            raise HTTPException(status.HTTP_409_CONFLICT, "EXIT OPEN требует соответствующую активную сессию")

    command = BarrierCommand(barrier_id=barrier.id, event_id=event_id, session_id=session_id,
                             command=BarrierCommandTypeChoices.OPEN, idempotency_key=idempotency_key,
                             # A command remains PENDING until a configured driver sends it.
                             status=BarrierCommandStatusChoices.PENDING)
    db.add(command)
    db.flush()
    if close_workflow_enabled():
        db.add(BarrierWorkflow(
            event_id=event.id,
            barrier_id=barrier.id,
            state="PENDING",
            controller_state="OPENING",
        ))
        db.flush()
    return command



def create_close_command(db: Session, barrier: Barrier, idempotency_key: str,
                         event_id: int, session_id: Optional[int] = None) -> BarrierCommand:
    if not close_workflow_enabled():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "Automatic CLOSE выключен; требуется миграция и явное включение")
    existing = db.scalar(select(BarrierCommand).where(
        BarrierCommand.idempotency_key == idempotency_key
    ))
    if existing:
        if (existing.command != BarrierCommandTypeChoices.CLOSE or existing.event_id != event_id
                or existing.barrier_id != barrier.id or existing.session_id != session_id):
            raise HTTPException(status.HTTP_409_CONFLICT, "Ключ CLOSE уже использован в другом контексте")
        return existing

    workflow = db.scalar(select(BarrierWorkflow).where(
        BarrierWorkflow.event_id == event_id
    ).with_for_update())
    event = db.get(VehicleEvent, event_id)
    if (workflow is None or event is None or not barrier.is_active
            or event.camera.barrier_id != barrier.id
            or event.camera.zone_id != barrier.zone_id
            or event.camera.direction != barrier.direction
            or workflow.barrier_id != barrier.id
            or workflow.state != "PASSAGE_CONFIRMED"
            or workflow.controller_state != "PASSAGE_CONFIRMED"
            or event.passage_confirmed_at is None):
        raise HTTPException(status.HTTP_409_CONFLICT, "Нет подтверждённого проезда для CLOSE")
    opened = db.scalar(select(BarrierCommand).where(
        BarrierCommand.event_id == event_id,
        BarrierCommand.barrier_id == barrier.id,
        BarrierCommand.command == BarrierCommandTypeChoices.OPEN,
        BarrierCommand.status == BarrierCommandStatusChoices.ACKNOWLEDGED,
    ).order_by(BarrierCommand.id.desc()))
    if opened is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Контроллер не подтвердил OPEN")
    if opened.session_id != session_id:
        raise HTTPException(status.HTTP_409_CONFLICT, "Сессия CLOSE не совпадает с разрешённым OPEN")

    now = datetime.now(timezone.utc)
    zone_clear = db.scalar(select(BarrierSensorObservation).where(
        BarrierSensorObservation.workflow_id == workflow.id,
        BarrierSensorObservation.signal == "ZONE_CLEAR",
    ).order_by(BarrierSensorObservation.observed_at.desc(),
               BarrierSensorObservation.id.desc()).limit(1))
    obstacle = db.scalar(select(BarrierSensorObservation).where(
        BarrierSensorObservation.workflow_id == workflow.id,
        BarrierSensorObservation.signal == "OBSTACLE",
    ).order_by(BarrierSensorObservation.observed_at.desc(),
               BarrierSensorObservation.id.desc()).limit(1))
    if (zone_clear is None or not zone_clear.asserted
            or zone_clear.observed_at > now
            or (now - zone_clear.observed_at).total_seconds() > SENSOR_FRESHNESS_SECONDS
            or zone_clear.observed_at < (opened.acknowledged_at or opened.created_at)
            or workflow.passage_confirmed_at is None
            or zone_clear.observed_at < workflow.passage_confirmed_at
            or (obstacle is not None and obstacle.asserted)):
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "Нужен свежий сигнал свободной зоны и отсутствие препятствия")

    machine = BarrierStateMachine(
        workflow=WorkflowState(workflow.state),
        controller=ControllerState(workflow.controller_state),
        passage_at=workflow.passage_confirmed_at,
        zone_clear_at=zone_clear.observed_at,
        obstacle_at=obstacle.observed_at if obstacle and obstacle.asserted else None,
    )
    if not machine.begin_close(now):
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "State machine отклонила CLOSE: нет свежих безопасных показаний")

    expected_key = f"auto-close:event:{event_id}:attempt:{workflow.close_attempt + 1}"
    if idempotency_key != expected_key:
        raise HTTPException(status.HTTP_409_CONFLICT, "Неверный idempotency key CLOSE")
    command = BarrierCommand(
        barrier_id=barrier.id, event_id=event.id, session_id=session_id,
        command=BarrierCommandTypeChoices.CLOSE, idempotency_key=idempotency_key,
        status=BarrierCommandStatusChoices.PENDING,
    )
    db.add(command)
    db.flush()
    workflow.close_attempt += 1
    workflow.state = "PASSAGE_CONFIRMED"
    workflow.controller_state = machine.controller.value
    workflow.zone_clear_at = zone_clear.observed_at
    workflow.zone_clear_source = zone_clear.source
    return command




@barrier_command_router.get("/", response_model=List[BarrierCommandOut])
def list_commands(barrier_id: Optional[int] = None,
                  command_status: Optional[BarrierCommandStatusChoices] = Query(None, alias="status"),
                  limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0),
                  db: Session = Depends(get_db)):
    stmt = select(BarrierCommand)
    if barrier_id is not None:
        stmt = stmt.where(BarrierCommand.barrier_id == barrier_id)
    if command_status is not None:
        stmt = stmt.where(BarrierCommand.status == command_status)
    stmt = stmt.order_by(BarrierCommand.created_at.desc()).limit(limit).offset(offset)
    return db.scalars(stmt).all()


@barrier_command_router.get("/{command_id}", response_model=BarrierCommandOut)
def get_command(command_id: int, db: Session = Depends(get_db)):
    command = db.get(BarrierCommand, command_id)
    if not command:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Команда не найдена")
    return command
