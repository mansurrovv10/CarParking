"""Operator endpoints for the explicitly simulated barrier workflow."""

import io
import logging
import os
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import select
from sqlalchemy.orm import Session

from parking.anpr.pipeline import classify_recognition, process_image, select_consensus
from parking.anpr.camera_manager import camera_manager
from parking.anpr.plate_parser import normalize_plate, parse_plate
from parking.anpr.recognizer import OcrModelUnavailable
from parking.api.auth import authorize_anpr_or_operator, authorize_operator_origin
from parking.api.vihicleEvent import (confirm_passage, pending_entry_reservations,
                                      recognize_server_result)
from parking.api.barrier import ack_barrier, record_sensor_observation
from parking.api.barrierCommand import close_workflow_enabled
from parking.api.barrier_driver import VirtualBarrierDriver
from parking.database.db import get_db
from parking.database.models import (BarrierCommand, BarrierCommandStatusChoices, Camera,
                                     DirectionChoices, ParkingSession,
                                     ParkingSessionStatusChoices, VehicleEvent,
                                     VehicleEventStatusChoices)
from parking.database.schema import (BarrierAckRequest, BarrierSensorObservationIn,
                                     PassageConfirm, VehicleEventCreate)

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
async def analyze(file: UploadFile = File(...), camera_id: int | None = Form(None),
                  db: Session = Depends(get_db)):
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
    except OcrModelUnavailable as error:
        raise HTTPException(503, str(error)) from error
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
    }

    if len(detected) != 1:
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
    confidence = float(item.get("confidence") or 0)
    yolo_confidence = float(item.get("yolo_confidence") or 0)
    ocr_status = item.get("ocr_status")
    response["result"] = {"plate_raw": item.get("plate_raw") or "", "plate_number": plate or None,
                          "confidence": confidence, "yolo_confidence": yolo_confidence,
                          "ocr_status": ocr_status or "UNVERIFIED", "bbox": item.get("bbox"),
                          "ocr_candidates": item.get("ocr_candidates", [])}
    response["ocr_candidates"] = item.get("ocr_candidates", [])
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
            response["error"] = "EasyOCR inference завершился ошибкой на всех вариантах изображения"
        with _vote_lock:
            _votes[camera.id].clear()
        return response
    if recognition_status == "LOW_CONFIDENCE":
        response["reason"] = "Недостаточная уверенность YOLO / OCR"
        with _vote_lock:
            _votes[camera.id].clear()
        return response

    parsed = parse_plate(plate) if plate else None
    if not parsed or parsed["plate_number"] != plate:
        response["recognition_status"] = "INVALID"
        response["reason"] = "OCR не подтвердил полный номер и регион"
        with _vote_lock:
            _votes[camera.id].clear()
        return response

    zone = camera.zone
    barrier = camera.barrier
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

    with _vote_lock:
        consensus = select_consensus(list(_votes[camera.id]))
    if consensus is None:
        response["reason"] = "Ожидание трёх последовательных одинаковых кадров"
        return response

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
    decision = recognize_server_result(event_data, db, consensus, virtual=True)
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
        response["virtual_barrier"] = "CLOSED"
    return response


class VirtualPassage(BaseModel):
    event_id: int


@router.post("/passage", dependencies=[Depends(authorize_anpr_or_operator)])
def virtual_passage(data: VirtualPassage, db: Session = Depends(get_db)):
    """Simulate passage and clear-zone sensor reports for the virtual driver."""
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
    result = {"event": passage.event.model_dump(mode="json"),
              "session": passage.session.model_dump(mode="json"),
              "already_confirmed": passage.already_confirmed,
              "virtual_barrier": "OPEN", "close_command": None}
    if not close_workflow_enabled():
        result["close_status"] = "disabled: apply reviewed workflow migration and enable AUTO_BARRIER_CLOSE_ENABLED"
        return result
    for sequence, (signal, observed_at) in enumerate((
            ("PASSAGE_COMPLETED", at),
            ("ZONE_CLEAR", datetime.now(timezone.utc))), start=1):
        workflow_result = record_sensor_observation(barrier_id, BarrierSensorObservationIn(
            event_id=event.id, signal=signal, asserted=True,
            source=f"virtual-ui:{event.id}", sequence=sequence,
            idempotency_key=f"sensor:{barrier_id}:virtual-ui:{event.id}:{sequence}",
            observed_at=observed_at,
        ), db)
    if workflow_result.close_command_id:
        close = db.get(BarrierCommand, workflow_result.close_command_id)
        if close.status == BarrierCommandStatusChoices.PENDING:
            virtual_driver.execute(close.command.value.upper(), close.idempotency_key)
            close.status = BarrierCommandStatusChoices.SENT
            db.commit()
        acknowledged = ack_barrier(barrier_id, BarrierAckRequest(
            idempotency_key=close.idempotency_key, result="acknowledged"), db)
        result["close_command"] = {"id": close.id, "status": acknowledged.status.value}
        result["virtual_barrier"] = (
            "CLOSED" if acknowledged.status == BarrierCommandStatusChoices.ACKNOWLEDGED
            else "UNKNOWN"
        )
    else:
        result["close_status"] = workflow_result.state
    return result
