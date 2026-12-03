from decimal import Decimal
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session
from parking.api.auth import authorize_operator_origin
from parking.database.db import get_db
from parking.database.models import (Barrier, BarrierCommand, BarrierCommandStatusChoices,
                                     BarrierCommandTypeChoices, DirectionChoices,
                                     ParkingSession, ParkingSessionStatusChoices, VehicleEvent,
                                     VehicleEventStatusChoices)
from parking.database.schema import BarrierCommandOut
from parking.anpr.plate_parser import parse_plate

barrier_command_router = APIRouter(prefix="/barrier-commands", tags=["Barrier commands"])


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
        or event.confidence < Decimal("0.90")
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
    return command



def create_close_command(db: Session, barrier: Barrier, idempotency_key: str,
                         event_id: int, session_id: Optional[int] = None) -> BarrierCommand:
    raise HTTPException(
        status.HTTP_410_GONE,
        "CLOSE выполняется контроллером шлагбаума и не создаётся backend",
    )




@barrier_command_router.get("/", response_model=List[BarrierCommandOut],
                            dependencies=[Depends(authorize_operator_origin)])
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


@barrier_command_router.get("/{command_id}", response_model=BarrierCommandOut,
                            dependencies=[Depends(authorize_operator_origin)])
def get_command(command_id: int, db: Session = Depends(get_db)):
    command = db.get(BarrierCommand, command_id)
    if not command:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Команда не найдена")
    return command
