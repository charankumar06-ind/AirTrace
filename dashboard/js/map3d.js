// Interactive 3D RF Signal Map: orbit/tilt/zoom camera, architectural room walls,
// 3D heatmap terrain mesh, signal pillars, TX beacon, obstacles, and hover inspection.
import { colourFor, pointInPolygon, themeCol, SCALE_MIN, SCALE_MAX } from "./map.js";

export function createMap3D(canvas, handlers = {}) {
  const ctx = canvas.getContext("2d");
  const wrap = canvas.parentElement;

  const data = {
    room: null,
    heat: null,
    points: [],
    tx: null,
    pin: null,
    suggestion: null,
    liveRssi: null,
    thresholds: { strong_dbm: -60, weak_below_dbm: -70 },
  };

  // Camera state: yaw (azimuth rad), pitch (elevation rad), zoom multiplier, pan offset
  const cam = {
    yaw: -0.68,
    pitch: 0.62,
    zoom: 1.0,
    panX: 0,
    panY: 0,
  };

  let width = 0;
  let height = 0;
  let dpr = 1;
  let drag = null;
  let hover = null;
  let projectedPoints = []; // for hover hit-testing

  function isDark() {
    return (document.documentElement.dataset.theme || "dark") === "dark";
  }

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
    cam.yaw = -0.68;
    cam.pitch = 0.62;
    cam.zoom = 1.0;
    cam.panX = 0;
    cam.panY = 0;
    draw();
  }

  function zoom(factor) {
    cam.zoom = Math.max(0.35, Math.min(4.5, cam.zoom * factor));
    draw();
  }

  // Normalize RSSI (-90..-35 dBm) to 3D elevation in meters (0.05..2.4 m)
  function rssiToZ(dbm) {
    const t = Math.max(0, Math.min(1, (dbm - SCALE_MIN) / (SCALE_MAX - SCALE_MIN)));
    return 0.08 + t * 2.2;
  }

  // Project world (x, y, z) -> screen (sx, sy, depth)
  function makeProjector(room) {
    const [minX, minY, maxX, maxY] = room.bounds;
    const cx = (minX + maxX) / 2;
    const cy = (minY + maxY) / 2;
    const span = Math.max(maxX - minX, maxY - minY, 2);
    const baseScale = (Math.min(width, height) * 0.62 * cam.zoom) / span;

    const cosY = Math.cos(cam.yaw);
    const sinY = Math.sin(cam.yaw);
    const cosP = Math.cos(cam.pitch);
    const sinP = Math.sin(cam.pitch);

    const originX = width / 2 + cam.panX;
    const originY = height * 0.56 + cam.panY;

    return (x, y, z = 0) => {
      const dx = x - cx;
      const dy = y - cy;
      // Rotate around vertical Z axis (yaw)
      const rx = dx * cosY - dy * sinY;
      const ry = dx * sinY + dy * cosY;
      // Tilt by pitch (ry goes into screen, z goes up)
      const ty = ry * sinP - z * cosP;
      const depth = ry * cosP + z * sinP;
      // Subtle perspective foreshortening
      const persp = 1 / (1 + depth * 0.035);
      return {
        sx: originX + rx * baseScale * persp,
        sy: originY + ty * baseScale * persp,
        depth,
        scale: baseScale * persp,
      };
    };
  }

  function drawPolygon3D(proj, pts, z, fillStyle, strokeStyle, lineWidth = 1) {
    if (pts.length < 3) return;
    ctx.beginPath();
    pts.forEach(([x, y], i) => {
      const p = proj(x, y, z);
      if (i === 0) ctx.moveTo(p.sx, p.sy);
      else ctx.lineTo(p.sx, p.sy);
    });
    ctx.closePath();
    if (fillStyle) {
      ctx.fillStyle = fillStyle;
      ctx.fill();
    }
    if (strokeStyle) {
      ctx.strokeStyle = strokeStyle;
      ctx.lineWidth = lineWidth;
      ctx.stroke();
    }
  }

  function drawFloorGrid(proj, room) {
    const [minX, minY, maxX, maxY] = room.bounds;
    const step = Math.max(maxX - minX, maxY - minY) > 16 ? 2 : 1;
    const outline = room.outline || [];

    ctx.save();
    // Clip to room floor polygon
    ctx.beginPath();
    outline.forEach(([x, y], i) => {
      const p = proj(x, y, 0);
      if (i === 0) ctx.moveTo(p.sx, p.sy);
      else ctx.lineTo(p.sx, p.sy);
    });
    ctx.closePath();
    ctx.fillStyle = isDark() ? "rgba(20, 29, 41, 0.85)" : "rgba(255, 255, 255, 0.88)";
    ctx.fill();
    ctx.clip();

    ctx.strokeStyle = isDark() ? "rgba(148, 163, 184, 0.14)" : "rgba(15, 23, 42, 0.08)";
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
  }

  function drawWalls(proj, room, wallHeight = 2.4) {
    const outline = room.outline || [];
    if (outline.length < 3) return;
    const dark = isDark();

    // Build wall quads and depth-sort back to front
    const walls = [];
    for (let i = 0; i < outline.length; i += 1) {
      const [x1, y1] = outline[i];
      const [x2, y2] = outline[(i + 1) % outline.length];
      const mid = proj((x1 + x2) / 2, (y1 + y2) / 2, wallHeight * 0.5);
      walls.push({ x1, y1, x2, y2, depth: mid.depth });
    }
    walls.sort((a, b) => b.depth - a.depth);

    for (const w of walls) {
      const b1 = proj(w.x1, w.y1, 0);
      const b2 = proj(w.x2, w.y2, 0);
      const t2 = proj(w.x2, w.y2, wallHeight);
      const t1 = proj(w.x1, w.y1, wallHeight);

      ctx.beginPath();
      ctx.moveTo(b1.sx, b1.sy);
      ctx.lineTo(b2.sx, b2.sy);
      ctx.lineTo(t2.sx, t2.sy);
      ctx.lineTo(t1.sx, t1.sy);
      ctx.closePath();

      ctx.fillStyle = dark ? "rgba(45, 212, 191, 0.045)" : "rgba(15, 118, 110, 0.045)";
      ctx.fill();
      ctx.strokeStyle = dark ? "rgba(148, 163, 184, 0.28)" : "rgba(51, 65, 85, 0.25)";
      ctx.lineWidth = 1.1;
      ctx.stroke();

      // Crisp floor edge
      ctx.beginPath();
      ctx.moveTo(b1.sx, b1.sy);
      ctx.lineTo(b2.sx, b2.sy);
      ctx.strokeStyle = dark ? "rgba(45, 212, 191, 0.55)" : "rgba(15, 118, 110, 0.65)";
      ctx.lineWidth = 1.8;
      ctx.stroke();
    }
  }

  function drawObstacles(proj, room) {
    const obstacles = room.obstacles || [];
    if (!obstacles.length) return;
    const obsH = 1.3;
    const dark = isDark();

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
        ctx.fillStyle = dark ? "rgba(100, 116, 139, 0.42)" : "rgba(148, 163, 184, 0.55)";
        ctx.fill();
        ctx.strokeStyle = dark ? "rgba(148, 163, 184, 0.5)" : "rgba(71, 85, 105, 0.6)";
        ctx.lineWidth = 1;
        ctx.stroke();
      }
      drawPolygon3D(
        proj,
        poly,
        obsH,
        dark ? "rgba(148, 163, 184, 0.35)" : "rgba(203, 213, 225, 0.75)",
        dark ? "rgba(203, 213, 225, 0.55)" : "rgba(71, 85, 105, 0.7)",
        1
      );
    }
  }

  function drawHeatTerrain(proj, room, heat) {
    if (!heat || !heat.ready || !heat.values_dbm) return;
    const [minX, minY, maxX, maxY] = room.bounds;
    const rows = heat.rows;
    const cols = heat.cols;
    if (rows < 2 || cols < 2) return;

    // Downsample to <= 32x32 for smooth 60fps 3D mesh rendering
    const stepR = Math.max(1, Math.floor(rows / 30));
    const stepC = Math.max(1, Math.floor(cols / 30));
    const dx = (maxX - minX) / (cols - 1);
    const dy = (maxY - minY) / (rows - 1);

    const quads = [];
    for (let r = 0; r < rows - stepR; r += stepR) {
      const r2 = Math.min(rows - 1, r + stepR);
      for (let c = 0; c < cols - stepC; c += stepC) {
        const c2 = Math.min(cols - 1, c + stepC);
        const v00 = heat.values_dbm[r][c];
        const v10 = heat.values_dbm[r][c2];
        const v11 = heat.values_dbm[r2][c2];
        const v01 = heat.values_dbm[r2][c];
        if (v00 == null || v10 == null || v11 == null || v01 == null) continue;

        const avg = (v00 + v10 + v11 + v01) / 4;
        const x0 = minX + c * dx;
        const x1 = minX + c2 * dx;
        const y0 = minY + r * dy;
        const y1 = minY + r2 * dy;

        const p00 = proj(x0, y0, rssiToZ(v00));
        const p10 = proj(x1, y0, rssiToZ(v10));
        const p11 = proj(x1, y1, rssiToZ(v11));
        const p01 = proj(x0, y1, rssiToZ(v01));

        const depth = (p00.depth + p10.depth + p11.depth + p01.depth) / 4;
        quads.push({ p00, p10, p11, p01, avg, depth });
      }
    }

    // Painter's algorithm: draw farthest quads first
    quads.sort((a, b) => b.depth - a.depth);

    const strokeCol = isDark() ? "rgba(255, 255, 255, 0.1)" : "rgba(15, 23, 42, 0.12)";
    for (const q of quads) {
      ctx.beginPath();
      ctx.moveTo(q.p00.sx, q.p00.sy);
      ctx.lineTo(q.p10.sx, q.p10.sy);
      ctx.lineTo(q.p11.sx, q.p11.sy);
      ctx.lineTo(q.p01.sx, q.p01.sy);
      ctx.closePath();
      ctx.fillStyle = colourFor(q.avg, 0.84);
      ctx.fill();
      ctx.strokeStyle = strokeCol;
      ctx.lineWidth = 0.6;
      ctx.stroke();
    }
  }

  function draw3DItems(proj) {
    const items = [];
    const dark = isDark();

    for (const pt of data.points || []) {
      const z = rssiToZ(pt.median_dbm);
      const base = proj(pt.x, pt.y, 0);
      const top = proj(pt.x, pt.y, z);
      items.push({ kind: "point", pt, base, top, depth: base.depth });
    }

    if (data.tx && data.tx.placed) {
      const base = proj(data.tx.x, data.tx.y, 0);
      const top = proj(data.tx.x, data.tx.y, 1.35);
      items.push({ kind: "tx", tx: data.tx, base, top, depth: base.depth });
    }

    if (data.pin) {
      const z = data.liveRssi != null ? rssiToZ(data.liveRssi) : 0.8;
      const base = proj(data.pin.x, data.pin.y, 0);
      const top = proj(data.pin.x, data.pin.y, z);
      items.push({ kind: "pin", pin: data.pin, base, top, depth: base.depth });
    }

    if (data.suggestion && (data.points || []).length > 0) {
      const base = proj(data.suggestion.x, data.suggestion.y, 0);
      const top = proj(data.suggestion.x, data.suggestion.y, 0.75);
      items.push({ kind: "suggestion", suggestion: data.suggestion, base, top, depth: base.depth });
    }

    items.sort((a, b) => b.depth - a.depth);
    projectedPoints = [];

    for (const item of items) {
      if (item.kind === "point") {
        const { pt, base, top } = item;
        const col = colourFor(pt.median_dbm, 1);

        // Floor shadow dot
        ctx.beginPath();
        ctx.arc(base.sx, base.sy, 3, 0, Math.PI * 2);
        ctx.fillStyle = dark ? "rgba(255,255,255,0.2)" : "rgba(15,23,42,0.2)";
        ctx.fill();

        // Vertical stem
        ctx.beginPath();
        ctx.moveTo(base.sx, base.sy);
        ctx.lineTo(top.sx, top.sy);
        ctx.strokeStyle = col;
        ctx.lineWidth = 2.2;
        ctx.stroke();

        // Glowing top node
        ctx.beginPath();
        ctx.arc(top.sx, top.sy, 5.5, 0, Math.PI * 2);
        ctx.fillStyle = col;
        ctx.fill();
        ctx.strokeStyle = dark ? "#0d1218" : "#ffffff";
        ctx.lineWidth = 1.5;
        ctx.stroke();

        // dBm label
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
        // Concentric RF rings on floor
        for (const r of [0.45, 0.9]) {
          const pts = [];
          for (let a = 0; a < 24; a += 1) {
            const ang = (a / 24) * Math.PI * 2;
            pts.push([tx.x + Math.cos(ang) * r, tx.y + Math.sin(ang) * r]);
          }
          drawPolygon3D(proj, pts, 0.02, null, "rgba(239, 68, 68, 0.4)", 1.2);
        }

        // Mast
        ctx.beginPath();
        ctx.moveTo(base.sx, base.sy);
        ctx.lineTo(top.sx, top.sy);
        ctx.strokeStyle = "#ef4444";
        ctx.lineWidth = 2.5;
        ctx.stroke();

        // Beacon diamond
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
      } else if (item.kind === "pin") {
        const { pin, base, top } = item;
        const accent = themeCol("--accent");
        // Floor target ring
        const ringPts = [];
        for (let a = 0; a < 20; a += 1) {
          const ang = (a / 20) * Math.PI * 2;
          ringPts.push([pin.x + Math.cos(ang) * 0.28, pin.y + Math.sin(ang) * 0.28]);
        }
        drawPolygon3D(proj, ringPts, 0.02, null, accent, 1.8);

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
        const ringPts = [];
        for (let a = 0; a < 20; a += 1) {
          const ang = (a / 20) * Math.PI * 2;
          ringPts.push([suggestion.x + Math.cos(ang) * 0.35, suggestion.y + Math.sin(ang) * 0.35]);
        }
        ctx.save();
        ctx.setLineDash([5, 4]);
        drawPolygon3D(proj, ringPts, 0.02, null, accent, 2);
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
      ctx.fillText("Draw the room in Step 2 to explore the 3D signal terrain", width / 2, height / 2);
      return;
    }

    const proj = makeProjector(room);
    drawFloorGrid(proj, room);
    drawObstacles(proj, room);
    drawHeatTerrain(proj, room, data.heat);
    drawWalls(proj, room, 2.4);
    draw3DItems(proj);

    // Subtle 3D interaction hint at bottom-center
    ctx.save();
    ctx.fillStyle = themeCol("--muted");
    ctx.font = "500 11px 'Segoe UI', system-ui, sans-serif";
    ctx.textAlign = "center";
    ctx.fillText("Drag to orbit · Shift+drag to pan · Scroll to zoom", width / 2, height - 16);
    ctx.restore();
  }

  // Pointer interactions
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
        cam.pitch = Math.max(0.18, Math.min(1.42, drag.pitch + dy * 0.007));
      }
      draw();
      return;
    }
    hover = { sx, sy };
    const tip = document.getElementById("hover-tip");
    if (!tip) return;
    let best = null;
    for (const item of projectedPoints) {
      const d = Math.hypot(item.sx - sx, item.sy - sy);
      if (d <= 14 && (!best || d < best.d)) best = { item, d };
    }
    if (best) {
      const p = best.item.pt;
      tip.innerHTML = `<strong>${p.median_dbm.toFixed(1)} dBm</strong> measured<br>${p.x.toFixed(2)} m, ${p.y.toFixed(2)} m · ${p.samples} samples`;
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
