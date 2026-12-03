from typing import List, Optional
import time
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from parking.database.db import get_db
from parking.database.models import Barrier, Camera, DirectionChoices, ParkingZone
from parking.database.schema import CameraCreate, CameraOut
from parking.api.auth import authorize_operator_origin
from parking.anpr.camera_manager import camera_manager
import cv2

camera_router = APIRouter(prefix="/cameras", tags=["Cameras"])

@camera_router.post("/", response_model=CameraOut, status_code=status.HTTP_201_CREATED,
                    dependencies=[Depends(authorize_operator_origin)])
def create_camera(data: CameraCreate, db: Session = Depends(get_db)):
    if not db.get(ParkingZone, data.zone_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Зона не найдена")

    if data.barrier_id is not None:
        barrier = db.get(Barrier, data.barrier_id)
        if not barrier:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Шлагбаум не найден")
        if barrier.zone_id != data.zone_id:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Шлагбаум находится в другой зоне")
        if barrier.direction != data.direction:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Направление камеры и шлагбаума не совпадает")

    camera = Camera(**data.model_dump())
    db.add(camera)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Камера с таким code уже существует")
    db.refresh(camera)
    return camera


@camera_router.get("/", response_model=List[CameraOut],
                   dependencies=[Depends(authorize_operator_origin)])
def list_cameras(zone_id: Optional[int] = None, direction: Optional[DirectionChoices] = None,
                 db: Session = Depends(get_db)):
    stmt = select(Camera).order_by(Camera.id)
    if zone_id is not None:
        stmt = stmt.where(Camera.zone_id == zone_id)
    if direction is not None:
        stmt = stmt.where(Camera.direction == direction)
    return db.scalars(stmt).all()


@camera_router.get("/{camera_id}", response_model=CameraOut,
                   dependencies=[Depends(authorize_operator_origin)])
def get_camera(camera_id: int, db: Session = Depends(get_db)):
    camera = db.get(Camera, camera_id)
    if not camera:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Камера не найдена")
    return camera


@camera_router.post("/{camera_id}/start", dependencies=[Depends(authorize_operator_origin)])
def start_camera(camera_id: int, db: Session = Depends(get_db)):
    camera = db.get(Camera, camera_id)
    if camera is None or not camera.is_active:
        raise HTTPException(404, "Активная камера не найдена")
    from parking.api.virtual_barrier import _reset_camera_votes
    _reset_camera_votes(camera_id)
    try:
        source = camera_manager.configured_sources().get(str(camera_id))
    except ValueError as error:
        raise HTTPException(503, str(error)) from error
    if not source:
        raise HTTPException(503, "Для камеры нет источника в CAMERA_SOURCES_JSON")
    camera_manager.start(camera_id, int(source) if source.isdecimal() else source)
    return camera_manager.status(camera_id)


@camera_router.post("/{camera_id}/stop", dependencies=[Depends(authorize_operator_origin)])
def stop_camera(camera_id: int):
    stopped = camera_manager.stop(camera_id)
    return {"camera_id": camera_id, "stopped": stopped, "online": False}


@camera_router.get("/{camera_id}/status", dependencies=[Depends(authorize_operator_origin)])
def camera_status(camera_id: int):
    return camera_manager.status(camera_id)


@camera_router.get("/{camera_id}/frame", dependencies=[Depends(authorize_operator_origin)])
def camera_frame(camera_id: int):
    frame = camera_manager.latest(camera_id)
    if frame is None:
        raise HTTPException(503, "Нет свежего кадра камеры")
    ok, encoded = cv2.imencode(".jpg", frame)
    if not ok:
        raise HTTPException(503, "Не удалось закодировать кадр")
    return StreamingResponse(iter([encoded.tobytes()]), media_type="image/jpeg",
                             headers={"Cache-Control": "no-store"})


@camera_router.get("/{camera_id}/stream", dependencies=[Depends(authorize_operator_origin)])
def camera_stream(camera_id: int):
    def frames():
        last = None
        while True:
            frame = camera_manager.latest(camera_id)
            if frame is None:
                time.sleep(0.2)
                continue
            ok, encoded = cv2.imencode(".jpg", frame)
            if ok:
                payload = encoded.tobytes()
                if payload != last:
                    last = payload
                    yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + payload + b"\r\n"
            time.sleep(0.1)
    return StreamingResponse(frames(), media_type="multipart/x-mixed-replace; boundary=frame")
