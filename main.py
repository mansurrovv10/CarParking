from fastapi import FastAPI
import uvicorn
from parking.api import parkingZone, barrier, barrierCommand, camera, parkingSession, vihicleEvent, anpr
import os


parking_app = FastAPI(title="Manas Airport Smart Parking — Backend MVP")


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


@parking_app.on_event("startup")
def recover_interrupted_barrier_workflows() -> None:
    # The feature remains disabled until its forward migration is applied.
    # On restart, unresolved workflows are made explicitly unknown and keep
    # their place reservation; startup never sends OPEN/CLOSE to a controller.
    if os.getenv("AUTO_BARRIER_CLOSE_ENABLED", "0") != "1":
        return
    from parking.api.barrier_recovery import recover_unfinished_workflows
    from parking.database.db import SessionLocal

    db = SessionLocal()
    try:
        recover_unfinished_workflows(db)
    finally:
        db.close()



if __name__ == "__main__":
    uvicorn.run(parking_app, host="127.0.0.1", port=8001)
