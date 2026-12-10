// 3D room view: a true cuboid built from the room's length (width) and breadth
// (depth), with the colour-filled signal map laid on the floor, translucent
// walls, extruded obstacles, measurement markers and the transmitter beacon.
import { colourFor, pointInPolygon, themeCol } from "./map.js";

const DEFAULT_WALL_H = 2.5;

export function createMap3D(canvas, handlers = {}) {
  const ctx = canvas.getContext("2d");
  const wrap = canvas.parentElement;

  const data = {
    room: null,
    heat: null,
    points: [],
    tx: null,
    rx: null,
    pin: null,
    suggestion: null,
    liveRssi: null,
    thresholds: { strong_dbm: -60, weak_below_dbm: -70 },
  };

  // Orbit camera: yaw (radians), pitch (radians), zoom, screen pan.
  const cam = { yaw: -0.66, pitch: 0.5, zoom: 1.0, panX: 0, panY: 0 };

  let width = 0;
  let height = 0;
  let dpr = 1;
  let drag = null;
  let hover = null;
  let projectedPoints = []; // hover hit-testing

  const isDark = () => (document.documentElement.dataset.theme || "dark") === "dark";
  const wallHeight = (room) =>
    Math.max(2.0, Math.min(4.0, Number(room?.height_m) || DEFAULT_WALL_H));

  function resize() {
    const rect = wrap.getBoundingClientRect();
    dpr = Math.min(2, window.devicePixelRatio || 1);
    width = Math.max(10, rect.width);
    height = Math.max(10, rect.height);
    canvas.width = Math.round(width * dpr);
    canvas.height = Math.round(height * dpr);
    canvas.style.width = `${width}px`;
    canvas.style.height = `${height}px`;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    draw();
  }

  function fit() {
    cam.zoom = 1.0;
    cam.panX = 0;
    cam.panY = 0;
    draw();
  }

  function reset() {
    cam.yaw = -0.66;
    cam.pitch = 0.5;
    cam.zoom = 1.0;
    cam.panX = 0;
    cam.panY = 0;
    draw();
  }

  function zoom(factor) {
    cam.zoom = Math.max(0.4, Math.min(4.0, cam.zoom * factor));
    draw();
  }

  // Project world (x, y, z) -> screen (sx, sy, depth). Depth is positive away
  // from the camera, so farther geometry sorts first (painter's algorithm).
  function makeProjector(room) {
    const [minX, minY, maxX, maxY] = room.bounds;
    const cx = (minX + maxX) / 2;
    const cy = (minY + maxY) / 2;
    const h = wallHeight(room);
    const span = Math.max(maxX - minX, maxY - minY, h * 1.1, 2);
    const baseScale = (Math.min(width, height) * 0.56 * cam.zoom) / span;

    const cosY = Math.cos(cam.yaw);
    const sinY = Math.sin(cam.yaw);
    const cosP = Math.cos(cam.pitch);
    const sinP = Math.sin(cam.pitch);

    // Centre the cuboid (floor + walls) vertically in the viewport.
    const vertical = (h * cosP - span * 0.5 * sinP) * baseScale;
    const originX = width / 2 + cam.panX;
    const originY = height / 2 + vertical / 2 + cam.panY;

    return (x, y, z = 0) => {
      const dx = x - cx;
      const dy = y - cy;
      const rx = dx * cosY - dy * sinY;
      const ry = dx * sinY + dy * cosY;
      return {
        sx: originX + rx * baseScale,
        sy: originY + (ry * sinP - z * cosP) * baseScale,
        depth: ry * cosP + z * sinP,
        scale: baseScale,
      };
    };
  }

  function polygonPath(proj, pts, z) {
    if (!pts.length) return;
    ctx.beginPath();
    pts.forEach(([x, y], i) => {
      const p = proj(x, y, z);
      if (i === 0) ctx.moveTo(p.sx, p.sy);
      else ctx.lineTo(p.sx, p.sy);
    });
    ctx.closePath();
  }

  function drawFloor(proj, room) {
    const [minX, minY, maxX, maxY] = room.bounds;
    const outline = room.outline || [];
    if (outline.length < 3) return;

    // Floor slab
    polygonPath(proj, outline, 0);
    const grad = ctx.createLinearGradient(0, 0, 0, height);
    grad.addColorStop(0, isDark() ? "rgba(24, 35, 48, 0.98)" : "rgba(255, 255, 255, 0.98)");
    grad.addColorStop(1, isDark() ? "rgba(14, 21, 30, 0.98)" : "rgba(238, 243, 248, 0.98)");
    ctx.fillStyle = grad;
    ctx.fill();

    // 1 m grid clipped to the room
    ctx.save();
    polygonPath(proj, outline, 0);
    ctx.clip();
    const step = Math.max(maxX - minX, maxY - minY) > 16 ? 2 : 1;
    ctx.strokeStyle = isDark() ? "rgba(148, 163, 184, 0.13)" : "rgba(15, 23, 42, 0.07)";
    ctx.lineWidth = 1;
    for (let x = Math.ceil(minX / step) * step; x <= maxX; x += step) {
      const a = proj(x, minY, 0);
      const b = proj(x, maxY, 0);
      ctx.beginPath();
      ctx.moveTo(a.sx, a.sy);
      ctx.lineTo(b.sx, b.sy);
      ctx.stroke();
    }
    for (let y = Math.ceil(minY / step) * step; y <= maxY; y += step) {
      const a = proj(minX, y, 0);
      const b = proj(maxX, y, 0);
      ctx.beginPath();
      ctx.moveTo(a.sx, a.sy);
      ctx.lineTo(b.sx, b.sy);
      ctx.stroke();
    }
    ctx.restore();

    // Floor edge
    polygonPath(proj, outline, 0);
    ctx.strokeStyle = isDark() ? "rgba(45, 212, 191, 0.62)" : "rgba(15, 118, 110, 0.62)";
    ctx.lineWidth = 2;
    ctx.stroke();
  }

  function drawHeatFloor(proj, room, heat) {
    if (!heat || !heat.ready || !heat.values_dbm) return;
    const [minX, minY, maxX, maxY] = room.bounds;
    const rows = heat.rows;
    const cols = heat.cols;
    if (rows < 2 || cols < 2) return;

    // Downsample the raster to smooth floor tiles.
    const stepR = Math.max(1, Math.floor(rows / 44));
    const stepC = Math.max(1, Math.floor(cols / 44));
    const dx = (maxX - minX) / (cols - 1);
    const dy = (maxY - minY) / (rows - 1);

    for (let r = 0; r < rows - 1; r += stepR) {
      const r2 = Math.min(rows - 1, r + stepR);
      for (let c = 0; c < cols - 1; c += stepC) {
        const c2 = Math.min(cols - 1, c + stepC);
        const v00 = heat.values_dbm[r][c];
        const v10 = heat.values_dbm[r][c2];
        const v11 = heat.values_dbm[r2][c2];
        const v01 = heat.values_dbm[r2][c];
        if (v00 == null || v10 == null || v11 == null || v01 == null) continue;

        const midX = minX + (c + (c2 - c) / 2) * dx;
        const midY = minY + (r + (r2 - r) / 2) * dy;
        const inside = heat.inside?.[r]?.[c] ?? pointInPolygon(midX, midY, room.outline);
        if (!inside) continue;

        const avg = (v00 + v10 + v11 + v01) / 4;
        const conf = heat.confidence?.[r]?.[c];
        const alpha = 0.9 * (conf == null ? 1 : Math.max(0.3, Math.min(1, conf)));
        const x0 = minX + c * dx;
        const x1 = minX + c2 * dx;
        const y0 = minY + r * dy;
        const y1 = minY + r2 * dy;
        const p00 = proj(x0, y0, 0.004);
        const p10 = proj(x1, y0, 0.004);
        const p11 = proj(x1, y1, 0.004);
        const p01 = proj(x0, y1, 0.004);

        ctx.beginPath();
        ctx.moveTo(p00.sx, p00.sy);
        ctx.lineTo(p10.sx, p10.sy);
        ctx.lineTo(p11.sx, p11.sy);
        ctx.lineTo(p01.sx, p01.sy);
        ctx.closePath();
        ctx.fillStyle = colourFor(avg, alpha);
        ctx.fill();
      }
    }
  }

  function drawWalls(proj, room, { near = false } = {}) {
    const outline = room.outline || [];
    if (outline.length < 3) return;
    const h = wallHeight(room);

    const quads = [];
    for (let i = 0; i < outline.length; i += 1) {
      const [x1, y1] = outline[i];
      const [x2, y2] = outline[(i + 1) % outline.length];
      const mid = proj((x1 + x2) / 2, (y1 + y2) / 2, h * 0.5);
      quads.push({ x1, y1, x2, y2, depth: mid.depth });
    }
    quads.sort((a, b) => b.depth - a.depth); // farthest first

    for (const q of quads) {
      const far = q.depth >= 0;
      if (near !== far) continue;
      const b1 = proj(q.x1, q.y1, 0);
      const b2 = proj(q.x2, q.y2, 0);
      const t2 = proj(q.x2, q.y2, h);
      const t1 = proj(q.x1, q.y1, h);

      ctx.beginPath();
      ctx.moveTo(b1.sx, b1.sy);
      ctx.lineTo(b2.sx, b2.sy);
      ctx.lineTo(t2.sx, t2.sy);
      ctx.lineTo(t1.sx, t1.sy);
      ctx.closePath();

      if (far) {
        const glass = ctx.createLinearGradient(t1.sx, t1.sy, b1.sx, b1.sy);
        glass.addColorStop(0, isDark() ? "rgba(45, 212, 191, 0.13)" : "rgba(15, 118, 110, 0.09)");
        glass.addColorStop(1, isDark() ? "rgba(45, 212, 191, 0.03)" : "rgba(15, 118, 110, 0.03)");
        ctx.fillStyle = glass;
        ctx.fill();
      }

      ctx.setLineDash(far ? [] : [5, 4]);
      ctx.strokeStyle = far
        ? isDark()
          ? "rgba(148, 163, 184, 0.45)"
          : "rgba(51, 65, 85, 0.48)"
        : isDark()
          ? "rgba(148, 163, 184, 0.22)"
          : "rgba(51, 65, 85, 0.24)";
      ctx.lineWidth = far ? 1.2 : 1;
      ctx.stroke();
      ctx.setLineDash([]);

      // Solid floor edge under every wall
      ctx.beginPath();
      ctx.moveTo(b1.sx, b1.sy);
      ctx.lineTo(b2.sx, b2.sy);
      ctx.strokeStyle = isDark() ? "rgba(45, 212, 191, 0.6)" : "rgba(15, 118, 110, 0.65)";
      ctx.lineWidth = 2;
      ctx.stroke();
    }
  }

  function drawCeiling(proj, room) {
    const outline = room.outline || [];
    if (outline.length < 3) return;
    const h = wallHeight(room);
    ctx.save();
    ctx.setLineDash([4, 4]);
    ctx.strokeStyle = isDark() ? "rgba(148, 163, 184, 0.25)" : "rgba(51, 65, 85, 0.22)";
    ctx.lineWidth = 1;
    polygonPath(proj, outline, h);
    ctx.stroke();
    ctx.restore();

    // Vertical corner posts make the cuboid read as a box.
    ctx.strokeStyle = isDark() ? "rgba(148, 163, 184, 0.3)" : "rgba(51, 65, 85, 0.3)";
    ctx.lineWidth = 1;
    for (const [x, y] of outline) {
      const b = proj(x, y, 0);
      const t = proj(x, y, h);
      ctx.beginPath();
      ctx.moveTo(b.sx, b.sy);
      ctx.lineTo(t.sx, t.sy);
      ctx.stroke();
    }
  }

  function drawObstacles(proj, room) {
    const obstacles = room.obstacles || [];
    if (!obstacles.length) return;
    const obsH = Math.min(1.3, wallHeight(room) * 0.55);

    for (const poly of obstacles) {
      if (poly.length < 3) continue;
      const faces = [];
      for (let i = 0; i < poly.length; i += 1) {
        const [x1, y1] = poly[i];
        const [x2, y2] = poly[(i + 1) % poly.length];
        const mid = proj((x1 + x2) / 2, (y1 + y2) / 2, obsH * 0.5);
        faces.push({ x1, y1, x2, y2, depth: mid.depth });
      }
      faces.sort((a, b) => b.depth - a.depth);
      for (const f of faces) {
        const b1 = proj(f.x1, f.y1, 0);
        const b2 = proj(f.x2, f.y2, 0);
        const t2 = proj(f.x2, f.y2, obsH);
        const t1 = proj(f.x1, f.y1, obsH);
        ctx.beginPath();
        ctx.moveTo(b1.sx, b1.sy);
        ctx.lineTo(b2.sx, b2.sy);
        ctx.lineTo(t2.sx, t2.sy);
        ctx.lineTo(t1.sx, t1.sy);
        ctx.closePath();
        ctx.fillStyle = isDark() ? "rgba(100, 116, 139, 0.42)" : "rgba(148, 163, 184, 0.55)";
        ctx.fill();
        ctx.strokeStyle = isDark() ? "rgba(148, 163, 184, 0.5)" : "rgba(71, 85, 105, 0.6)";
        ctx.lineWidth = 1;
        ctx.stroke();
      }
      polygonPath(proj, poly, obsH);
      ctx.fillStyle = isDark() ? "rgba(148, 163, 184, 0.35)" : "rgba(203, 213, 225, 0.75)";
      ctx.fill();
      ctx.stroke();
    }
  }

  function drawDimensionLabels(proj, room) {
    const [minX, minY, maxX, maxY] = room.bounds;
    ctx.save();
    ctx.fillStyle = themeCol("--muted");
    ctx.font = "600 10.5px 'Segoe UI', system-ui, sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";

    const w = proj((minX + maxX) / 2, minY, 0);
    ctx.fillText(`${(maxX - minX).toFixed(1)} m`, w.sx, w.sy + 15);

    const d = proj(maxX, (minY + maxY) / 2, 0);
    ctx.fillText(`${(maxY - minY).toFixed(1)} m`, d.sx + 20, d.sy);
    ctx.restore();
  }

  function draw3DItems(proj) {
    const items = [];
    const dark = isDark();
    const POINT_Z = 0.9;

    for (const pt of data.points || []) {
      const base = proj(pt.x, pt.y, 0);
      const top = proj(pt.x, pt.y, POINT_Z);
      items.push({ kind: "point", pt, base, top, depth: base.depth });
    }

    if (data.tx && data.tx.placed) {
      const base = proj(data.tx.x, data.tx.y, 0);
      const top = proj(data.tx.x, data.tx.y, Number(data.tx.z) || 1.2);
      items.push({ kind: "tx", tx: data.tx, base, top, depth: base.depth });
    }

    if (data.rx && data.rx.available) {
      const base = proj(data.rx.x, data.rx.y, 0);
      const top = proj(data.rx.x, data.rx.y, 0.6);
      items.push({ kind: "rx", rx: data.rx, base, top, depth: base.depth });
    }

    if (data.pin) {
      const base = proj(data.pin.x, data.pin.y, 0);
      const top = proj(data.pin.x, data.pin.y, POINT_Z);
      items.push({ kind: "pin", pin: data.pin, base, top, depth: base.depth });
    }

    if (data.suggestion && (data.points || []).length > 0) {
      const base = proj(data.suggestion.x, data.suggestion.y, 0);
      const top = proj(data.suggestion.x, data.suggestion.y, 0.7);
      items.push({ kind: "suggestion", suggestion: data.suggestion, base, top, depth: base.depth });
    }

    items.sort((a, b) => b.depth - a.depth);
    projectedPoints = [];

    for (const item of items) {
      if (item.kind === "point") {
        const { pt, base, top } = item;
        const col = colourFor(pt.median_dbm, 1);

        ctx.beginPath();
        ctx.arc(base.sx, base.sy, 3, 0, Math.PI * 2);
        ctx.fillStyle = dark ? "rgba(255, 255, 255, 0.22)" : "rgba(15, 23, 42, 0.22)";
        ctx.fill();

        ctx.beginPath();
        ctx.moveTo(base.sx, base.sy);
        ctx.lineTo(top.sx, top.sy);
        ctx.strokeStyle = col;
        ctx.lineWidth = 2.2;
        ctx.stroke();

        ctx.beginPath();
        ctx.arc(top.sx, top.sy, 5.5, 0, Math.PI * 2);
        ctx.fillStyle = col;
        ctx.fill();
        ctx.strokeStyle = dark ? "#0d1218" : "#ffffff";
        ctx.lineWidth = 1.5;
        ctx.stroke();

        ctx.font = "600 10.5px 'Segoe UI', system-ui, sans-serif";
        ctx.textAlign = "center";
        const label = `${Math.round(pt.median_dbm)}`;
        ctx.lineWidth = 3;
        ctx.strokeStyle = dark ? "rgba(13, 18, 24, 0.85)" : "rgba(255, 255, 255, 0.9)";
        ctx.strokeText(label, top.sx, top.sy - 9);
        ctx.fillStyle = dark ? "#e6ecf2" : "#13202c";
        ctx.fillText(label, top.sx, top.sy - 9);

        projectedPoints.push({ sx: top.sx, sy: top.sy, pt });
      } else if (item.kind === "tx") {
        const { tx, base, top } = item;
        for (const r of [0.45, 0.9]) {
          const ring = [];
          for (let a = 0; a < 24; a += 1) {
            const ang = (a / 24) * Math.PI * 2;
            ring.push([tx.x + Math.cos(ang) * r, tx.y + Math.sin(ang) * r]);
          }
          polygonPath(proj, ring, 0.015);
          ctx.strokeStyle = "rgba(239, 68, 68, 0.4)";
          ctx.lineWidth = 1.2;
          ctx.stroke();
        }

        ctx.beginPath();
        ctx.moveTo(base.sx, base.sy);
        ctx.lineTo(top.sx, top.sy);
        ctx.strokeStyle = "#ef4444";
        ctx.lineWidth = 2.5;
        ctx.stroke();

        ctx.beginPath();
        ctx.moveTo(top.sx, top.sy - 9);
        ctx.lineTo(top.sx - 7, top.sy);
        ctx.lineTo(top.sx, top.sy + 9);
        ctx.lineTo(top.sx + 7, top.sy);
        ctx.closePath();
        ctx.fillStyle = "#ef4444";
        ctx.fill();
        ctx.strokeStyle = "#ffffff";
        ctx.lineWidth = 1.4;
        ctx.stroke();

        ctx.font = "700 11px 'Segoe UI', system-ui, sans-serif";
        ctx.textAlign = "center";
        ctx.fillStyle = "#ef4444";
        ctx.fillText("TX", top.sx, top.sy - 13);
      } else if (item.kind === "rx") {
        const { rx, base, top } = item;
        ctx.beginPath();
        ctx.moveTo(base.sx, base.sy);
        ctx.lineTo(top.sx, top.sy);
        ctx.strokeStyle = "#60a5fa";
        ctx.lineWidth = 1.8;
        ctx.setLineDash([4, 3]);
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.beginPath();
        ctx.rect(top.sx - 5, top.sy - 5, 10, 10);
        ctx.fillStyle = "#60a5fa";
        ctx.fill();
        ctx.strokeStyle = dark ? "#0d1218" : "#ffffff";
        ctx.lineWidth = 1.4;
        ctx.stroke();
        ctx.font = "700 11px 'Segoe UI', system-ui, sans-serif";
        ctx.textAlign = "center";
        ctx.fillStyle = "#60a5fa";
        ctx.fillText("RX", top.sx, top.sy - 12);
      } else if (item.kind === "pin") {
        const { pin, base, top } = item;
        const accent = themeCol("--accent");
        const ring = [];
        for (let a = 0; a < 20; a += 1) {
          const ang = (a / 20) * Math.PI * 2;
          ring.push([pin.x + Math.cos(ang) * 0.28, pin.y + Math.sin(ang) * 0.28]);
        }
        polygonPath(proj, ring, 0.02);
        ctx.strokeStyle = accent;
        ctx.lineWidth = 1.8;
        ctx.stroke();

        ctx.save();
        ctx.setLineDash([4, 3]);
        ctx.beginPath();
        ctx.moveTo(base.sx, base.sy);
        ctx.lineTo(top.sx, top.sy);
        ctx.strokeStyle = accent;
        ctx.lineWidth = 2;
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.beginPath();
        ctx.arc(top.sx, top.sy, 5.5, 0, Math.PI * 2);
        ctx.fillStyle = accent;
        ctx.fill();
        ctx.strokeStyle = dark ? "#0d1218" : "#ffffff";
        ctx.lineWidth = 1.5;
        ctx.stroke();

        if (data.liveRssi != null) {
          ctx.font = "600 10.5px 'Segoe UI', system-ui, sans-serif";
          ctx.textAlign = "center";
          ctx.fillStyle = accent;
          ctx.fillText(`${Math.round(data.liveRssi)} dBm`, top.sx, top.sy - 11);
        }
        ctx.restore();
      } else if (item.kind === "suggestion") {
        const { suggestion, base, top } = item;
        const accent = themeCol("--accent");
        const ring = [];
        for (let a = 0; a < 20; a += 1) {
          const ang = (a / 20) * Math.PI * 2;
          ring.push([suggestion.x + Math.cos(ang) * 0.35, suggestion.y + Math.sin(ang) * 0.35]);
        }
        ctx.save();
        ctx.setLineDash([5, 4]);
        polygonPath(proj, ring, 0.02);
        ctx.strokeStyle = accent;
        ctx.lineWidth = 2;
        ctx.stroke();
        ctx.beginPath();
        ctx.moveTo(base.sx, base.sy);
        ctx.lineTo(top.sx, top.sy);
        ctx.strokeStyle = accent;
        ctx.lineWidth = 1.6;
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.beginPath();
        ctx.arc(top.sx, top.sy, 4.5, 0, Math.PI * 2);
        ctx.strokeStyle = accent;
        ctx.lineWidth = 2;
        ctx.stroke();
        ctx.font = "700 10.5px 'Segoe UI', system-ui, sans-serif";
        ctx.textAlign = "center";
        ctx.fillStyle = accent;
        ctx.fillText("next", top.sx, top.sy - 10);
        ctx.restore();
      }
    }
  }

  function draw() {
    if (!width || !height) return;
    ctx.clearRect(0, 0, width, height);
    ctx.fillStyle = themeCol("--bg");
    ctx.fillRect(0, 0, width, height);

    const room = data.room;
    if (!room) {
      ctx.fillStyle = themeCol("--muted");
      ctx.font = "500 14px 'Segoe UI', system-ui, sans-serif";
      ctx.textAlign = "center";
      ctx.fillText("Draw the room in Step 2 to see it as a 3D box", width / 2, height / 2);
      return;
    }

    const proj = makeProjector(room);
    drawFloor(proj, room);
    drawHeatFloor(proj, room, data.heat);
    drawWalls(proj, room, { near: false });
    drawObstacles(proj, room);
    draw3DItems(proj);
    drawWalls(proj, room, { near: true });
    drawCeiling(proj, room);
    drawDimensionLabels(proj, room);

    ctx.save();
    ctx.fillStyle = themeCol("--muted");
    ctx.font = "500 11px 'Segoe UI', system-ui, sans-serif";
    ctx.textAlign = "center";
    ctx.fillText("Drag to orbit · Shift+drag to pan · Scroll to zoom", width / 2, height - 16);
    ctx.restore();
  }

  // ---------- pointer interactions --------------------------------------- //

  function localPoint(event) {
    const rect = canvas.getBoundingClientRect();
    return { sx: event.clientX - rect.left, sy: event.clientY - rect.top };
  }

  canvas.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    const { sx, sy } = localPoint(event);
    drag = {
      sx,
      sy,
      yaw: cam.yaw,
      pitch: cam.pitch,
      panX: cam.panX,
      panY: cam.panY,
      shift: event.shiftKey,
    };
    canvas.setPointerCapture(event.pointerId);
    canvas.style.cursor = "grabbing";
  });

  canvas.addEventListener("pointermove", (event) => {
    const { sx, sy } = localPoint(event);
    if (drag) {
      const dx = sx - drag.sx;
      const dy = sy - drag.sy;
      if (drag.shift || event.shiftKey) {
        cam.panX = drag.panX + dx;
        cam.panY = drag.panY + dy;
      } else {
        cam.yaw = drag.yaw + dx * 0.008;
        cam.pitch = Math.max(0.16, Math.min(1.4, drag.pitch + dy * 0.007));
      }
      draw();
      return;
    }

    hover = { sx, sy };
    const tip = document.getElementById("hover-tip");
    if (!tip) return;
    let best = null;
    for (const item of projectedPoints) {
      if (!item.pt) continue;
      const d = Math.hypot(item.sx - sx, item.sy - sy);
      if (d <= 14 && (!best || d < best.d)) best = { item, d };
    }
    if (best) {
      const p = best.item.pt;
      tip.innerHTML = `<strong>${p.median_dbm.toFixed(1)} dBm</strong> · about ${Math.max(0, Math.min(100, Math.round(2 * (p.median_dbm + 100))))} % measured<br>${p.x.toFixed(2)} m, ${p.y.toFixed(2)} m · ${p.samples} samples`;
      tip.hidden = false;
      tip.style.left = `${sx}px`;
      tip.style.top = `${sy}px`;
    } else {
      tip.hidden = true;
    }
  });

  canvas.addEventListener("pointerup", () => {
    drag = null;
    canvas.style.cursor = "grab";
  });

  canvas.addEventListener("pointercancel", () => {
    drag = null;
    canvas.style.cursor = "grab";
  });

  canvas.addEventListener("pointerleave", () => {
    hover = null;
    const tip = document.getElementById("hover-tip");
    if (tip) tip.hidden = true;
  });

  canvas.addEventListener(
    "wheel",
    (event) => {
      event.preventDefault();
      zoom(event.deltaY > 0 ? 0.9 : 1.12);
    },
    { passive: false }
  );

  const observer = new ResizeObserver(() => resize());
  observer.observe(wrap);
  canvas.style.cursor = "grab";

  return {
    setData(patch) {
      Object.assign(data, patch);
      draw();
    },
    fit,
    reset,
    zoom,
    resize,
    draw,
  };
}
