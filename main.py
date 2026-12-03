from fastapi import FastAPI
import uvicorn
from parking.api import parkingZone, barrier, barrierCommand, camera, parkingSession, vihicleEvent, anpr
import os


parking_app = FastAPI(title="Airport Smart Parking — Backend MVP")


@parking_app.on_event("shutdown")
def stop_camera_streams() -> None:
    from parking.anpr.camera_manager import camera_manager
    camera_manager.stop_all()

parking_app.include_router(parkingZone.zone_router)
parking_app.include_router(barrier.barrier_router)
parking_app.include_router(barrierCommand.barrier_command_router)
parking_app.include_router(camera.camera_router)
parking_app.include_router(parkingSession.session_router)
parking_app.include_router(vihicleEvent.event_router)
parking_app.include_router(vihicleEvent.passage_router)
parking_app.include_router(anpr.anpr_router)


from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / "parking" / ".env")

if os.getenv("ANPR_VIRTUAL_BARRIER_ENABLED", "0") == "1":
    from parking.api.virtual_barrier import router
    parking_app.include_router(router)
    from parking.api.droidcam import router as droidcam_router
    parking_app.include_router(droidcam_router)


# Serve the four operator views even when the optional virtual-barrier routes
# are disabled; entry/exit clients will report that API feature as unavailable.
from fastapi import Depends
from fastapi.responses import FileResponse
from parking.api.auth import authorize_operator_origin

_operator_page = Path(__file__).resolve().parent / "parking" / "static" / "operator.html"


@parking_app.get("/entry", include_in_schema=False, dependencies=[Depends(authorize_operator_origin)])
@parking_app.get("/exit", include_in_schema=False, dependencies=[Depends(authorize_operator_origin)])
@parking_app.get("/journal", include_in_schema=False, dependencies=[Depends(authorize_operator_origin)])
@parking_app.get("/database", include_in_schema=False, dependencies=[Depends(authorize_operator_origin)])
def operator_pages():
    return FileResponse(_operator_page)


if __name__ == "__main__":
    uvicorn.run(parking_app, host="127.0.0.1", port=8001)
