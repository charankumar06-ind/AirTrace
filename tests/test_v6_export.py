"""The data-driven PNG export: geometry, room fit and metadata."""

from __future__ import annotations

import io

import pytest
from PIL import Image

from backend import export_v6, heatmap
from backend.config import load_config
from backend.plan import rectangle


@pytest.fixture(scope="module")
def cfg():
    return load_config()


def _points():
    coords = [(0.5, 0.5), (2.0, 0.5), (3.5, 0.5), (0.5, 1.5), (2.0, 1.5), (3.5, 1.5),
              (0.5, 2.5), (3.5, 2.5), (2.0, 2.5)]
    return [
        {"id": index + 1, "x": x, "y": y, "median_dbm": -48.0 - index * 2.0,
         "std_db": 1.0, "samples": 100, "loss_pct": 0.5, "rx_height_m": 1.0,
         "tx_mac": "AA:BB:CC:DD:EE:FF", "timestamp": "2026-01-01T10:00:00Z"}
        for index, (x, y) in enumerate(coords)
    ]


def test_png_heatmap_reaches_the_room_edges(cfg, tmp_path):
    room = rectangle(4.0, 3.0)
    points = _points()
    heat = heatmap.compute(points, room, cfg)
    assert heat.ready is True
    data = export_v6.render_png(
        plan=room,
        points=points,
        heat=heat,
        tx={"x": 0.5, "y": 0.5},
        rx_height_m=1.0,
        thresholds={"strong_dbm": -60.0, "weak_below_dbm": -70.0},
        include_sketch=False,
        sketches_dir=tmp_path,
        simulated=True,
    )
    image = Image.open(io.BytesIO(data)).convert("RGB")
    assert image.size[0] == 1400

    # Geometry is fixed by the exporter: plot starts at x=110, y=54, 1180 px wide.
    plot_top = 54
    plot_height = int(max(420, min(1050, 1180 * 3.0 / 4.0)))
    fill = (249, 249, 247)
    left_inside = image.getpixel((114, plot_top + plot_height // 2))
    right_inside = image.getpixel((1286, plot_top + plot_height // 2))
    top_inside = image.getpixel((700, plot_top + 4))
    assert left_inside != fill, "heatmap must reach the left room edge"
    assert right_inside != fill, "heatmap must reach the right room edge"
    assert top_inside != fill, "heatmap must reach the top room edge"


def test_png_without_points_still_renders_the_room(cfg, tmp_path):
    room = rectangle(4.0, 3.0)
    heat = heatmap.compute([], room, cfg)
    data = export_v6.render_png(
        plan=room,
        points=[],
        heat=heat,
        tx={"x": 1.0, "y": 1.0},
        rx_height_m=None,
        thresholds={"strong_dbm": -60.0, "weak_below_dbm": -70.0},
        include_sketch=False,
        sketches_dir=tmp_path,
        simulated=False,
    )
    image = Image.open(io.BytesIO(data))
    assert image.format == "PNG"
    assert image.size[0] == 1400
