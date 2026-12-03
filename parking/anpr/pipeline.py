from math import isfinite
import os
import threading

from PIL import Image

from parking.anpr.detector import detect_plates
from parking.anpr.recognizer import recognize_plate
from parking.anpr.plate_parser import normalize_plate, parse_plate

_INFERENCE_LOCK = threading.RLock()


def classify_recognition(
    detections: list[dict], ocr_threshold: float | None = None,
    yolo_threshold: float | None = None
) -> str:
    """Return the UI recognition status without making an access decision."""
    if not detections:
        return "NO_PLATE"
    if len(detections) != 1:
        return "INVALID"

    result = detections[0]
    plate = normalize_plate(result.get("plate_number") or "")
    parsed = parse_plate(plate) if plate else None
    configured_ocr_threshold = max(0.90, float(os.getenv("ANPR_OCR_THRESHOLD", "0.90")))
    ocr_threshold = max(configured_ocr_threshold, ocr_threshold or 0.0)
    yolo_threshold = yolo_threshold if yolo_threshold is not None else float(os.getenv("ANPR_YOLO_THRESHOLD", "0.80"))
    if (
        not parsed
        or parsed["plate_number"] != plate
        or result.get("ocr_status") != "FORMAT_VALID"
        or result.get("corrections_applied", False)
    ):
        if result.get("ocr_status") in {"LOW_CONFIDENCE", "INSUFFICIENT_CONSENSUS"}:
            return "LOW_CONFIDENCE"
        return "INVALID"

    try:
        ocr_confidence = float(result.get("confidence") or 0.0)
        yolo_confidence = float(result.get("yolo_confidence") or 0.0)
    except (TypeError, ValueError):
        return "LOW_CONFIDENCE"
    if (
        not isfinite(ocr_confidence)
        or not isfinite(yolo_confidence)
        or not 0.0 <= ocr_confidence <= 1.0
        or not 0.0 <= yolo_confidence <= 1.0
        or ocr_confidence < ocr_threshold
        or yolo_confidence < yolo_threshold
    ):
        return "LOW_CONFIDENCE"
    return "VALID"


def merge_frame_results(frame_batches: list[list[dict]]) -> list[dict]:
    """Merge per-frame candidates, ranking recurring plates before singletons."""
    groups = {}

    for frame_number, frame_results in enumerate(frame_batches):
        per_frame = {}
        for result in frame_results:
            status = result.get("ocr_status")
            plate = normalize_plate(result.get("plate_number") or "")
            parsed = parse_plate(plate) if plate and status == "FORMAT_VALID" else None
            if parsed:
                key = ("plate", parsed["plate_number"])
            else:
                raw = normalize_plate(result.get("plate_raw") or "")
                if not raw:
                    continue
                key = ("raw", raw)

            current = per_frame.get(key)
            score = result.get("confidence") or 0.0
            current_score = (
                (current.get("confidence") or 0.0) if current is not None else -1.0
            )
            if current is None or score > current_score:
                per_frame[key] = result

        for key, result in per_frame.items():
            group = groups.setdefault(key, {"best": result, "frames": [], "last_frame": -1})
            if group["last_frame"] != frame_number:
                group["frames"].append(result)
                group["last_frame"] = frame_number
            if (result.get("confidence") or 0.0) > (group["best"].get("confidence") or 0.0):
                group["best"] = result

    merged = []
    for group in groups.values():
        result = dict(group["best"])
        result["frames_seen"] = len(group["frames"])
        merged.append(result)

    return sorted(
        merged,
        key=lambda item: (
            item["frames_seen"],
            item.get("ocr_status") == "FORMAT_VALID",
            item.get("confidence") or 0.0,
        ),
        reverse=True,
    )


def select_consensus(votes: list[dict], required_votes: int | None = None) -> dict | None:
    """Return a unanimous, threshold-passing plate from consecutive frames."""
    required_votes = required_votes or int(os.getenv("ANPR_REQUIRED_VOTES", "3"))
    if required_votes < 1 or len(votes) < required_votes:
        return None

    groups = {}
    for result in votes[-required_votes:]:
        if result.get("ocr_status") != "FORMAT_VALID":
            continue
        parsed = parse_plate(result.get("plate_number") or "")
        if parsed is None:
            continue
        groups.setdefault(parsed["plate_number"], []).append((result, parsed))

    if len(groups) != 1:
        return None

    plate, matches = max(
        groups.items(),
        key=lambda item: (
            len(item[1]),
            sum(row[0].get("confidence") or 0.0 for row in item[1]) / len(item[1]),
        ),
    )
    if len(matches) != required_votes:
        return None

    try:
        if any(float(row[0].get("confidence")) < max(0.90, float(os.getenv("ANPR_OCR_THRESHOLD", "0.90")))
               or float(row[0].get("yolo_confidence")) < float(os.getenv("ANPR_YOLO_THRESHOLD", "0.80"))
               for row in matches):
            return None
    except (TypeError, ValueError):
        return None

    representative, parsed = max(
        matches, key=lambda row: row[0].get("confidence") or 0.0
    )
    consensus = dict(representative)
    consensus["plate_number"] = plate
    consensus["confidence"] = round(
        sum(row[0].get("confidence") or 0.0 for row in matches) / len(matches), 4
    )
    yolo_scores = [
        row[0].get("yolo_confidence")
        for row in matches
        if row[0].get("yolo_confidence") is not None
    ]
    if yolo_scores:
        consensus["yolo_confidence"] = round(sum(yolo_scores) / len(yolo_scores), 4)
    consensus["region"] = parsed["region"]
    consensus["consensus_votes"] = len(matches)
    return consensus


def process_image(image: Image.Image) -> list[dict]:
    # Serialize shared YOLO inference and bounded Snapshot API calls.
    with _INFERENCE_LOCK:
        results = []
        for detection in detect_plates(image):
            result = recognize_plate(detection["crop"])
            results.append({
                **result,
                "yolo_confidence": detection["yolo_confidence"],
                "bbox": detection["bbox"]
            })
        return results
