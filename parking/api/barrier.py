from datetime import datetime, timezone, timedelta
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from parking.database.db import get_db
from parking.database.models import (Barrier, BarrierCommand, BarrierCommandStatusChoices,
                                     BarrierCommandTypeChoices, BarrierStatusChoices,
                                     BarrierSensorObservation, BarrierWorkflow, ParkingZone,
                                     VehicleEvent, VehicleEventStatusChoices)
from parking.database.schema import (BarrierAckRequest, BarrierCommandOut, BarrierCreate,
                                     BarrierOpenRequest, BarrierOut, BarrierSensorObservationIn,
                                     BarrierWorkflowOut, PassageConfirm)
from parking.api.auth import (authorize_anpr_or_operator,
                              authorize_operator_origin, authorize_virtual_barrier,
                              authorize_virtual_sensor)
from parking.api.barrierCommand import close_workflow_enabled, create_close_command
from parking.api.barrier_state_machine import (BarrierStateMachine, ControllerState,
                                               WorkflowState)

barrier_router = APIRouter(prefix="/barriers", tags=["Barriers"])


def _get_barrier_or_404(db: Session, barrier_id: int) -> Barrier:
    barrier = db.get(Barrier, barrier_id)
    if not barrier:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Шлагбаум не найден")
    return barrier


@barrier_router.post("/", response_model=BarrierOut, status_code=status.HTTP_201_CREATED,
                     dependencies=[Depends(authorize_operator_origin)])
def create_barrier(data: BarrierCreate, db: Session = Depends(get_db)):
    if not db.get(ParkingZone, data.zone_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Зона не найдена")
    barrier = Barrier(**data.model_dump())
    db.add(barrier)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Шлагбаум с таким code уже существует")
    db.refresh(barrier)
    return barrier


@barrier_router.get("/", response_model=List[BarrierOut])
def list_barriers(zone_id: Optional[int] = None, db: Session = Depends(get_db)):
    stmt = select(Barrier).order_by(Barrier.id)
    if zone_id is not None:
        stmt = stmt.where(Barrier.zone_id == zone_id)
    return db.scalars(stmt).all()


@barrier_router.get("/{barrier_id}", response_model=BarrierOut)
def get_barrier(barrier_id: int, db: Session = Depends(get_db)):
    return _get_barrier_or_404(db, barrier_id)


@barrier_router.post(
    "/{barrier_id}/open",
    response_model=BarrierCommandOut,
    dependencies=[Depends(authorize_anpr_or_operator)],
)
def open_barrier(barrier_id: int, data: BarrierOpenRequest, db: Session = Depends(get_db)):
    barrier = _get_barrier_or_404(db, barrier_id)
    if not barrier.is_active:
        raise HTTPException(status.HTTP_409_CONFLICT, "Шлагбаум отключён")
    if data.event_id is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "OPEN требует id доверенного события")
    event = db.get(VehicleEvent, data.event_id)
    if not event:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Событие не найдено")
    if data.idempotency_key != f"auto-open:event:{event.id}":
        raise HTTPException(status.HTTP_409_CONFLICT, "Неверный idempotency key для события")
    command = db.scalar(
        select(BarrierCommand).where(
            BarrierCommand.idempotency_key == data.idempotency_key
        )
    )
    if (
            command is None
            or command.barrier_id != barrier.id
            or command.command != BarrierCommandTypeChoices.OPEN
            or command.event_id != event.id
            or command.session_id != data.session_id
            or event.camera.barrier_id != barrier.id
            or event.camera.zone_id != barrier.zone_id
            or event.camera.direction != barrier.direction
            or event.processing_status != VehicleEventStatusChoices.RECOGNIZED
            or event.passage_confirmed_at is not None
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "OPEN создаётся только доверенным ANPR workflow и не может быть создан клиентом",
        )
    return command


@barrier_router.post(
    "/{barrier_id}/ack",
    response_model=BarrierCommandOut,
    dependencies=[Depends(authorize_virtual_barrier)],
)
def ack_barrier(barrier_id: int, data: BarrierAckRequest, db: Session = Depends(get_db)):
    barrier = _get_barrier_or_404(db, barrier_id)
    command = db.scalar(
        select(BarrierCommand).where(
            BarrierCommand.idempotency_key == data.idempotency_key,
            BarrierCommand.barrier_id == barrier.id
        ).with_for_update()
    )
    if not command:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Команда для этого шлагбаума не найдена")
    if command.status == BarrierCommandStatusChoices.PENDING:
        raise HTTPException(status.HTTP_409_CONFLICT, "Команду нельзя подтвердить до отправки драйвером")
    if command.command != BarrierCommandTypeChoices.OPEN:
        if not close_workflow_enabled():
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                                "CLOSE выключен до применения миграции")

    final_statuses = {BarrierCommandStatusChoices.ACKNOWLEDGED,
                      BarrierCommandStatusChoices.FAILED,
                      BarrierCommandStatusChoices.TIMEOUT}
    if command.status in final_statuses:
        return command

    now = datetime.now(timezone.utc)
    barrier.last_seen_at = now

    workflow = None
    if close_workflow_enabled() and command.event_id is not None:
        workflow = db.scalar(select(BarrierWorkflow).where(
            BarrierWorkflow.event_id == command.event_id
        ).with_for_update())

    if data.result == "acknowledged":
        if command.command == BarrierCommandTypeChoices.CLOSE and (
                workflow is None or workflow.controller_state != "CLOSING"):
            raise HTTPException(status.HTTP_409_CONFLICT,
                                "Нет сохранённого перехода CLOSING для этой команды")
        if workflow is not None:
            machine = BarrierStateMachine(
                workflow=WorkflowState(workflow.state),
                controller=ControllerState(workflow.controller_state),
                passage_at=workflow.passage_confirmed_at,
                zone_clear_at=workflow.zone_clear_at,
                obstacle_at=workflow.obstacle_detected_at,
            )
            machine.acknowledge(command.command.name, data.result)
            if machine.workflow == WorkflowState.RECOVERY_REQUIRED:
                workflow.state = WorkflowState.RECOVERY_REQUIRED.value
                workflow.controller_state = ControllerState.UNKNOWN.value
                workflow.recovery_reason = "Controller ACK conflicts with persisted workflow state"
                command.status = BarrierCommandStatusChoices.FAILED
                command.acknowledged_at = now
                barrier.status = BarrierStatusChoices.UNKNOWN
                db.commit()
                raise HTTPException(status.HTTP_409_CONFLICT,
                                    "ACK не соответствует текущему состоянию workflow")
            workflow.state = machine.workflow.value
            workflow.controller_state = machine.controller.value
        command.status = BarrierCommandStatusChoices.ACKNOWLEDGED
        command.acknowledged_at = now
        if command.command == BarrierCommandTypeChoices.CLOSE:
            workflow.state = "COMPLETED"
            workflow.controller_state = "CLOSED"
            workflow.recovery_reason = None
            barrier.status = BarrierStatusChoices.CLOSED
        else:
            barrier.status = BarrierStatusChoices.OPEN
            if workflow is not None:
                if command.idempotency_key.startswith("auto-reopen:"):
                    workflow.state = "PASSAGE_CONFIRMED" if workflow.passage_confirmed_at else "OPENED"
                    workflow.controller_state = "PASSAGE_CONFIRMED" if workflow.passage_confirmed_at else "OPEN"
                else:
                    workflow.state = "PASSAGE_CONFIRMED" if workflow.passage_confirmed_at else "OPENED"
                    workflow.controller_state = "PASSAGE_CONFIRMED" if workflow.passage_confirmed_at else "OPEN"
                workflow.recovery_reason = None
    elif data.result == "failed":
        command.status = BarrierCommandStatusChoices.FAILED
        command.acknowledged_at = now
        barrier.status = BarrierStatusChoices.UNKNOWN
        if workflow is not None:
            workflow.state = "RECOVERY_REQUIRED"
            workflow.controller_state = "UNKNOWN"
            workflow.recovery_reason = f"{command.command.value} controller reported failure"
    else:
        command.status = BarrierCommandStatusChoices.TIMEOUT
        barrier.status = BarrierStatusChoices.UNKNOWN
        if workflow is not None:
            workflow.state = "RECOVERY_REQUIRED"
            workflow.controller_state = "UNKNOWN"
            workflow.recovery_reason = f"{command.command.value} controller timeout"

    db.commit()
    db.refresh(command)
    return command


@barrier_router.post(
    "/{barrier_id}/sensor-observations",
    response_model=BarrierWorkflowOut,
    dependencies=[Depends(authorize_virtual_sensor)],
)
def record_sensor_observation(barrier_id: int, data: BarrierSensorObservationIn,
                              db: Session = Depends(get_db)):
    """Persist a sequenced virtual-sensor report; no physical controller is called."""
    if data.observed_at.tzinfo is None or data.observed_at.utcoffset() is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "Время показания датчика должно содержать timezone")
    if not close_workflow_enabled():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "Automatic CLOSE выключен до применения миграции")
    barrier = _get_barrier_or_404(db, barrier_id)
    event = db.scalar(select(VehicleEvent).where(VehicleEvent.id == data.event_id).with_for_update())
    if event is None or event.camera.barrier_id != barrier.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Событие не связано с этим шлагбаумом")
    workflow = db.scalar(select(BarrierWorkflow).where(
        BarrierWorkflow.event_id == event.id
    ).with_for_update())
    if workflow is None or workflow.barrier_id != barrier.id:
        raise HTTPException(status.HTTP_409_CONFLICT, "Нет durable workflow для события")
    expected_key = f"sensor:{barrier.id}:{data.source}:{data.sequence}"
    if data.idempotency_key != expected_key:
        raise HTTPException(status.HTTP_409_CONFLICT, "Неверный idempotency key датчика")
    prior = db.scalar(select(BarrierSensorObservation).where(
        BarrierSensorObservation.idempotency_key == data.idempotency_key
    ))
    is_duplicate = prior is not None
    if prior is not None:
        if (prior.event_id != event.id or prior.signal != data.signal or prior.asserted != data.asserted
                or prior.source != data.source or prior.sequence != data.sequence
                or prior.observed_at != data.observed_at):
            raise HTTPException(status.HTTP_409_CONFLICT, "Повторный ключ датчика с другим содержимым")

    if not is_duplicate:
        latest_sequence = db.scalar(select(func.max(BarrierSensorObservation.sequence)).where(
            BarrierSensorObservation.barrier_id == barrier.id,
            BarrierSensorObservation.source == data.source,
        ))
        if latest_sequence is not None and data.sequence <= latest_sequence:
            raise HTTPException(status.HTTP_409_CONFLICT, "Устаревший sequence датчика")
    opened = db.scalar(select(BarrierCommand).where(
        BarrierCommand.event_id == event.id,
        BarrierCommand.command == BarrierCommandTypeChoices.OPEN,
        BarrierCommand.status == BarrierCommandStatusChoices.ACKNOWLEDGED,
    ).order_by(BarrierCommand.id.desc()))
    now = datetime.now(timezone.utc)
    if (opened is None or data.observed_at < (opened.acknowledged_at or opened.created_at)
            or data.observed_at > now + timedelta(seconds=2)
            or (data.signal == "ZONE_CLEAR" and workflow.passage_confirmed_at is not None
                and data.observed_at < workflow.passage_confirmed_at)):
        raise HTTPException(status.HTTP_409_CONFLICT, "Показание не относится к подтверждённому открытому проезду")

    if not is_duplicate:
        observation = BarrierSensorObservation(
            workflow_id=workflow.id, event_id=event.id, barrier_id=barrier.id,
            signal=data.signal, asserted=data.asserted, source=data.source,
            sequence=data.sequence, idempotency_key=data.idempotency_key,
            observed_at=data.observed_at,
        )
        db.add(observation)
        db.flush()

    if data.signal == "PASSAGE_COMPLETED" and data.asserted:
        from parking.api.vihicleEvent import confirm_passage
        from parking.database.schema import PassageConfirm
        confirm_passage(PassageConfirm(
            event_id=event.id, idempotency_key=f"passage:event:{event.id}",
            passage_source="virtual_sensor", passage_confirmed_at=data.observed_at,
            passage_completed=True,
        ), db)
        workflow = db.scalar(select(BarrierWorkflow).where(
            BarrierWorkflow.event_id == event.id
        ).with_for_update())
    elif data.signal == "OBSTACLE" and data.asserted:
        machine = BarrierStateMachine(
            workflow=WorkflowState(workflow.state),
            controller=ControllerState(workflow.controller_state),
            passage_at=workflow.passage_confirmed_at,
            zone_clear_at=workflow.zone_clear_at,
            obstacle_at=workflow.obstacle_detected_at,
        )
        reopen = machine.obstacle(data.observed_at, True)
        workflow.obstacle_detected_at = data.observed_at
        if reopen == "REOPEN":
            barrier.status = BarrierStatusChoices.UNKNOWN
            closing = db.scalar(select(BarrierCommand).where(
                BarrierCommand.event_id == event.id,
                BarrierCommand.command == BarrierCommandTypeChoices.CLOSE,
                BarrierCommand.status == BarrierCommandStatusChoices.SENT,
            ).order_by(BarrierCommand.id.desc()).with_for_update())
            if closing is not None:
                closing.status = BarrierCommandStatusChoices.FAILED
                closing.acknowledged_at = now
            reopen_count = db.scalar(select(func.count(BarrierCommand.id)).where(
                BarrierCommand.event_id == event.id,
                BarrierCommand.idempotency_key.like(f"auto-reopen:event:{event.id}:%"),
            )) or 0
            db.add(BarrierCommand(
                barrier_id=barrier.id, event_id=event.id,
                session_id=closing.session_id if closing else None,
                command=BarrierCommandTypeChoices.OPEN,
                idempotency_key=f"auto-reopen:event:{event.id}:{reopen_count + 1}",
                status=BarrierCommandStatusChoices.PENDING,
            ))
            workflow.state = "RECOVERY_REQUIRED"
            workflow.controller_state = "OPENING"
            workflow.recovery_reason = "Препятствие при закрытии; запрошено безопасное повторное открытие"
        else:
            workflow.controller_state = "BLOCKED"
    elif data.signal == "OBSTACLE" and not data.asserted:
        workflow.obstacle_detected_at = None
        if (workflow.controller_state == "BLOCKED"
                and workflow.passage_confirmed_at is not None):
            workflow.controller_state = "PASSAGE_CONFIRMED"
            workflow.state = "PASSAGE_CONFIRMED"
    elif data.signal == "ZONE_CLEAR":
        machine = BarrierStateMachine(
            workflow=WorkflowState(workflow.state),
            controller=ControllerState(workflow.controller_state),
            passage_at=workflow.passage_confirmed_at,
            zone_clear_at=workflow.zone_clear_at,
            obstacle_at=workflow.obstacle_detected_at,
        )
        machine.zone_clear(data.observed_at, data.asserted)
        workflow.zone_clear_at = data.observed_at if data.asserted else None
        workflow.zone_clear_source = data.source if data.asserted else None

    if (workflow.passage_confirmed_at is not None
            and workflow.controller_state == "PASSAGE_CONFIRMED"):
        active_close = db.scalar(select(BarrierCommand).where(
            BarrierCommand.event_id == event.id,
            BarrierCommand.command == BarrierCommandTypeChoices.CLOSE,
            BarrierCommand.status.in_((BarrierCommandStatusChoices.PENDING,
                                       BarrierCommandStatusChoices.SENT,
                                       BarrierCommandStatusChoices.ACKNOWLEDGED)),
        ).order_by(BarrierCommand.id.desc()))
        if active_close is not None:
            db.commit()
            return _workflow_out(db, workflow, active_close.id)
        try:
            close = create_close_command(
                db, barrier, f"auto-close:event:{event.id}:attempt:{workflow.close_attempt + 1}",
                event.id, workflow_close_session_id(db, event.id),
            )
        except HTTPException as error:
            if error.status_code != status.HTTP_409_CONFLICT:
                raise
            db.commit()
            db.refresh(workflow)
            return _workflow_out(db, workflow)
        db.commit()
        return _workflow_out(db, workflow, close.id)

    db.commit()
    db.refresh(workflow)
    return _workflow_out(db, workflow)


def workflow_close_session_id(db: Session, event_id: int) -> Optional[int]:
    event = db.get(VehicleEvent, event_id)
    if event is None:
        return None
    session = event.entry_session or event.exit_session
    return session.id if session else None


def _workflow_out(db: Session, workflow: BarrierWorkflow, close_id: Optional[int] = None):
    if close_id is None:
        command = db.scalar(select(BarrierCommand).where(
            BarrierCommand.event_id == workflow.event_id,
            BarrierCommand.command == BarrierCommandTypeChoices.CLOSE,
        ).order_by(BarrierCommand.id.desc()))
        close_id = command.id if command else None
    return BarrierWorkflowOut(
        event_id=workflow.event_id, barrier_id=workflow.barrier_id,
        state=workflow.state, controller_state=workflow.controller_state,
        close_command_id=close_id, recovery_reason=workflow.recovery_reason,
    )
