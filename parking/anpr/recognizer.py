"""Local EasyOCR recognition for a single YOLO plate crop."""

from collections import defaultdict
from functools import lru_cache
import logging
import os

import cv2
import numpy as np
from PIL import Image, ImageOps

from parking.anpr.plate_parser import parse_plate

logger = logging.getLogger(__name__)
OCR_CONFIDENCE_THRESHOLD = float(os.getenv("ANPR_OCR_THRESHOLD", "0.80"))
ALLOWLIST = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


class OcrModelUnavailable(RuntimeError):
    """EasyOCR is not installed or its pretrained model could not be loaded."""


@lru_cache(maxsize=1)
def get_ocr_model():
    try:
        import easyocr
        import torch

        use_gpu = bool(torch.cuda.is_available())
        model_directory = os.getenv("EASYOCR_MODEL_STORAGE_DIRECTORY")
        options = {"gpu": use_gpu, "download_enabled": False, "verbose": False}
        if model_directory:
            options["model_storage_directory"] = model_directory
        try:
            return easyocr.Reader(["en"], **options)
        except Exception:
            if not use_gpu:
                raise
            logger.warning("EasyOCR CUDA initialization failed; falling back to CPU")
            options["gpu"] = False
            return easyocr.Reader(["en"], **options)
    except Exception as error:
        raise OcrModelUnavailable(
            "EasyOCR pretrained weights are unavailable locally; install EasyOCR "
            "and provision its English model before starting ANPR"
        ) from error


def _preprocessing_variants(image: Image.Image) -> list[tuple[str, np.ndarray]]:
    rgb = np.asarray(ImageOps.exif_transpose(image).convert("RGB"))
    height, width = rgb.shape[:2]
    if not width or not height:
        return []
    enlarged = cv2.resize(rgb, (max(1, width * 2), max(1, height * 2)),
                          interpolation=cv2.INTER_CUBIC)
    gray = cv2.cvtColor(enlarged, cv2.COLOR_RGB2GRAY)
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
    return [("enlarged", enlarged), ("clahe", cv2.cvtColor(clahe, cv2.COLOR_GRAY2RGB)),
            ("original", rgb)]


def read_text(image: np.ndarray) -> tuple[str, float, list[dict]]:
    if not isinstance(image, np.ndarray) or image.ndim != 3 or image.shape[2] != 3:
        raise ValueError("EasyOCR input must be a three-channel RGB array")
    if image.size == 0:
        return "", 0.0, []
    fragments = get_ocr_model().readtext(
        np.ascontiguousarray(image), detail=1, paragraph=False,
        allowlist=ALLOWLIST,
    )
    rows = []
    for row in fragments or []:
        if len(row) < 3:
            continue
        text = str(row[1]).strip()
        try:
            score = float(row[2])
        except (TypeError, ValueError):
            continue
        if text and np.isfinite(score) and 0 <= score <= 1:
            rows.append({"text": text, "confidence": score, "bbox": row[0]})
    if not rows:
        return "", 0.0, []
    # EasyOCR returns detections in reading order; preserve separate rows.
    return " ".join(row["text"] for row in rows), min(
        row["confidence"] for row in rows
    ), rows


def recognize_plate(image: Image.Image) -> dict:
    if not isinstance(image, Image.Image):
        raise TypeError("recognize_plate expects a PIL image crop")

    candidates = []
    valid = defaultdict(list)
    for variant_name, variant in _preprocessing_variants(image):
        try:
            raw, score, fragments = read_text(variant)
        except OcrModelUnavailable:
            raise
        except Exception as error:
            logger.exception("EasyOCR failed on preprocessing variant %s", variant_name)
            candidates.append({"variant": variant_name, "raw_text": "",
                               "confidence": None, "error_type": type(error).__name__})
            continue
        parsed = parse_plate([row["text"] for row in fragments]) if fragments else parse_plate(raw)
        item = {"variant": variant_name, "raw_text": raw, "confidence": score,
                "plate_number": parsed["plate_number"] if parsed else None,
                "format_valid": parsed is not None,
                "corrections_applied": bool(parsed and parsed["corrections_applied"])}
        candidates.append(item)
        # OCR substitutions and one-off regex matches remain review-only.
        if parsed and not parsed["corrections_applied"] and score >= OCR_CONFIDENCE_THRESHOLD:
            valid[parsed["plate_number"]].append(item)

    consensus = [(plate, rows) for plate, rows in valid.items() if len(rows) >= 2]
    consensus.sort(key=lambda entry: (len(entry[1]),
                                      sum(r["confidence"] for r in entry[1]) / len(entry[1])),
                   reverse=True)
    accepted = consensus[0] if len(consensus) == 1 and len(valid) == 1 else None
    representative = max(accepted[1], key=lambda row: row["confidence"]) if accepted else None
    parsed = parse_plate(accepted[0]) if accepted else None
    if accepted:
        status = "FORMAT_VALID"
        score = min(row["confidence"] for row in accepted[1])
        number = accepted[0]
    elif all(row.get("error_type") for row in candidates):
        status, score, number = "OCR_ERROR", None, None
    elif len(valid) > 1 or len(consensus) > 1:
        status, score, number = "CONFLICT_REVIEW", None, None
    elif valid:
        status, score, number = "INSUFFICIENT_CONSENSUS", None, None
    elif any(row.get("corrections_applied") for row in candidates):
        status, score, number = "INSUFFICIENT_CONSENSUS", None, None
    elif any(row.get("format_valid") for row in candidates):
        status, score, number = "LOW_CONFIDENCE", None, None
    else:
        status, score, number = "NOT_RECOGNIZED", None, None
    return {
        "plate_raw": representative["raw_text"] if representative else " ".join(
            row["raw_text"] for row in candidates if row.get("raw_text")),
        "plate_number": number,
        "confidence": round(score, 4) if score is not None else None,
        "ocr_score": round(score, 4) if score is not None else None,
        "region": parsed["region"] if parsed else None,
        "ocr_status": status,
        "corrections_applied": False if parsed is None else parsed["corrections_applied"],
        "ocr_candidates": candidates,
    }
