"""Operator endpoints for the explicitly simulated barrier workflow."""

import io
import ipaddress
import logging
import os
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from parking.anpr.pipeline import classify_recognition, process_image, select_consensus
from parking.anpr.camera_manager import camera_manager
from parking.anpr.plate_parser import normalize_plate, parse_plate
from parking.api.auth import authorize_anpr_or_operator, authorize_operator_origin
from parking.api.vihicleEvent import (confirm_passage, pending_entry_reservations,
                                      recognize_server_result)
from parking.api.barrier import ack_barrier
from parking.api.barrier_driver import VirtualBarrierDriver
from parking.database.db import get_db
from parking.database.models import (BarrierCommand, BarrierCommandStatusChoices, Camera,
                                     DirectionChoices, ParkingSession,
                                     ParkingSessionStatusChoices, VehicleEvent,
                                     VehicleEventStatusChoices)
from parking.database.schema import BarrierAckRequest, PassageConfirm, VehicleEventCreate

router = APIRouter(prefix="/virtual", tags=["Virtual barrier"])
logger = logging.getLogger(__name__)
_vote_lock = threading.Lock()
_votes: dict[int, deque] = defaultdict(lambda: deque(maxlen=5))
_last_open: dict[int, tuple[str, float]] = {}
virtual_driver = VirtualBarrierDriver()


def _reset_camera_votes(camera_id: int) -> None:
    with _vote_lock:
        _votes[camera_id].clear()
    _last_open.pop(camera_id, None)


camera_manager.on_disconnect = _reset_camera_votes


def get_camera(db: Session, camera_id: int | None = None) -> Camera:
    configured_id = camera_id or os.getenv("ANPR_BARRIER_CAMERA_ID", "")
    if isinstance(configured_id, str) and not configured_id.isdecimal():
        raise HTTPException(503, "Укажите camera_id или настройте ANPR_BARRIER_CAMERA_ID")
    camera = db.get(Camera, int(configured_id)) if configured_id else None
    if camera_id is None and not configured_id:
        raise HTTPException(503, "Укажите camera_id или настройте ANPR_BARRIER_CAMERA_ID")
    if camera is None:
        raise HTTPException(404, "Камера с таким ID отсутствует в БД")
    if not camera.is_active:
        raise HTTPException(409, "Камера отключена")
    return camera


def _require_local_test_photo_mode(request: Request, db: Session) -> None:
    """Restrict single-photo admission bypass to an authenticated local test DB."""
    if os.getenv("ANPR_TEST_PHOTO_MODE_ENABLED", "0") != "1":
        raise HTTPException(403, "Однофотный тестовый режим отключён")
    try:
        remote = ipaddress.ip_address(request.client.host) if request.client else None
    except ValueError:
        remote = None
    if remote is None or not remote.is_loopback:
        raise HTTPException(403, "Тестовый режим доступен только с localhost")
    authorize_operator_origin(request)

    try:
        bind = db.get_bind()
        database = bind.url.database or ""
        if bind.dialect.name == "postgresql":
            host = bind.url.host or ""
            try:
                local_host = host.lower() == "localhost" or ipaddress.ip_address(host).is_loopback
            except ValueError:
                local_host = False
            is_test_database = local_host and "test" in database.lower()
        else:
            is_test_database = False
    except Exception:
        is_test_database = False
    if not is_test_database:
        raise HTTPException(403, "Тестовый режим требует локальную тестовую БД")


def context_data(db: Session, camera: Camera) -> dict:
    zone = camera.zone
    barrier = camera.barrier
    recent = db.scalars(select(VehicleEvent).where(VehicleEvent.camera_id == camera.id)
                        .order_by(VehicleEvent.detected_at.desc()).limit(7)).all()
    return {
        "camera": {"id": camera.id, "name": camera.name, "code": camera.code,
                   "direction": camera.direction.value},
        "zone": {"id": zone.id, "name": zone.parking_name, "capacity": zone.capacity,
                 "occupied": zone.occupied_count, "free": max(0, zone.capacity - zone.occupied_count),
                 "active": zone.is_active},
        "barrier": {"id": barrier.id, "code": barrier.code, "active": barrier.is_active}
        if barrier else None,
        "events": [{"id": item.id, "plate": item.plate_number or item.plate_raw or "—",
                    "status": item.processing_status.value,
                    "at": item.detected_at.isoformat()} for item in recent],
    }


@router.get("/", include_in_schema=False, dependencies=[Depends(authorize_operator_origin)])
def page():
    return FileResponse(Path(__file__).resolve().parents[1] / "static" / "operator.html")


@router.get("/context", dependencies=[Depends(authorize_anpr_or_operator)])
def context(camera_id: int | None = None, db: Session = Depends(get_db)):
    return context_data(db, get_camera(db, camera_id))


@router.get("/cameras", dependencies=[Depends(authorize_anpr_or_operator)])
def cameras(db: Session = Depends(get_db)):
    rows = db.scalars(select(Camera).where(Camera.is_active.is_(True)).order_by(Camera.id)).all()
    return [{"id": row.id, "name": row.name, "direction": row.direction.value}
            for row in rows]


@router.post("/analyze", dependencies=[Depends(authorize_anpr_or_operator)])
async def analyze(request: Request, file: UploadFile = File(...),
                  camera_id: int | None = Form(None), test_photo_mode: bool = Form(False),
                  db: Session = Depends(get_db)):
    if test_photo_mode:
        _require_local_test_photo_mode(request, db)
    camera = get_camera(db, camera_id)
    data = await file.read(12 * 1024 * 1024 + 1)
    if len(data) > 12 * 1024 * 1024:
        raise HTTPException(413, "Максимальный размер кадра — 12 МБ")

    try:
        with Image.open(io.BytesIO(data)) as source:
            if source.width * source.height > 20_000_000:
                raise HTTPException(413, "Слишком большое разрешение изображения")
            image = ImageOps.exif_transpose(source).convert("RGB")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise HTTPException(400, "Неверное изображение")

    try:
        detected = process_image(image)
    except FileNotFoundError as error:
        logger.exception("Локальные ANPR-веса не найдены")
        raise HTTPException(503, "Локальные веса ANPR/YOLO не найдены") from error
    except Exception as error:
        logger.exception("Ошибка inference при обработке изображения")
        raise HTTPException(503, "Ошибка inference ANPR. Проверьте локальные модели и логи сервера.") from error

    recognition_status = classify_recognition(detected)
    response = {
        "allowed": False,
        "decision": "needs_review",
        "reason": "Номер не обнаружен",
        "recognition_status": recognition_status,
        "plate_visible": bool(detected),
        "result": None,
        "ocr_candidates": [],
        "db": {},
        "detected_count": len(detected),
        "recognition_mode": "TEST_PHOTO" if test_photo_mode else "LIVE",
    }

    if len(detected) != 1:
        if not test_photo_mode:
            with _vote_lock:
                _votes[camera.id].clear()
        if len(detected) > 1:
            response["reason"] = "В кадре несколько номеров — требуется отдельная проверка"
            response["ocr_candidates"] = [
                {
                    "detection": index + 1,
                    "plate_raw": item.get("plate_raw") or "",
                    "candidates": item.get("ocr_candidates", []),
                }
                for index, item in enumerate(detected)
            ]
        return response

    item = detected[0]
    plate = normalize_plate(item.get("plate_number") or "")
    confidence = item.get("confidence")
    yolo_confidence = item.get("yolo_confidence")
    ocr_status = item.get("ocr_status")
    response["result"] = {"plate_raw": item.get("plate_raw") or "", "plate_number": plate or None,
                          "confidence": confidence, "yolo_confidence": yolo_confidence,
                          "ocr_status": ocr_status or "UNVERIFIED", "bbox": item.get("bbox"),
                          "ocr_candidates": item.get("ocr_candidates", [])}
    response["ocr_candidates"] = item.get("ocr_candidates", [])
    if test_photo_mode:
        vote_count = 0
    else:
        with _vote_lock:
            if recognition_status == "VALID":
                _votes[camera.id].append(item)
            else:
                _votes[camera.id].clear()
            vote_count = len(_votes[camera.id])
    response["votes"] = vote_count

    # Don't infer an access decision from raw OCR or regional guesses.
    if recognition_status == "INVALID":
        response["reason"] = "OCR не подтвердил полный номер и регион"
        if ocr_status == "OCR_ERROR":
            response["error"] = "Plate Recognizer недоступен или вернул ошибку"
            response["error_code"] = item.get("error_code")
        if not test_photo_mode:
            with _vote_lock:
                _votes[camera.id].clear()
        return response
    if recognition_status == "LOW_CONFIDENCE":
        response["reason"] = "Недостаточная уверенность YOLO / OCR"
        if not test_photo_mode:
            with _vote_lock:
                _votes[camera.id].clear()
        return response

    parsed = parse_plate(plate) if plate else None
    if not parsed or parsed["plate_number"] != plate:
        response["recognition_status"] = "INVALID"
        response["reason"] = "OCR не подтвердил полный номер и регион"
        if not test_photo_mode:
            with _vote_lock:
                _votes[camera.id].clear()
        return response

    if test_photo_mode:
        consensus = item
    else:
        with _vote_lock:
            consensus = select_consensus(list(_votes[camera.id]))
    if consensus is None:
        response["reason"] = "Ожидание трёх последовательных одинаковых кадров"
        return response

    zone = camera.zone
    barrier = camera.barrier
    try:
        active_session = db.scalar(select(ParkingSession).where(
            ParkingSession.plate_number == plate,
            ParkingSession.status == ParkingSessionStatusChoices.ACTIVE,
        ))
        known_event = db.scalar(select(VehicleEvent.id).where(
            VehicleEvent.plate_number == plate,
            VehicleEvent.processing_status == VehicleEventStatusChoices.RECOGNIZED,
        ).limit(1))
        entry_reservations = (
            pending_entry_reservations(db, zone.id)
            if camera.direction == DirectionChoices.ENTRY
            else 0
        )
    except SQLAlchemyError as error:
        if not test_photo_mode:
            with _vote_lock:
                _votes[camera.id].clear()
        logger.error("Database admission check failed (%s); refusing OPEN",
                     type(error).__name__)
        raise HTTPException(503, "Ошибка PostgreSQL при проверке допуска; OPEN запрещён") from None
    response["db"] = {"plate_in_events": known_event is not None,
                      "active_session": active_session is not None,
                      "zone_free": max(0, zone.capacity - zone.occupied_count - entry_reservations),
                      "entry_reservations": entry_reservations,
                      "direction": camera.direction.value}

    if not zone.is_active:
        response["reason"] = "Парковочная зона отключена"
    elif not barrier or not barrier.is_active:
        response["reason"] = "Нет активного шлагбаума у камеры"
    elif camera.direction == DirectionChoices.ENTRY:
        if active_session:
            response["reason"] = "Автомобиль уже находится на парковке"
        elif zone.occupied_count + entry_reservations >= zone.capacity:
            response["reason"] = "На парковке нет свободных мест"
        else:
            response.update(allowed=True, decision="allow_entry",
                            reason="БД проверена: проезд на въезд разрешён")
    else:
        if not active_session or active_session.zone_id != zone.id:
            response["reason"] = "В БД нет активной парковочной сессии для выезда"
        else:
            response.update(allowed=True, decision="allow_exit",
                            reason="БД проверена: активная сессия найдена, выезд разрешён")

    now_mono = time.monotonic()
    prior = _last_open.get(camera.id)
    if prior and prior[0] == plate and now_mono - prior[1] < float(os.getenv("ANPR_COOLDOWN_SECONDS", "10")):
        response["reason"] = "Повторное открытие заблокировано cooldown"
        return response

    event_data = VehicleEventCreate(
        camera_id=camera.id,
        event_key=f"virtual:{camera.id}:{plate}:{int(time.time())}",
        plate_raw=consensus.get("plate_raw"), plate_number=plate,
        confidence=consensus.get("confidence"), detected_at=datetime.now(timezone.utc),
    )
    try:
        decision = recognize_server_result(event_data, db, consensus, virtual=True)
    except SQLAlchemyError as error:
        if not test_photo_mode:
            with _vote_lock:
                _votes[camera.id].clear()
        logger.error("Database decision failed (%s); refusing OPEN", type(error).__name__)
        raise HTTPException(503, "Ошибка PostgreSQL при создании события; OPEN запрещён") from None
    response.update(allowed=decision.decision in {"allow_entry", "allow_exit"},
                    decision=decision.decision, reason=decision.reason,
                    event=decision.event.model_dump(mode="json"),
                    barrier_command=(decision.barrier_command.model_dump(mode="json")
                                     if decision.barrier_command else None),
                    session_id=decision.session_id)
    if decision.barrier_command:
        # Virtual driver execution is explicit: PENDING -> SENT -> ACKNOWLEDGED.
        command = db.get(BarrierCommand, decision.barrier_command.id)
        if command.status == BarrierCommandStatusChoices.PENDING:
            virtual_driver.execute(command.command.value.upper(), command.idempotency_key)
            command.status = BarrierCommandStatusChoices.SENT
            db.commit()
        acknowledged = ack_barrier(camera.barrier_id, BarrierAckRequest(
            idempotency_key=command.idempotency_key, result="acknowledged"), db)
        response["barrier_command"] = acknowledged.model_dump(mode="json") if hasattr(acknowledged, "model_dump") else {
            "id": command.id, "status": command.status.value, "command": command.command.value
        }
        if acknowledged.status == BarrierCommandStatusChoices.ACKNOWLEDGED:
            _last_open[camera.id] = (plate, now_mono)
            response["virtual_barrier"] = "OPEN"
        else:
            response["allowed"] = False
            response["decision"] = "needs_review"
            response["reason"] = "Виртуальный привод не подтвердил OPEN"
            response["virtual_barrier"] = "UNKNOWN"
    else:
        response["virtual_barrier"] = "UNCHANGED"
    return response


class VirtualPassage(BaseModel):
    event_id: int


@router.post("/passage", dependencies=[Depends(authorize_operator_origin)])
def virtual_passage(data: VirtualPassage, db: Session = Depends(get_db)):
    """Confirm passage and update parking accounting; CLOSE belongs to controller."""
    event = db.get(VehicleEvent, data.event_id)
    if event is None:
        raise HTTPException(404, "Событие не найдено")
    barrier_id = event.camera.barrier_id
    if barrier_id is None:
        raise HTTPException(409, "Камера не связана со шлагбаумом")
    at = datetime.now(timezone.utc)
    passage = confirm_passage(PassageConfirm(
        event_id=event.id, idempotency_key=f"passage:event:{event.id}",
        passage_source="virtual_sensor", passage_confirmed_at=at,
        passage_completed=True,
    ), db)
    return {
        "event": passage.event.model_dump(mode="json"),
        "session": passage.session.model_dump(mode="json"),
        "already_confirmed": passage.already_confirmed,
        "passage_confirmed": True,
        "controller_close": "automatic; not acknowledged by backend",
    }
