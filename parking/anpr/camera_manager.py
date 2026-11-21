"""Thread-safe IP camera capture with one replaceable latest frame per camera."""

import json
import os
import threading
from dataclasses import dataclass, field

import cv2


@dataclass
class CameraStream:
    source: str | int
    stop_event: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    frame: object | None = None
    online: bool = False
    thread: threading.Thread | None = None
    last_error: str | None = None


class CameraManager:
    """Owns independent capture threads; inference stays shared in the API."""

    def __init__(self, reconnect_seconds: float = 2.0):
        self._streams: dict[int, CameraStream] = {}
        self._lock = threading.RLock()
        self.reconnect_seconds = reconnect_seconds
        self.on_disconnect = None

    @staticmethod
    def configured_sources() -> dict[str, str]:
        try:
            value = json.loads(os.getenv("CAMERA_SOURCES_JSON", "{}"))
        except json.JSONDecodeError as error:
            raise ValueError("CAMERA_SOURCES_JSON must be valid JSON") from error
        if not isinstance(value, dict) or any(not str(k).isdecimal() or not isinstance(v, str)
                                             for k, v in value.items()):
            raise ValueError("CAMERA_SOURCES_JSON maps database camera IDs to source strings")
        return value

    def start(self, camera_id: int, source: str | int) -> None:
        with self._lock:
            current = self._streams.get(camera_id)
            if current and current.thread and current.thread.is_alive():
                return
            stream = CameraStream(source=source)
            stream.thread = threading.Thread(target=self._capture, args=(camera_id, stream),
                                             name=f"camera-{camera_id}", daemon=True)
            self._streams[camera_id] = stream
            stream.thread.start()

    def _capture(self, camera_id: int, stream: CameraStream) -> None:
        while not stream.stop_event.is_set():
            try:
                params = [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 5000,
                          cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000]
                cap = cv2.VideoCapture(stream.source, cv2.CAP_FFMPEG, params)
            except (TypeError, cv2.error):
                cap = cv2.VideoCapture(stream.source)
            try:
                if not cap.isOpened():
                    stream.online = False
                    stream.last_error = "stream unavailable"
                    if self.on_disconnect:
                        self.on_disconnect(camera_id)
                    stream.stop_event.wait(self.reconnect_seconds)
                    continue
                stream.online = True
                stream.last_error = None
                while not stream.stop_event.is_set():
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        stream.online = False
                        stream.last_error = "frame read failed"
                        if self.on_disconnect:
                            self.on_disconnect(camera_id)
                        break
                    with stream.lock:
                        stream.frame = frame
            except Exception as error:
                stream.online = False
                stream.last_error = type(error).__name__
            finally:
                cap.release()
            if not stream.stop_event.is_set():
                stream.stop_event.wait(self.reconnect_seconds)
        stream.online = False

    def latest(self, camera_id: int):
        with self._lock:
            stream = self._streams.get(camera_id)
        if stream is None:
            return None
        with stream.lock:
            return stream.frame.copy() if stream.frame is not None else None

    def status(self, camera_id: int) -> dict:
        with self._lock:
            stream = self._streams.get(camera_id)
        return {"camera_id": camera_id, "running": bool(stream and stream.thread and stream.thread.is_alive()),
                "online": bool(stream and stream.online),
                "error": stream.last_error if stream else None}

    def stop(self, camera_id: int, timeout: float = 5.0) -> bool:
        with self._lock:
            stream = self._streams.pop(camera_id, None)
        if stream is None:
            return True
        stream.stop_event.set()
        stream.online = False
        if self.on_disconnect:
            self.on_disconnect(camera_id)
        thread = stream.thread
        if thread and thread.is_alive():
            # OpenCV's FFmpeg read timeout limits this join for RTSP streams.
            thread.join(timeout)
        return not bool(thread and thread.is_alive())

    def stop_all(self) -> None:
        with self._lock:
            camera_ids = list(self._streams)
        for camera_id in camera_ids:
            self.stop(camera_id)


camera_manager = CameraManager()
