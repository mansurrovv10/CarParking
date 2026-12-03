"""Plate Recognizer Snapshot client for a YOLO-detected plate crop."""

from io import BytesIO
import json
import logging
import math
import os
import socket
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import uuid

from PIL import Image

from parking.anpr.plate_parser import normalize_plate, parse_plate

logger = logging.getLogger(__name__)
SNAPSHOT_URL = "https://api.platerecognizer.com/v1/plate-reader/"
OCR_CONFIDENCE_THRESHOLD = max(0.90, float(os.getenv("ANPR_OCR_THRESHOLD", "0.90")))
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class PlateRecognizerError(RuntimeError):
    """Safe, non-secret error raised for Snapshot API failures."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _api_timeout() -> float:
    try:
        value = float(os.getenv("PLATE_RECOGNIZER_TIMEOUT_SECONDS", "8"))
    except (TypeError, ValueError):
        value = 8.0
    return min(60.0, max(1.0, value)) if math.isfinite(value) else 8.0


def _snapshot_request(image: Image.Image) -> dict:
    token = os.getenv("PLATE_RECOGNIZER_TOKEN", "").strip()
    if not token:
        raise PlateRecognizerError("TOKEN_MISSING")

    stream = BytesIO()
    image.convert("RGB").save(stream, format="JPEG", quality=95)
    boundary = uuid.uuid4().hex
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="upload"; filename="plate.jpg"\r\n'
        "Content-Type: image/jpeg\r\n\r\n"
    ).encode("ascii") + stream.getvalue() + f"\r\n--{boundary}--\r\n".encode("ascii")
    request = Request(
        SNAPSHOT_URL,
        data=body,
        headers={
            "Authorization": f"Token {token}",
            "Accept": "application/json",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )

    try:
        with urlopen(request, timeout=_api_timeout()) as response:
            payload = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        if error.code in (401, 403):
            code = "AUTH_ERROR"
        elif error.code == 429:
            code = "RATE_LIMITED"
        else:
            code = "HTTP_ERROR"
        logger.warning("Plate Recognizer Snapshot returned HTTP %s", error.code)
        raise PlateRecognizerError(code) from None
    except (URLError, TimeoutError, socket.timeout, OSError):
        logger.warning("Plate Recognizer Snapshot request failed or timed out")
        raise PlateRecognizerError("API_UNAVAILABLE") from None
    except Exception as error:
        logger.warning("Plate Recognizer Snapshot failed (%s)", type(error).__name__)
        raise PlateRecognizerError("API_UNAVAILABLE") from None

    if len(payload) > MAX_RESPONSE_BYTES:
        raise PlateRecognizerError("RESPONSE_TOO_LARGE")
    try:
        result = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise PlateRecognizerError("INVALID_JSON") from None
    if not isinstance(result, dict):
        raise PlateRecognizerError("INVALID_RESPONSE")
    if not isinstance(result.get("results"), list) and "plate" not in result:
        raise PlateRecognizerError("INVALID_RESPONSE")
    return result


def _api_candidates(payload: dict) -> list[dict]:
    """Read documented Snapshot candidates and the alternate props response shape."""
    records = payload.get("results")
    if not isinstance(records, list):
        records = [payload] if "plate" in payload else []

    found = []
    for record in records:
        if not isinstance(record, dict):
            continue
        raw_plate = record.get("plate")
        plate_score = record.get("score")
        if isinstance(raw_plate, dict):
            plate_score = raw_plate.get("score", plate_score)
            props = raw_plate.get("props")
            prop_plate = props.get("plate") if isinstance(props, dict) else None
            if isinstance(prop_plate, list):
                values = prop_plate
            elif isinstance(prop_plate, dict):
                values = [prop_plate]
            else:
                values = []
            for value in values:
                if isinstance(value, dict):
                    found.append({"value": value.get("value", value.get("plate")),
                                  "score": value.get("score", plate_score)})
        else:
            values = record.get("candidates")
            if isinstance(values, list) and values:
                for value in values:
                    if isinstance(value, dict):
                        found.append({"value": value.get("plate", value.get("value")),
                                      "score": value.get("score", plate_score)})
            elif isinstance(raw_plate, str):
                found.append({"value": raw_plate, "score": plate_score})

    candidates = []
    for item in found:
        raw = item.get("value")
        plate = normalize_plate(raw) if isinstance(raw, str) else ""
        if not plate:
            continue
        score = item.get("score")
        try:
            score = float(score) if score is not None else None
        except (TypeError, ValueError):
            score = None
        if score is not None and (not math.isfinite(score) or not 0 <= score <= 1):
            score = None
        parsed = parse_plate(plate)
        candidates.append({
            "plate_raw": raw,
            "plate_number": parsed["plate_number"] if parsed else None,
            "score": score,
            "format_valid": bool(parsed and not parsed["corrections_applied"]),
            "corrections_applied": bool(parsed and parsed["corrections_applied"]),
        })
    return candidates


def recognize_plate(image: Image.Image) -> dict:
    """Recognize a crop and keep distinct service candidates separate."""
    if not isinstance(image, Image.Image):
        raise TypeError("recognize_plate expects a PIL image crop")
    try:
        payload = _snapshot_request(image)
    except PlateRecognizerError as error:
        return {
            "plate_raw": "", "plate_number": None, "confidence": None,
            "ocr_score": None, "region": None, "ocr_status": "OCR_ERROR",
            "corrections_applied": False, "ocr_candidates": [],
            "error_code": error.code,
        }

    candidates = _api_candidates(payload)
    if not candidates:
        return {
            "plate_raw": "", "plate_number": None, "confidence": None,
            "ocr_score": None, "region": None, "ocr_status": "NOT_RECOGNIZED",
            "corrections_applied": False, "ocr_candidates": [],
        }

    candidates.sort(key=lambda row: row["score"] if row["score"] is not None else -1,
                    reverse=True)
    best = candidates[0]
    best_plate = best["plate_number"]
    # OCR-confusion variants may have different raw text but parse to the same
    # canonical plate. Compare full parsed plate values, not raw candidates.
    distinct = {row["plate_number"] for row in candidates if row["plate_number"]}
    parsed = parse_plate(best_plate) if best_plate else None
    score = best["score"]

    if len(distinct) > 1:
        status = "CONFLICT_REVIEW"
    elif not parsed or best["corrections_applied"]:
        status = "INVALID_FORMAT"
    elif score is None or score < OCR_CONFIDENCE_THRESHOLD:
        status = "LOW_CONFIDENCE"
    else:
        status = "FORMAT_VALID"

    return {
        "plate_raw": best["plate_raw"],
        # Keep the best complete candidate visible for review, but status gates access.
        "plate_number": best_plate,
        "confidence": round(score, 4) if score is not None else None,
        "ocr_score": round(score, 4) if score is not None else None,
        "region": parsed["region"] if parsed and not best["corrections_applied"] else None,
        "ocr_status": status,
        "corrections_applied": best["corrections_applied"],
        "ocr_candidates": candidates,
    }
