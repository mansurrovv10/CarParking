from functools import lru_cache
from math import ceil, floor, isfinite
import logging
import os
from pathlib import Path
from PIL import Image, ImageOps
from ultralytics import YOLO


MODEL_PATH = Path(__file__).resolve().parent / "weights" / "best.pt"
DETECTION_CONFIDENCE = float(os.getenv("ANPR_YOLO_DETECTION_CONFIDENCE", "0.25"))
DETECTION_IMAGE_SIZE = int(os.getenv("ANPR_YOLO_IMAGE_SIZE", "960"))
logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def get_detector() -> YOLO:
    if not MODEL_PATH.is_file():
        raise FileNotFoundError(f"Модель не найдена: {MODEL_PATH}")
    return YOLO(str(MODEL_PATH))


def detect_plates(image: Image.Image) -> list[dict]:
    if not isinstance(image, Image.Image):
        raise TypeError("detect_plates expects a PIL image")

    image = ImageOps.exif_transpose(image).convert("RGB")
    width, height = image.size
    if width <= 0 or height <= 0:
        return []

    try:
        import torch
        use_gpu = bool(torch.cuda.is_available())
    except ImportError:
        use_gpu = False
    options = {"imgsz": DETECTION_IMAGE_SIZE, "conf": DETECTION_CONFIDENCE,
               "verbose": False, "device": 0 if use_gpu else "cpu"}
    try:
        results = get_detector().predict(image, **options)
    except Exception:
        if not use_gpu:
            raise
        logger.warning("YOLO CUDA inference failed; retrying on CPU")
        options["device"] = "cpu"
        results = get_detector().predict(image, **options)
    detections = []
    if not results:
        return detections

    boxes = getattr(results[0], "boxes", None)
    if boxes is None:
        return detections

    for box in boxes:
        try:
            coordinates = box.xyxy[0].tolist()
            if len(coordinates) != 4:
                continue
            x1, y1, x2, y2 = map(float, coordinates)
            confidence = float(box.conf[0])
        except (AttributeError, IndexError, TypeError, ValueError):
            continue

        if not all(map(isfinite, (x1, y1, x2, y2, confidence))):
            continue
        if confidence < DETECTION_CONFIDENCE or x2 <= x1 or y2 <= y1:
            continue

        pad_x = max(4, round((x2 - x1) * 0.10))
        pad_y = max(3, round((y2 - y1) * 0.06))

        left = max(0, floor(x1 - pad_x))
        top = max(0, floor(y1 - pad_y))
        right = min(width, ceil(x2 + pad_x))
        bottom = min(height, ceil(y2 + pad_y))

        if right <= left or bottom <= top:
            continue

        detections.append({
            "crop": image.crop((left, top, right, bottom)),
            "bbox": [left, top, right, bottom],
            "yolo_confidence": round(confidence, 4)
        })

    return sorted(detections, key=lambda x: x["yolo_confidence"], reverse=True)
