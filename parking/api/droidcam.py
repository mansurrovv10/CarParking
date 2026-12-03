"""Opt-in DroidCam Classic Wi-Fi camera connector for the operator UI.

No arbitrary URL fetching: accepts only RFC1918 IPv4 literal addresses on port
4747 and uses existing CameraManager to read /video. Phone app must be active.
"""
from ipaddress import IPv4Address, ip_network

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from parking.anpr.camera_manager import camera_manager
from parking.api.auth import authorize_operator_origin
from parking.database.db import get_db
from parking.database.models import Camera

router = APIRouter(prefix="/droidcam", tags=["DroidCam"],
                   dependencies=[Depends(authorize_operator_origin)])

_ALLOWED = tuple(ip_network(net) for net in
                 ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


class DroidCamConnect(BaseModel):
    ip: IPv4Address


@router.post("/{camera_id}/connect")
def connect_droidcam(camera_id: int, data: DroidCamConnect,
                    db: Session = Depends(get_db)):
    camera = db.get(Camera, camera_id)
    if camera is None or not camera.is_active:
        raise HTTPException(status_code=404, detail="Активная камера не найдена")
    if not any(data.ip in network for network in _ALLOWED):
        raise HTTPException(status_code=422,
                            detail="DroidCam требует локальный IPv4 адрес Wi-Fi")

    # Existing camera and direction are selected in PostgreSQL. A stream
    # replacement must not leave the old capture loop running in parallel.
    if not camera_manager.stop(camera_id):
        raise HTTPException(status_code=409,
                            detail="Предыдущий поток ещё останавливается")

    from parking.api.virtual_barrier import _reset_camera_votes
    _reset_camera_votes(camera_id)
    # Only Classic DroidCam's fixed video path and port are permitted.
    # Do not allow user-provided HTTP URL, hostname, credentials or port.
    source = f"http://{data.ip}:4747/video"
    camera_manager.start(camera_id, source)
    return {"camera_id": camera_id, "status": "connecting",
            "camera": camera_manager.status(camera_id)}
