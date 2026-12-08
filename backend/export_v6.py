"""Data-driven exports: a PNG rendered from the survey data and a points CSV.

The PNG is drawn from the same numbers the dashboard shows (room polygon,
heatmap raster, points, transmitter), not a screenshot, so it has no UI chrome.
"""

from __future__ import annotations

import csv
import io
import math
import textwrap
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageFont

from backend import contracts
from backend.heatmap import HeatResult
from backend.plan import RoomPlan

#: Perceptual, colour-blind-safe gradient: purple (weak) -> yellow (strong).
CMAP_STOPS: tuple[tuple[float, tuple[int, int, int]], ...] = (
    (0.00, (68, 1, 84)),
    (0.25, (59, 82, 139)),
    (0.50, (33, 145, 140)),
    (0.75, (94, 201, 98)),
    (1.00, (253, 231, 37)),
)

_FONT_CANDIDATES = (
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
)
_FONT_BOLD_CANDIDATES = (
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
)


def _font(size: int, *, bold: bool = False):
    for path in _FONT_BOLD_CANDIDATES if bold else _FONT_CANDIDATES:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # pragma: no cover - very old Pillow
        return ImageFont.load_default()


def _lerp(a: int, b: int, t: float) -> int:
    return int(round(a + (b - a) * t))


def colour_for(value: float) -> tuple[int, int, int]:
    span = contracts.HEATMAP_MAX_DBM - contracts.HEATMAP_MIN_DBM
    t = max(0.0, min(1.0, (float(value) - contracts.HEATMAP_MIN_DBM) / span))
    for index in range(len(CMAP_STOPS) - 1):
        t0, c0 = CMAP_STOPS[index]
        t1, c1 = CMAP_STOPS[index + 1]
        if t <= t1:
            local = 0.0 if t1 == t0 else (t - t0) / (t1 - t0)
            return tuple(_lerp(c0[i], c1[i], local) for i in range(3))
    return CMAP_STOPS[-1][1]


def _sketch_path(sketch_meta: dict[str, Any] | None, sketches_dir: Path) -> Path | None:
    if not sketch_meta:
        return None
    sketch_id = str(sketch_meta.get("id") or "")
    if not sketch_id:
        return None
    for suffix in (".png", ".jpg", ".jpeg", ".webp"):
        candidate = sketches_dir / f"{sketch_id}{suffix}"
        if candidate.is_file():
            return candidate
    return None


def _text_center(draw: ImageDraw.ImageDraw, xy: tuple[int, int], text: str, font, fill) -> None:
    box = draw.textbbox((0, 0), text, font=font)
    draw.text(
        (xy[0] - (box[2] - box[0]) / 2, xy[1] - (box[3] - box[1]) / 2), text, font=font, fill=fill
    )


def render_png(
    *,
    plan: RoomPlan,
    points: list[dict[str, Any]],
    heat: HeatResult,
    tx: dict[str, Any],
    rx_height_m: float | None,
    thresholds: dict[str, float],
    include_sketch: bool,
    sketches_dir: Path,
    simulated: bool,
) -> bytes:
    min_x, min_y, max_x, max_y = plan.bounds
    width_m = max(1e-3, max_x - min_x)
    depth_m = max(1e-3, max_y - min_y)
    canvas_w = 1400
    plot_w = 1180
    plot_h = int(max(420, min(1050, plot_w * depth_m / width_m)))
    margin_x = (canvas_w - plot_w) // 2
    top = 54
    footer_h = 210
    canvas_h = top + plot_h + footer_h

    image = Image.new("RGB", (canvas_w, canvas_h), (255, 255, 255))
    draw = ImageDraw.Draw(image)

    scale = min(plot_w / width_m, plot_h / depth_m)
    room_w_px = width_m * scale
    room_h_px = depth_m * scale
    origin_x = margin_x + (plot_w - room_w_px) / 2
    origin_y = top + (plot_h - room_h_px) / 2

    def to_px(x: float, y: float) -> tuple[float, float]:
        return (
            origin_x + (x - min_x) * scale,
            origin_y + room_h_px - (y - min_y) * scale,
        )

    # Room fill and masked underlay
    poly = [to_px(x, y) for x, y in plan.outline]
    mask = Image.new("L", (canvas_w, canvas_h), 0)
    ImageDraw.Draw(mask).polygon(poly, fill=255)
    draw.polygon(poly, fill=(249, 249, 247))

    if include_sketch and plan.sketch:
        path = _sketch_path(plan.sketch, sketches_dir)
        if path is not None:
            try:
                with Image.open(path) as source:
                    under = source.convert("RGB").resize(
                        (max(2, int(room_w_px)), max(2, int(room_h_px)))
                    )
                layer = Image.new("RGB", (canvas_w, canvas_h), (255, 255, 255))
                layer.paste(under, (int(origin_x), int(origin_y)))
                image = Image.composite(layer, image, mask)
                draw = ImageDraw.Draw(image)
            except OSError:
                pass

    if heat.ready:
        small = Image.new("RGBA", (heat.cols, heat.rows), (0, 0, 0, 0))
        pixels = small.load()
        for row in range(heat.rows):
            for col in range(heat.cols):
                value = heat.values[row][col]
                if value is None:
                    continue
                r, g, b = colour_for(float(value))
                conf = max(0.45, min(1.0, heat.confidence[row][col]))
                alpha = int(round(255 * 0.86 * conf))
                pixels[col, heat.rows - 1 - row] = (r, g, b, alpha)
        big = small.resize((max(2, int(room_w_px)), max(2, int(room_h_px))), Image.BICUBIC)
        # The alpha mask is canvas-sized; crop it to the raster box before multiplying,
        # otherwise the mask samples the wrong pixels and the layer slides.
        left, upper = int(origin_x), int(origin_y)
        room_mask = mask.crop((left, upper, left + big.width, upper + big.height))
        big.putalpha(ImageChops.multiply(big.getchannel("A"), room_mask))
        composited = image.convert("RGBA")
        composited.alpha_composite(big, (left, upper))
        image = composited.convert("RGB")
        draw = ImageDraw.Draw(image)

    # Obstacles: hatched, clipped to their polygons
    for obstacle in plan.obstacles:
        obs_poly = [to_px(x, y) for x, y in obstacle]
        obs_mask = Image.new("L", (canvas_w, canvas_h), 0)
        ImageDraw.Draw(obs_mask).polygon(obs_poly, fill=255)
        hatch = Image.new("RGB", (canvas_w, canvas_h), (255, 255, 255))
        hatch_draw = ImageDraw.Draw(hatch)
        for offset in range(-canvas_h, canvas_w, 16):
            hatch_draw.line((offset, canvas_h, offset + canvas_h, 0), fill=(120, 120, 120), width=2)
        hatch_masked = Image.composite(
            hatch, Image.new("RGB", (canvas_w, canvas_h), (250, 250, 250)), obs_mask
        )
        centred = Image.composite(hatch_masked, image, obs_mask)
        image = Image.blend(image, centred, 0.55)
        draw = ImageDraw.Draw(image)
        draw.line(obs_poly + [obs_poly[0]], fill=(70, 70, 70), width=2)

    # Room outline
    draw.line(poly + [poly[0]], fill=(22, 22, 22), width=4)
    if plan.obstacles:
        for obstacle in plan.obstacles:
            draw.line(
                [to_px(x, y) for x, y in obstacle] + [to_px(*obstacle[0])],
                fill=(70, 70, 70),
                width=2,
            )

    # Points
    point_font = _font(15)
    for point in points:
        px, py = to_px(point["x"], point["y"])
        r = 11
        draw.ellipse(
            (px - r, py - r, px + r, py + r),
            fill=colour_for(point["median_dbm"]),
            outline=(20, 20, 20),
            width=2,
        )
        draw.text(
            (px + r + 4, py - r - 4),
            f"{point['median_dbm']:.0f}",
            font=point_font,
            fill=(20, 20, 20),
        )

    # Transmitter
    tx_x, tx_y = to_px(tx["x"], tx["y"])
    triangle = [(tx_x, tx_y - 15), (tx_x - 13, tx_y + 10), (tx_x + 13, tx_y + 10)]
    draw.polygon(triangle, fill=(209, 70, 47), outline=(20, 20, 20))
    draw.text((tx_x + 17, tx_y - 12), "TX", font=_font(16, bold=True), fill=(209, 70, 47))

    # Title
    title_font = _font(26, bold=True)
    draw.text((margin_x, 14), "AirTrace room signal map", font=title_font, fill=(24, 24, 24))
    if simulated:
        badge = "SIMULATED DATA — NOT REAL MEASUREMENTS"
        box = draw.textbbox((0, 0), badge, font=_font(14, bold=True))
        bw = box[2] - box[0] + 24
        draw.rounded_rectangle(
            (canvas_w - margin_x - bw, 16, canvas_w - margin_x, 16 + 30),
            radius=8,
            fill=(255, 233, 201),
        )
        draw.text(
            (canvas_w - margin_x - bw + 12, 22), badge, font=_font(14, bold=True), fill=(150, 86, 0)
        )

    # Scale bar
    bar_m = 1.0
    for candidate in (0.5, 1.0, 2.0, 5.0, 10.0, 20.0):
        if candidate >= width_m / 5.0:
            bar_m = candidate
            break
    bar_px = bar_m * scale
    bx = margin_x
    by = top + plot_h + 16
    draw.line((bx, by, bx + bar_px, by), fill=(20, 20, 20), width=5)
    draw.text((bx + bar_px / 2 - 14, by + 6), f"{bar_m:g} m", font=_font(13), fill=(20, 20, 20))

    # Legend
    legend_x = canvas_w - margin_x - 420
    legend_y = by + 2
    legend_w = 420
    for step in range(legend_w):
        value = (
            contracts.HEATMAP_MIN_DBM
            + (contracts.HEATMAP_MAX_DBM - contracts.HEATMAP_MIN_DBM) * step / legend_w
        )
        r, g, b = colour_for(value)
        draw.line((legend_x + step, legend_y, legend_x + step, legend_y + 18), fill=(r, g, b))
    draw.rectangle((legend_x, legend_y, legend_x + legend_w, legend_y + 18), outline=(90, 90, 90))
    tick_font = _font(12)
    for tick in (-90, -80, -70, -60, -50, -35):
        txp = legend_x + legend_w * (tick - contracts.HEATMAP_MIN_DBM) / (
            contracts.HEATMAP_MAX_DBM - contracts.HEATMAP_MIN_DBM
        )
        draw.line((txp, legend_y + 18, txp, legend_y + 23), fill=(90, 90, 90))
        _text_center(draw, (txp, legend_y + 34), str(tick), tick_font, (50, 50, 50))
    draw.text(
        (legend_x, legend_y + 52), "Estimated signal (dBm)", font=_font(13), fill=(50, 50, 50)
    )

    # Footer metadata
    method = heat.meta()["method_label"] if heat.ready else "No heatmap"
    typical = heat.typical_error_db
    strong = thresholds["strong_dbm"]
    weak = thresholds["weak_below_dbm"]
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    meta_font = _font(15)
    lines = [
        f"Room {plan.width_m:.2f} × {plan.depth_m:.2f} m · {plan.area_m2:.1f} m² · "
        f"{len(points)} point{'s' if len(points) != 1 else ''} · {stamp}",
        f"Model: {method}"
        + (f" (LOO RMSE ±{typical:.1f} dB)" if typical is not None else "")
        + f" · RX height: {'—' if rx_height_m is None else f'{rx_height_m:.2f} m'}"
        + f" · Thresholds: strong ≥ {strong:.0f} dBm, weak < {weak:.0f} dBm",
        "Room quality: " + textwrap.shorten(plan.quality, width=96),
    ]
    y = top + plot_h + 100
    for line in lines:
        draw.text((margin_x, y), line, font=meta_font, fill=(45, 45, 45))
        y += 24

    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def points_csv(
    *,
    plan: RoomPlan,
    points: list[dict[str, Any]],
    tx: dict[str, Any],
    simulated: bool,
    role: str = "TX fixed, RX moves",
) -> str:
    buffer = io.StringIO()
    if simulated:
        buffer.write("# SIMULATED DATA - NOT REAL MEASUREMENTS\r\n")
    buffer.write(
        f"# Room: {plan.width_m:.2f} x {plan.depth_m:.2f} m, area {plan.area_m2:.2f} m2, "
        f"{len(points)} points\r\n"
    )
    buffer.write(f"# TX position: {tx['x']:.2f}, {tx['y']:.2f} m\r\n")
    buffer.write(f"# Room quality: {plan.quality}\r\n")
    buffer.write(f"# Survey role: {role}\r\n")
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "id",
            "x_m",
            "y_m",
            "median_dbm",
            "std_db",
            "samples",
            "loss_pct",
            "rx_height_m",
            "tx_mac",
            "timestamp",
        ]
    )
    for point in points:
        writer.writerow(
            [
                point["id"],
                f"{point['x']:.3f}",
                f"{point['y']:.3f}",
                f"{point['median_dbm']:.2f}",
                f"{point['std_db']:.2f}",
                point["samples"],
                f"{point['loss_pct']:.2f}",
                "" if point.get("rx_height_m") is None else f"{point['rx_height_m']:.2f}",
                point.get("tx_mac") or "",
                point.get("timestamp") or "",
            ]
        )
    return buffer.getvalue()


def distance_m(a: dict[str, Any], b: dict[str, Any]) -> float:
    return math.hypot(float(a["x"]) - float(b["x"]), float(a["y"]) - float(b["y"]))
