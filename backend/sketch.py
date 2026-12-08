"""Sketch image upload validation, scale calibration and optional OpenCV auto-trace."""

from __future__ import annotations

import io
import math
import re
import uuid
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError

MAX_SKETCH_BYTES = 10 * 1024 * 1024
MAX_SKETCH_DIM = 2000
MAX_TRACE_VERTICES = 20
_SKETCH_ID_RE = re.compile(r"^[a-f0-9]{16,32}$")


def detect_image_magic(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def validate_sketch_id(sketch_id: str) -> str:
    if not _SKETCH_ID_RE.match(sketch_id):
        raise ValueError("Invalid sketch id.")
    return sketch_id


def process_sketch_upload(data: bytes, sketches_dir: Path) -> dict[str, Any]:
    """Validate magic bytes & size, apply EXIF transpose, strip metadata, downscale & save."""
    if not data:
        raise ValueError("Uploaded file is empty.")
    if len(data) > MAX_SKETCH_BYTES:
        raise ValueError("Sketch image exceeds the 10 MB size limit.")
    kind = detect_image_magic(data)
    if kind is None:
        raise ValueError("Unsupported file format. Upload a PNG, JPEG or WebP image.")

    try:
        with Image.open(io.BytesIO(data)) as probe:
            probe.verify()
        with Image.open(io.BytesIO(data)) as img:
            transposed = ImageOps.exif_transpose(img)
            rgb = transposed.convert("RGB")
            width, height = rgb.size
            longest = max(width, height)
            if longest > MAX_SKETCH_DIM:
                scale = MAX_SKETCH_DIM / float(longest)
                new_size = (max(1, int(round(width * scale))), max(1, int(round(height * scale))))
                rgb = rgb.resize(new_size, Image.Resampling.LANCZOS)
                width, height = rgb.size

            # Re-encode to a clean PNG with zero EXIF/metadata
            clean = Image.new("RGB", (width, height))
            clean.paste(rgb)
            sketches_dir.mkdir(parents=True, exist_ok=True)
            sketch_id = uuid.uuid4().hex
            dest = sketches_dir / f"{sketch_id}.png"
            clean.save(dest, format="PNG", optimize=True)
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValueError(f"Could not read image file: {exc}") from exc

    return {
        "id": sketch_id,
        "width": width,
        "height": height,
        "source_format": kind,
        "stored_format": "png",
    }


def sketch_file_path(sketches_dir: Path, sketch_id: str) -> Path:
    validate_sketch_id(sketch_id)
    return sketches_dir / f"{sketch_id}.png"


def cleanup_unused_sketches(sketches_dir: Path, referenced_ids: set[str]) -> int:
    if not sketches_dir.exists():
        return 0
    removed = 0
    for item in sketches_dir.glob("*.png"):
        if item.stem not in referenced_ids:
            try:
                item.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def compute_sketch_scale(
    p1: tuple[float, float],
    p2: tuple[float, float],
    distance_m: float,
    ref2: tuple[tuple[float, float], tuple[float, float], float] | None = None,
) -> dict[str, Any]:
    """Compute metres-per-pixel from one reference line, and optional skew check vs a second."""
    if distance_m <= 0:
        raise ValueError("Reference distance must be positive.")
    px1 = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
    if px1 < 2.0:
        raise ValueError("Pick two distinct points on the sketch.")
    scale1 = distance_m / px1

    result: dict[str, Any] = {
        "pixels_1": round(px1, 2),
        "m_per_px": scale1,
        "m_per_px_x": scale1,
        "m_per_px_y": scale1,
        "skew_pct": 0.0,
        "skew_warning": None,
        "scale_note": f"Shape: sketch trace, scale from {distance_m:.2f} m reference",
    }
    if ref2 is not None:
        q1, q2, dist2_m = ref2
        if dist2_m <= 0:
            raise ValueError("Second reference distance must be positive.")
        px2 = math.hypot(q2[0] - q1[0], q2[1] - q1[1])
        if px2 < 2.0:
            raise ValueError("Pick two distinct points for the second reference.")
        scale2 = dist2_m / px2
        skew_pct = 100.0 * abs(scale1 - scale2) / max(scale1, scale2)
        avg = 0.5 * (scale1 + scale2)
        result["pixels_2"] = round(px2, 2)
        result["m_per_px_2"] = scale2
        result["m_per_px_avg"] = avg
        result["skew_pct"] = round(skew_pct, 1)
        if skew_pct > 5.0:
            result["skew_warning"] = (
                f"Sketch looks skewed or not to scale (x vs y differ by {skew_pct:.1f} %)"
            )
            result["m_per_px"] = avg
            result["m_per_px_x"] = avg
            result["m_per_px_y"] = avg
        else:
            result["m_per_px"] = avg
            result["m_per_px_x"] = avg
            result["m_per_px_y"] = avg
        result["scale_note"] = f"Shape: sketch trace, 2-ref scale (±{skew_pct:.1f} %)"
    return result


def _import_cv2() -> Any:
    try:
        import cv2  # type: ignore[import-not-found]

        return cv2
    except ImportError:
        return None


def opencv_available() -> bool:
    return _import_cv2() is not None


def suggest_outline_from_sketch(image_path: Path) -> dict[str, Any]:
    """Optional OpenCV contour suggestion (<= 20 vertices). Never runs OCR or cloud calls."""
    cv2 = _import_cv2()
    if cv2 is None:
        return {
            "available": False,
            "vertices_px": [],
            "message": "Install opencv-python-headless to enable",
        }
    if not image_path.exists():
        raise FileNotFoundError("Sketch image not found.")

    img = cv2.imread(str(image_path), cv2.IMREAD_GRAYSCALE)
    if img is None:
        raise ValueError("Could not decode sketch image.")

    h, w = img.shape[:2]
    img_area = float(h * w)
    blurred = cv2.GaussianBlur(img, (5, 5), 0)
    thresh = cv2.adaptiveThreshold(
        blurred,
        255,
        cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        cv2.THRESH_BINARY_INV,
        21,
        8,
    )
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))
    closed = cv2.morphologyEx(thresh, cv2.MORPH_CLOSE, kernel)

    contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return {
            "available": True,
            "vertices_px": [],
            "message": "No closed contour found — trace the room corners manually.",
        }

    largest = max(contours, key=cv2.contourArea)
    area = float(cv2.contourArea(largest))
    if area < 0.02 * img_area:
        return {
            "available": True,
            "vertices_px": [],
            "message": "No closed contour found — trace the room corners manually.",
        }

    peri = float(cv2.arcLength(largest, True))
    eps_frac = 0.01
    approx = cv2.approxPolyDP(largest, eps_frac * peri, True)
    while len(approx) > MAX_TRACE_VERTICES and eps_frac < 0.15:
        eps_frac *= 1.35
        approx = cv2.approxPolyDP(largest, eps_frac * peri, True)

    pts = [[float(pt[0][0]), float(pt[0][1])] for pt in approx]
    if len(pts) < 3:
        return {
            "available": True,
            "vertices_px": [],
            "message": "No closed contour found — trace the room corners manually.",
        }

    pts_out = pts[:MAX_TRACE_VERTICES]
    return {
        "available": True,
        "vertices_px": pts_out,
        "message": f"Suggested {len(pts_out)} vertices — confirm, edit or discard.",
    }
