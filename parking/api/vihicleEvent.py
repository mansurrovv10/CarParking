
import os
import re
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import List, Literal, Optional

from dotenv import load_dotenv
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import distinct, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from parking.api.barrierCommand import create_open_command
from parking.api.auth import (authorize_anpr_or_operator,
                              authorize_virtual_sensor)
from parking.api.parkingSession import as_utc, calc_duration_seconds, session_with_duration
from parking.api.parkingZone import zone_occupancy
from parking.anpr.pipeline import classify_recognition
from parking.anpr.plate_parser import parse_plate
from parking.database.db import get_db
from parking.database.models import (
    BarrierCommand, BarrierCommandStatusChoices, BarrierCommandTypeChoices,
    BarrierWorkflow, Camera, DirectionChoices, ParkingSession,
    ParkingSessionStatusChoices, ParkingZone, VehicleEvent,
    VehicleEventStatusChoices
)
from parking.database.schema import (
    BarrierCommandOut, PassageConfirm, PassageResult, RecognizeResult,
    VehicleEventCreate, VehicleEventJournalOut, VehicleEventOut
)


load_dotenv(Path(__file__).resolve().parents[1] / ".env")

event_router = APIRouter(prefix="/events", tags=["Vehicle events"])
passage_router = APIRouter(prefix="/passages", tags=["Passages"])

CONFIDENCE_THRESHOLD = Decimal("0.80")
OBSERVATION_DEDUP_SECONDS = 2


# ==================================================
# HELPERS
# ==================================================

def normalize_plate(plate: Optional[str]) -> Optional[str]:
    if not plate:
        return None

    return re.sub(r"[^0-9A-ZА-Я]", "", plate.upper()) or None


def find_active_session(db: Session, plate: str, lock: bool = False) -> Optional[ParkingSession]:
    stmt = select(ParkingSession).where(
        ParkingSession.plate_number == plate,
        ParkingSession.status == ParkingSessionStatusChoices.ACTIVE
    )

    if lock:
        stmt = stmt.with_for_update()

    return db.scalar(stmt)


def verified_server_plate(result: Optional[dict]) -> tuple[Optional[str], Optional[Decimal]]:
    """Accept only the complete, threshold-passing result from server ANPR."""
    if not result or classify_recognition([result]) != "VALID":
        return None, None

    plate = normalize_plate(result.get("plate_number"))
    parsed = parse_plate(plate) if plate else None
    if not parsed or parsed["plate_number"] != plate:
        return None, None

    try:
        confidence = Decimal(str(result["confidence"]))
    except (KeyError, TypeError, ValueError):
        return None, None
    if not confidence.is_finite() or confidence < CONFIDENCE_THRESHOLD:
        return None, None
    return plate, confidence


def lock_zone(db: Session, zone_id: int) -> Optional[ParkingZone]:
    return db.scalar(
        select(ParkingZone).where(ParkingZone.id == zone_id).with_for_update()
    )


def lock_plate(db: Session, plate: str) -> None:
    """Serialize one plate across zones using a transaction-scoped PG lock."""
    db.execute(select(func.pg_advisory_xact_lock(func.hashtext(plate))))


def pending_entry_reservations(db: Session, zone_id: int) -> int:
    """Count durable OPEN intents that have not yet become occupied sessions.

    Zone-row locking serializes admission across backend workers. OPEN intents
    in PENDING/SENT/ACKNOWLEDGED state reserve a place until passage or controller
    failure/timeout is persisted.
    """
    from parking.api.barrierCommand import close_workflow_enabled
    stmt = (
        select(func.count(distinct(VehicleEvent.id)))
        .select_from(VehicleEvent)
        .join(Camera, VehicleEvent.camera_id == Camera.id)
        .join(BarrierCommand, BarrierCommand.event_id == VehicleEvent.id)
        .where(
            Camera.zone_id == zone_id,
            Camera.direction == DirectionChoices.ENTRY,
            VehicleEvent.processing_status == VehicleEventStatusChoices.RECOGNIZED,
            VehicleEvent.passage_confirmed_at.is_(None),
            BarrierCommand.command == BarrierCommandTypeChoices.OPEN,
        )
    )
    if close_workflow_enabled():
        stmt = stmt.outerjoin(BarrierWorkflow, BarrierWorkflow.event_id == VehicleEvent.id).where(
            BarrierCommand.command == BarrierCommandTypeChoices.OPEN,
            or_(BarrierWorkflow.id.is_(None), BarrierWorkflow.state != "COMPLETED"),
        )
    else:
        stmt = stmt.where(
            BarrierCommand.command == BarrierCommandTypeChoices.OPEN,
            # Failure/timeout is not proof the vehicle stayed outside or the
            # barrier is closed. Keep the place reserved until reconciliation.
        )
    return int(db.scalar(stmt) or 0)


def _pending_open_event(
    db: Session,
    plate: str,
    zone_id: int,
    direction: DirectionChoices,
    session_id: Optional[int] = None,
) -> Optional[VehicleEvent]:
    conditions = [
            VehicleEvent.plate_number == plate,
            VehicleEvent.processing_status == VehicleEventStatusChoices.RECOGNIZED,
            VehicleEvent.passage_confirmed_at.is_(None),
            Camera.direction == direction,
            BarrierCommand.command == BarrierCommandTypeChoices.OPEN,
            BarrierCommand.status.in_(
                (BarrierCommandStatusChoices.PENDING, BarrierCommandStatusChoices.SENT,
                 BarrierCommandStatusChoices.ACKNOWLEDGED)
            ),
        ]
    # Entry reservations are plate-wide, so one vehicle cannot be admitted
    # simultaneously through two entry zones. EXIT is bound to its session zone.
    if direction == DirectionChoices.EXIT:
        conditions.append(Camera.zone_id == zone_id)
    stmt = (
        select(VehicleEvent)
        .join(Camera, VehicleEvent.camera_id == Camera.id)
        .join(BarrierCommand, BarrierCommand.event_id == VehicleEvent.id)
        .where(*conditions)
        .order_by(VehicleEvent.id.desc())
        .limit(1)
    )
    if session_id is not None:
        stmt = stmt.where(BarrierCommand.session_id == session_id)
    return db.scalar(stmt)


def _recent_observation(
    db: Session, camera_id: int, plate: str, detected_at: datetime
) -> Optional[VehicleEvent]:
    cutoff = as_utc(detected_at) - timedelta(seconds=OBSERVATION_DEDUP_SECONDS)
    stmt = (
        select(VehicleEvent)
        .where(
            VehicleEvent.camera_id == camera_id,
            VehicleEvent.plate_number == plate,
            VehicleEvent.detected_at >= cutoff,
        )
        .order_by(VehicleEvent.detected_at.desc(), VehicleEvent.id.desc())
        .limit(1)
    )
    return db.scalar(stmt)


def _command_for_event(db: Session, event_id: int) -> Optional[BarrierCommand]:
    stmt = select(BarrierCommand).where(BarrierCommand.event_id == event_id)
    return db.scalar(stmt.order_by(BarrierCommand.id.desc()))


def _duplicate_result(db: Session, event: VehicleEvent) -> RecognizeResult:
    command = _command_for_event(db, event.id)

    return RecognizeResult(
        event=VehicleEventOut.model_validate(event),
        direction=event.camera.direction,
        decision="duplicate",
        reason="Повторное распознавание связано с уже существующим событием",
        barrier_command=BarrierCommandOut.model_validate(command) if command else None
    )


# ==================================================
# ANPR RECOGNITION + BARRIER
# ==================================================

@event_router.post(
    "/recognize",
    response_model=RecognizeResult,
    dependencies=[Depends(authorize_anpr_or_operator)]
)
def recognize(data: VehicleEventCreate, db: Session = Depends(get_db)):
    """Ingest an untrusted client observation for operator review only."""
    return _process_vehicle_event(data, db, server_result=None)


def recognize_server_result(
    data: VehicleEventCreate, db: Session, server_result: dict, *, virtual: bool = False
) -> RecognizeResult:
    """Internal entry point used only after this backend ran YOLO and OCR."""
    return _process_vehicle_event(data, db, server_result=server_result, virtual=virtual)


def _process_vehicle_event(
    data: VehicleEventCreate, db: Session, server_result: Optional[dict], virtual: bool = False
) -> RecognizeResult:
    if data.detected_at.tzinfo is None or data.detected_at.utcoffset() is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "Время распознавания должно содержать timezone")
    existing = db.scalar(
        select(VehicleEvent).where(VehicleEvent.event_key == data.event_key)
    )

    if existing:
        return _duplicate_result(db, existing)

    camera = db.get(Camera, data.camera_id)

    if not camera:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Камера не найдена")

    if not camera.is_active:
        raise HTTPException(status.HTTP_409_CONFLICT, "Камера отключена")

    camera.last_seen_at = data.detected_at
    trusted_plate, trusted_confidence = verified_server_plate(server_result)
    # Client-supplied scores and canonicalized strings remain review data; they
    # are never persisted as verified confidence or used for admission.
    candidate_plate = normalize_plate(data.plate_number or data.plate_raw)
    plate = trusted_plate if trusted_plate else candidate_plate
    confidence = trusted_confidence if trusted_plate else None

    zone = lock_zone(db, camera.zone_id)
    if zone is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Парковочная зона не найдена")

    trusted = trusted_plate is not None
    direction = camera.direction
    barrier = camera.barrier
    if trusted:
        if not barrier or not barrier.is_active:
            trusted = False
        elif (
            barrier.zone_id != zone.id
            or barrier.direction != direction
        ):
            trusted = False

    auto_barrier = virtual or os.getenv("ANPR_AUTO_BARRIER_ENABLED", "0") == "1"
    if trusted and auto_barrier:
        lock_plate(db, plate)
        if direction == DirectionChoices.ENTRY:
            active = find_active_session(db, plate, lock=True)
            if active is not None:
                prior_entry = active.entry_event or db.get(VehicleEvent, active.entry_event_id)
                if prior_entry is not None:
                    db.commit()
                    return _duplicate_result(db, prior_entry)
        pending_session = None
        if direction == DirectionChoices.ENTRY:
            pending = _pending_open_event(
                db, plate, zone.id, DirectionChoices.ENTRY
            )
        else:
            pending_session = find_active_session(db, plate, lock=True)
            pending = (
                _pending_open_event(
                    db,
                    plate,
                    zone.id,
                    DirectionChoices.EXIT,
                    pending_session.id,
                )
                if pending_session is not None
                else None
            )
        if pending is not None:
            db.commit()
            return _duplicate_result(db, pending)
        recent = _recent_observation(db, camera.id, plate, data.detected_at)
        if recent is not None:
            db.commit()
            return _duplicate_result(db, recent)

    event = VehicleEvent(
        **data.model_dump(exclude={"plate_number", "confidence"}),
        plate_number=plate,
        confidence=confidence,
        processing_status=(
            VehicleEventStatusChoices.RECOGNIZED
            if trusted
            else VehicleEventStatusChoices.NEEDS_REVIEW
        ),
    )
    if trusted and server_result:
        event.plate_raw = (server_result.get("plate_raw") or "")[:30] or None

    db.add(event)
    db.flush()

    decision = "needs_review"
    reason = "OCR не подтверждён серверным ANPR workflow"
    session: Optional[ParkingSession] = None

    command = None
    if trusted:
        reason = None
        if not zone.is_active:
            decision, reason = "deny", "Парковочная зона отключена"
        elif not auto_barrier:
            decision, reason = "deny", "Автоматическое открытие шлагбаума отключено"
            event.processing_status = VehicleEventStatusChoices.NEEDS_REVIEW
        elif direction == DirectionChoices.ENTRY:
            session = find_active_session(db, plate, lock=True)
            if session:
                decision, reason = "deny_entry", "У автомобиля уже есть активная сессия"
            elif zone.occupied_count < 0 or zone.occupied_count > zone.capacity:
                decision, reason = "deny_entry", "Несогласованный счётчик занятости зоны"
            else:
                reservations = pending_entry_reservations(db, zone.id)
                if zone.occupied_count + reservations >= zone.capacity:
                    decision, reason = "deny_entry", "Нет свободного места с учётом ожидающих въездов"
                else:
                    decision = "allow_entry"
        else:
            session = find_active_session(db, plate, lock=True)
            if session is None or session.zone_id != zone.id:
                session = None
                decision, reason = "needs_review", "Активная сессия не найдена; нужна проверка оператора"
                event.processing_status = VehicleEventStatusChoices.NEEDS_REVIEW
            elif _pending_open_event(
                db, plate, zone.id, DirectionChoices.EXIT, session.id
            ) is not None:
                decision, reason = "needs_review", "Для сессии уже ожидается подтверждение выезда"
            else:
                decision = "allow_exit"

        if decision in {"allow_entry", "allow_exit"}:
            command = create_open_command(
                db,
                barrier,
                idempotency_key=f"auto-open:event:{event.id}",
                event_id=event.id,
                session_id=session.id if direction == DirectionChoices.EXIT and session else None,
            )
        elif decision == "deny" and reason == "Парковочная зона отключена":
            event.processing_status = VehicleEventStatusChoices.NEEDS_REVIEW

    try:
        db.commit()

    except IntegrityError:
        db.rollback()

        existing = db.scalar(
            select(VehicleEvent).where(VehicleEvent.event_key == data.event_key)
        )

        if existing:
            return _duplicate_result(db, existing)

        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Конфликт данных при сохранении события"
        )

    db.refresh(event)

    if command:
        db.refresh(command)

    return RecognizeResult(
        event=VehicleEventOut.model_validate(event),
        direction=direction,
        decision=decision,
        reason=reason,
        barrier_command=BarrierCommandOut.model_validate(command) if command else None,
        session_id=session.id if session else None,
        duration_seconds=calc_duration_seconds(session.entry_at, event.detected_at) if session else None
    )


# ==================================================
# VEHICLE EVENTS LIST
# ==================================================

@event_router.get("/", response_model=List[VehicleEventJournalOut])
def list_events(
    event_status: Optional[VehicleEventStatusChoices] = Query(None, alias="status"),
    camera_id: Optional[int] = None,
    direction: Optional[DirectionChoices] = None,
    plate_number: Optional[str] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db)
):
    stmt = select(VehicleEvent, Camera.direction).join(Camera, VehicleEvent.camera_id == Camera.id)

    if event_status is not None:
        stmt = stmt.where(VehicleEvent.processing_status == event_status)

    if camera_id is not None:
        stmt = stmt.where(VehicleEvent.camera_id == camera_id)

    if direction is not None:
        stmt = stmt.where(Camera.direction == direction)

    if plate_number:
        stmt = stmt.where(VehicleEvent.plate_number == normalize_plate(plate_number))

    if date_from:
        stmt = stmt.where(VehicleEvent.detected_at >= date_from)

    if date_to:
        stmt = stmt.where(VehicleEvent.detected_at <= date_to)

    stmt = stmt.order_by(VehicleEvent.detected_at.desc()).limit(limit).offset(offset)

    return [
        VehicleEventJournalOut(
            **VehicleEventOut.model_validate(event).model_dump(),
            direction=direction
        )
        for event, direction in db.execute(stmt).all()
    ]


# ==================================================
# GET VEHICLE EVENT
# ==================================================

@event_router.get("/{event_id}", response_model=VehicleEventJournalOut)
def get_event(event_id: int, db: Session = Depends(get_db)):
    event = db.get(VehicleEvent, event_id)

    if not event:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Событие не найдено")

    return VehicleEventJournalOut(
        **VehicleEventOut.model_validate(event).model_dump(),
        direction=event.camera.direction
    )


# ==================================================
# MANUAL REVIEW
# ==================================================

class EventReview(BaseModel):
    action: Literal["approve", "reject"]
    plate_number: Optional[str] = None


@event_router.patch(
    "/{event_id}/review",
    response_model=VehicleEventOut,
    dependencies=[Depends(authorize_anpr_or_operator)],
)
def review_event(event_id: int, data: EventReview, db: Session = Depends(get_db)):
    event = db.scalar(
        select(VehicleEvent).where(VehicleEvent.id == event_id).with_for_update()
    )

    if not event:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Событие не найдено")

    if event.processing_status != VehicleEventStatusChoices.NEEDS_REVIEW:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Событие не ожидает ручной проверки"
        )

    if data.action == "reject":
        event.processing_status = VehicleEventStatusChoices.REJECTED

    else:
        plate = normalize_plate(data.plate_number) or event.plate_number

        if not plate:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Укажите номер для подтверждения"
            )

        parsed = parse_plate(plate)
        if parsed is None or parsed["plate_number"] != plate:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Операторское подтверждение должно содержать полный номер KG",
            )

        event.plate_number = plate
        # Review confirms the text, but does not manufacture an OCR confidence
        # or issue an OPEN command. The normal admission checks still apply.
        event.processing_status = VehicleEventStatusChoices.RECOGNIZED

    db.commit()
    db.refresh(event)

    return event


# ==================================================
# PARKING PASSAGE CONFIRMATION
# ==================================================

@passage_router.post(
    "/confirm",
    response_model=PassageResult,
    dependencies=[Depends(authorize_virtual_sensor)],
)
def confirm_passage(data: PassageConfirm, db: Session = Depends(get_db)):
    if data.passage_source != "virtual_sensor":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Подтверждение принимает только virtual_sensor")
    if not data.passage_completed:
        raise HTTPException(status.HTTP_409_CONFLICT, "Полный проезд датчиком не подтверждён")
    if (data.passage_confirmed_at.tzinfo is None
            or data.passage_confirmed_at.utcoffset() is None):
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "Время подтверждения проезда должно содержать timezone")

    event = db.scalar(
        select(VehicleEvent)
        .where(VehicleEvent.id == data.event_id)
        .with_for_update()
    )

    if not event:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Событие не найдено")

    if data.idempotency_key != f"passage:event:{event.id}":
        raise HTTPException(status.HTTP_409_CONFLICT, "Неверный idempotency key подтверждения")

    if event.passage_confirmed_at is not None:
        session = event.entry_session or event.exit_session

        if session is None:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Проезд подтверждён, но парковочная сессия не найдена"
            )

        return PassageResult(
            event=VehicleEventOut.model_validate(event),
            session=session_with_duration(session),
            occupancy=zone_occupancy(session.zone),
            already_confirmed=True
        )

    if event.processing_status != VehicleEventStatusChoices.RECOGNIZED:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Нельзя подтвердить проезд: статус '{event.processing_status.value}'"
        )

    if not event.plate_number:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "У события нет номера автомобиля"
        )

    if as_utc(data.passage_confirmed_at) < as_utc(event.detected_at):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Время подтверждения проезда раньше события распознавания",
        )
    if as_utc(data.passage_confirmed_at) > datetime.now().astimezone() + timedelta(seconds=30):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Время подтверждения проезда находится в будущем",
        )

    camera = event.camera

    barrier = camera.barrier
    if (
        barrier is None
        or not barrier.is_active
        or barrier.id != camera.barrier_id
        or barrier.zone_id != camera.zone_id
        or barrier.direction != camera.direction
    ):
        raise HTTPException(status.HTTP_409_CONFLICT, "Событие не связано с активным барьером своего направления")

    open_command = db.scalar(
        select(BarrierCommand)
        .where(
            BarrierCommand.event_id == event.id,
            BarrierCommand.barrier_id == barrier.id,
            BarrierCommand.command == BarrierCommandTypeChoices.OPEN,
        )
        .with_for_update()
    )
    if (
        open_command is None
        or open_command.status != BarrierCommandStatusChoices.ACKNOWLEDGED
    ):
        raise HTTPException(status.HTTP_409_CONFLICT, "Нет активной OPEN-команды для этого проезда")

    zone = db.scalar(
        select(ParkingZone)
        .where(ParkingZone.id == camera.zone_id)
        .with_for_update()
    )
    if zone is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Парковочная зона не найдена")

    lock_plate(db, event.plate_number)

    if camera.direction == DirectionChoices.ENTRY:
        if zone.occupied_count < 0 or zone.occupied_count >= zone.capacity:
            raise HTTPException(status.HTTP_409_CONFLICT, "Нет согласованного свободного места")

        if find_active_session(db, event.plate_number, lock=True):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "У автомобиля уже есть активная парковочная сессия"
            )

        session = ParkingSession(
            plate_number=event.plate_number,
            zone_id=zone.id,
            entry_event_id=event.id,
            entry_event=event,
            entry_at=data.passage_confirmed_at,
            status=ParkingSessionStatusChoices.ACTIVE
        )

        db.add(session)
        db.flush()
        event.entry_session = session
        zone.occupied_count += 1

    else:
        session = find_active_session(db, event.plate_number, lock=True)

        if session is None or session.zone_id != zone.id:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Активная парковочная сессия не найдена"
            )

        if as_utc(data.passage_confirmed_at) < as_utc(session.entry_at):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Время выезда раньше времени въезда"
            )

        if open_command.session_id != session.id:
            raise HTTPException(status.HTTP_409_CONFLICT, "OPEN-команда относится к другой сессии")

        if zone.occupied_count <= 0:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Счётчик зоны рассогласован: нельзя уменьшить occupied_count ниже нуля",
            )

        session.status = ParkingSessionStatusChoices.CLOSED
        session.exit_at = data.passage_confirmed_at
        session.exit_event_id = event.id
        session.exit_event = event
        event.exit_session = session
        zone.occupied_count -= 1

    event.passage_confirmed_at = data.passage_confirmed_at
    event.passage_source = data.passage_source

    # Keep parking accounting and durable barrier progression in the same DB
    # transaction. The flag is opt-in until the accompanying Alembic revision
    # has been reviewed and applied to the target database.
    from parking.api.barrierCommand import close_workflow_enabled
    if close_workflow_enabled():
        from parking.api.barrier_state_machine import (BarrierStateMachine, ControllerState,
                                                       WorkflowState)
        workflow = db.scalar(select(BarrierWorkflow).where(
            BarrierWorkflow.event_id == event.id
        ).with_for_update())
        if workflow is None or workflow.barrier_id != barrier.id:
            raise HTTPException(status.HTTP_409_CONFLICT,
                                "Нет durable workflow для подтверждения проезда")
        machine = BarrierStateMachine(
            workflow=WorkflowState(workflow.state),
            controller=ControllerState(workflow.controller_state),
            passage_at=workflow.passage_confirmed_at,
            zone_clear_at=workflow.zone_clear_at,
            obstacle_at=workflow.obstacle_detected_at,
        )
        try:
            machine.passage_completed(data.passage_confirmed_at)
        except ValueError as error:
            raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from error
        workflow.passage_confirmed_at = data.passage_confirmed_at
        workflow.passage_source = data.passage_source
        workflow.state = machine.workflow.value
        workflow.controller_state = machine.controller.value

    db.execute(
        update(BarrierCommand)
        .where(
            BarrierCommand.event_id == event.id,
            BarrierCommand.session_id.is_(None)
        )
        .values(session_id=session.id)
    )
    open_command.session_id = session.id

    try:
        db.commit()

    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Конфликт данных при подтверждении проезда"
        )

    db.refresh(session)
    db.refresh(event)
    db.refresh(zone)

    return PassageResult(
        event=VehicleEventOut.model_validate(event),
        session=session_with_duration(session),
        occupancy=zone_occupancy(zone)
    )


