// Canvas map: room polygon, smooth heatmap, points, transmitter, pin, drawing tools.
// Theme-aware colours read from CSS :root vars when available.
const CMAP = [
  [0.0, [68, 1, 84]],
  [0.25, [59, 82, 139]],
  [0.5, [33, 145, 140]],
  [0.75, [94, 201, 98]],
  [1.0, [253, 231, 37]],
];

export const SCALE_MIN = -90;
export const SCALE_MAX = -35;

function pct(value) {
  return Math.max(0, Math.min(100, Math.round(2 * (Number(value) + 100))));
}

// Read CSS variables once (light/dark defaults)
const STYLES = getComputedStyle(document.documentElement);
const DK = STYLES.getPropertyValue("--ink").trim();
const LT = STYLES.getPropertyValue("--ink-2").trim();
const MUTED = STYLES.getPropertyValue("--muted").trim();
const BG = STYLES.getPropertyValue("--bg").trim();
const CARD = STYLES.getPropertyValue("--card").trim();
const ACCENT = STYLES.getPropertyValue("--accent").trim();
const ACCENT_SOFT = STYLES.getPropertyValue("--accent-soft").trim();
const WARN = STYLES.getPropertyValue("--warn").trim();
const GOOD = STYLES.getPropertyValue("--good").trim();
const BAD = STYLES.getPropertyValue("--bad").trim();
const SHADOW = STYLES.getPropertyValue("--shadow").trim();

export function colourFor(value, alpha = 1) {
  const t = Math.max(0, Math.min(1, (value - SCALE_MIN) / (SCALE_MAX - SCALE_MIN)));
  for (let i = 0; i < CMAP.length - 1; i += 1) {
    const [t0, c0] = CMAP[i];
    const [t1, c1] = CMAP[i + 1];
    if (t <= t1) {
      const k = t1 === t0 ? 0 : (t - t0) / (t1 - t0);
      const r = Math.round(c0[0] + (c1[0] - c0[0]) * k);
      const g = Math.round(c0[1] + (c1[1] - c0[1]) * k);
      const b = Math.round(c0[2] + (c1[2] - c0[2]) * k);
      return `rgba(${r}, ${g}, ${b}, ${alpha})`;
    }
  }
  return `rgba(253, 231, 37, ${alpha})`;
}

export function themeCol(key) {
  // Return the raw CSS var value or a sensible fallback
  return STYLES.getPropertyValue(key).trim() || {
    "--ink": "#e6ecf2",
    "--ink-2": "#c3cedb",
    "--muted": "#8a9bb0",
    "--bg": "#0d1218",
    "--card": "#141b24",
    "--accent": "#2dd4bf",
    "--accent-soft": "#133029",
    "--warn": "#fbbf24",
    "--good": "#4ade80",
    "--bad": "#f87171",
  }[key] || "#13202c";
}

export function pointInPolygon(x, y, polygon) {
  let inside = false;
  for (let i = 0, j = polygon.length - 1; i < polygon.length; j = i, i += 1) {
    const xi = polygon[i][0];
    const yi = polygon[i][1];
    const xj = polygon[j][0];
    const yj = polygon[j][1];
    if ((yi > y) !== (yj > y) && x < ((xj - xi) * (y - yi)) / (yj - yi || 1e-12) + xi) {
      inside = !inside;
    }
  }
  return inside;
}

function niceScale(widthM) {
  const target = Math.max(0.5, widthM / 5);
  for (const candidate of [0.5, 1, 2, 5, 10, 20]) {
    if (candidate >= target) return candidate;
  }
  return 20;
}

function makeHatch(colour) {
  const tile = document.createElement("canvas");
  tile.width = 8;
  tile.height = 8;
  const ctx = tile.getContext("2d");
  ctx.strokeStyle = colour;
  ctx.lineWidth = 1.2;
  ctx.beginPath();
  ctx.moveTo(-2, 10);
  ctx.lineTo(10, -2);
  ctx.stroke();
  return tile;
}

export function createMap(canvas, handlers = {}) {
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
    sketchImage: null,
    sketchUrl: null,
    sketchOpacity: 0.35,
  };
  const options = { showContours: false };
  const view = { scale: 60, ox: 0, oy: 0, fitted: false };
  let space = "room";
  let mode = "idle";
  let width = 0;
  let height = 0;
  let dpr = 1;
  let worldCanvas = null;
  let worldKey = "";
  let traceImage = null;
  let tracePoints = [];
  let traceObstacles = [];
  let scalePoints = [];
  let hover = null;
  let drag = null;
  let gesture = null;

  function notify(name, payload) {
    if (typeof handlers[name] === "function") handlers[name](payload);
  }

  function worldSize() {
    if (space === "image" && traceImage) {
      return { w: traceImage.width, h: traceImage.height, minX: 0, minY: 0 };
    }
    if (!data.room) return null;
    const [minX, minY, maxX, maxY] = data.room.bounds;
    return { w: maxX - minX, h: maxY - minY, minX, minY };
  }

  function fit() {
    const size = worldSize();
    if (!size || !width || !height) return;
    const pad = 46;
    const scale = Math.min((width - pad * 2) / size.w, (height - pad * 2) / size.h);
    view.scale = Math.max(4, scale);
    view.ox = (width - size.w * view.scale) / 2;
    view.oy = (height - size.h * view.scale) / 2;
    view.fitted = true;
    draw();
  }

  function reset() {
    view.fitted = false;
    fit();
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
    if (!view.fitted) fit();
    else draw();
  }

  function toScreen(x, y) {
    const size = worldSize();
    const baseY = size ? size.h : 0;
    return [view.ox + (x - (size ? size.minX : 0)) * view.scale, view.oy + (baseY - (y - (size ? size.minY : 0))) * view.scale];
  }

  function toWorld(sx, sy) {
    const size = worldSize();
    if (!size) return null;
    const x = (sx - view.ox) / view.scale + size.minX;
    const y = size.minY + size.h - (sy - view.oy) / view.scale;
    return { x, y };
  }

  // ---------- world canvas (room + heat), rebuilt only when data changes ----------

  function buildWorld() {
    const room = data.room;
    if (!room) {
      worldCanvas = null;
      return;
    }
    const [minX, minY, maxX, maxY] = room.bounds;
    const wM = Math.max(0.1, maxX - minX);
    const dM = Math.max(0.1, maxY - minY);
    const ppm = Math.min(120, 2200 / Math.max(wM, dM));
    const w = Math.max(2, Math.round(wM * ppm));
    const h = Math.max(2, Math.round(dM * ppm));
    const off = document.createElement("canvas");
    off.width = w;
    off.height = h;
    const c = off.getContext("2d");
    const mx = (x) => (x - minX) * ppm;
    const my = (y) => h - (y - minY) * ppm;
    const poly = room.outline.map(([x, y]) => [mx(x), my(y)]);

    const clip = () => {
      c.beginPath();
      poly.forEach(([x, y], i) => (i ? c.lineTo(x, y) : c.moveTo(x, y)));
      c.closePath();
      c.clip();
    };

    c.save();
    c.fillStyle = themeCol("--card");
    c.fillRect(0, 0, w, h);

    clip();
    // Subtle 1 m architectural floor grid
    const gridStep = Math.max(wM, dM) > 16 ? 2 : 1;
    const isDarkTheme = (document.documentElement.dataset.theme || "dark") === "dark";
    c.strokeStyle = isDarkTheme ? "rgba(148, 163, 184, 0.1)" : "rgba(15, 23, 42, 0.06)";
    c.lineWidth = Math.max(0.8, ppm * 0.008);
    for (let gx = Math.ceil(minX / gridStep) * gridStep; gx <= maxX; gx += gridStep) {
      c.beginPath();
      c.moveTo(mx(gx), 0);
      c.lineTo(mx(gx), h);
      c.stroke();
    }
    for (let gy = Math.ceil(minY / gridStep) * gridStep; gy <= maxY; gy += gridStep) {
      c.beginPath();
      c.moveTo(0, my(gy));
      c.lineTo(w, my(gy));
      c.stroke();
    }

    if (data.sketchImage) {
      c.globalAlpha = Math.max(0, Math.min(1, data.sketchOpacity));
      c.imageSmoothingEnabled = true;
      c.drawImage(data.sketchImage, 0, 0, w, h);
      c.globalAlpha = 1;
    }
    const heat = data.heat;
    if (heat && heat.ready && heat.values_dbm) {
      const cols = heat.cols;
      const rows = heat.rows;
      const cell = document.createElement("canvas");
      cell.width = cols;
      cell.height = rows;
      const cctx = cell.getContext("2d");
      const image = cctx.createImageData(cols, rows);
      for (let row = 0; row < rows; row += 1) {
        for (let col = 0; col < cols; col += 1) {
          const value = heat.values_dbm[row][col];
          if (value === null || value === undefined) continue;
          const conf = heat.confidence?.[row]?.[col] ?? 0;
          const [t] = [Math.max(0, Math.min(1, (value - SCALE_MIN) / (SCALE_MAX - SCALE_MIN)))];
          const colour = colourFor(value, Math.max(0.15, 0.78 * conf));
          const match = colour.match(/rgba?\(([^)]+)\)/);
          const parts = match ? match[1].split(",").map((v) => parseFloat(v)) : [0, 0, 0, 0];
          const idx = ((rows - 1 - row) * cols + col) * 4;
          image.data[idx] = parts[0];
          image.data[idx + 1] = parts[1];
          image.data[idx + 2] = parts[2];
          image.data[idx + 3] = Math.round((parts[3] ?? 1) * 255);
          void t;
        }
      }
      cctx.putImageData(image, 0, 0);
      c.imageSmoothingEnabled = true;
      c.imageSmoothingQuality = "high";
      c.drawImage(cell, 0, 0, w, h);

      // Unknown areas inside the room: subtle hatch where no estimate exists.
      const mask = document.createElement("canvas");
      mask.width = w;
      mask.height = h;
      const mctx = mask.getContext("2d");
      const known = document.createElement("canvas");
      known.width = cols;
      known.height = rows;
      const kctx = known.getContext("2d");
      const kimage = kctx.createImageData(cols, rows);
      for (let row = 0; row < rows; row += 1) {
        for (let col = 0; col < cols; col += 1) {
          const value = heat.values_dbm[row][col];
          const idx = ((rows - 1 - row) * cols + col) * 4;
          const on = value !== null && value !== undefined ? 255 : 0;
          kimage.data[idx] = 255;
          kimage.data[idx + 1] = 255;
          kimage.data[idx + 2] = 255;
          kimage.data[idx + 3] = on;
        }
      }
      kctx.putImageData(kimage, 0, 0);
      mctx.fillStyle = mctx.createPattern(makeHatch("rgba(120, 134, 148, .55)"), "repeat");
      mctx.fillRect(0, 0, w, h);
      mctx.globalCompositeOperation = "destination-out";
      mctx.imageSmoothingEnabled = true;
      mctx.drawImage(known, 0, 0, w, h);
      c.globalAlpha = 0.55;
      c.drawImage(mask, 0, 0);
      c.globalAlpha = 1;

      if (options.showContours) drawContours(c, heat, w, h, ppm);
    }

    // Obstacles
    for (const obstacle of room.obstacles || []) {
      const path = obstacle.map(([x, y]) => [mx(x), my(y)]);
      c.beginPath();
      path.forEach(([x, y], i) => (i ? c.lineTo(x, y) : c.moveTo(x, y)));
      c.closePath();
      c.fillStyle = c.createPattern(makeHatch("rgba(90, 104, 118, .55)"), "repeat");
      c.fill();
      c.strokeStyle = "#5a6876";
      c.lineWidth = Math.max(1, ppm * 0.02);
      c.stroke();
    }
    c.restore();

    const isDarkOutline = (document.documentElement.dataset.theme || "dark") === "dark";
    c.strokeStyle = isDarkOutline ? "#64748b" : "#16232e";
    c.lineWidth = Math.max(2, ppm * 0.03);
    c.lineJoin = "round";
    c.beginPath();
    poly.forEach(([x, y], i) => (i ? c.lineTo(x, y) : c.moveTo(x, y)));
    c.closePath();
    c.stroke();

    worldCanvas = off;
  }

  function drawContours(c, heat, w, h, ppm) {
    const levels = [data.thresholds.strong_dbm, data.thresholds.weak_below_dbm];
    const cols = heat.cols;
    const rows = heat.rows;
    const dx = w / cols;
    const dy = h / rows;
    const value = (row, col) => {
      if (row < 0 || col < 0 || row >= rows || col >= cols) return null;
      return heat.values_dbm[row][col];
    };
    const interp = (a, b, level) => {
      if (a === b) return 0.5;
      return (level - a) / (b - a);
    };

    for (const level of levels) {
      c.beginPath();
      for (let row = 0; row < rows - 1; row += 1) {
        for (let col = 0; col < cols - 1; col += 1) {
          const v00 = value(row, col);
          const v10 = value(row, col + 1);
          const v11 = value(row + 1, col + 1);
          const v01 = value(row + 1, col);
          if (v00 === null || v10 === null || v11 === null || v01 === null) continue;

          const x0 = (col + 0.5) * dx;
          const x1 = (col + 1.5) * dx;
          const y0 = h - (row + 0.5) * dy;
          const y1 = h - (row + 1.5) * dy;

          const hits = [];
          if ((v00 >= level) !== (v10 >= level)) hits.push([x0 + dx * interp(v00, v10, level), y0]);
          if ((v10 >= level) !== (v11 >= level)) hits.push([x1, y0 - dy * interp(v10, v11, level)]);
          if ((v01 >= level) !== (v11 >= level)) hits.push([x0 + dx * interp(v01, v11, level), y1]);
          if ((v00 >= level) !== (v01 >= level)) hits.push([x0, y0 - dy * interp(v00, v01, level)]);

          if (hits.length >= 2) {
            c.moveTo(hits[0][0], hits[0][1]);
            c.lineTo(hits[1][0], hits[1][1]);
          }
          if (hits.length === 4) {
            c.moveTo(hits[2][0], hits[2][1]);
            c.lineTo(hits[3][0], hits[3][1]);
          }
        }
      }
      c.strokeStyle = level === data.thresholds.strong_dbm ? "rgba(74, 222, 128, .9)" : "rgba(248, 113, 113, .85)";
      c.lineWidth = Math.max(1.2, ppm * 0.015);
      c.setLineDash([6, 4]);
      c.stroke();
      c.setLineDash([]);
    }
  }

  // ---------- draw ----------

  function draw() {
    ctx.clearRect(0, 0, width, height);
    ctx.fillStyle = themeCol("--bg");
    ctx.fillRect(0, 0, width, height);

    const size = worldSize();
    if (!size) {
      notify("onEmpty", true);
      updateScaleBar(size);
      return;
    }
    notify("onEmpty", false);

    if (space === "image" && traceImage) {
      ctx.save();
      ctx.imageSmoothingEnabled = true;
      ctx.drawImage(traceImage.image, view.ox, view.oy, size.w * view.scale, size.h * view.scale);
      ctx.restore();
      drawTrace(size);
      updateScaleBar(null);
      return;
    }

    const theme = document.documentElement.dataset.theme || "dark";
    const isDark = theme === "dark";
    const key = `${theme}|${data.room?.created_at}|${data.heat?.cols}|${data.heat?.rows}|${data.heat?.method}|${options.showContours}|${data.heat?.points}|${data.thresholds.strong_dbm}|${data.thresholds.weak_below_dbm}|${data.sketchUrl}|${data.sketchOpacity}`;
    if (key !== worldKey) {
      buildWorld();
      worldKey = key;
    }

    if (worldCanvas) {
      ctx.imageSmoothingEnabled = true;
      ctx.imageSmoothingQuality = "high";
      ctx.drawImage(
        worldCanvas,
        view.ox,
        view.oy,
        size.w * view.scale,
        size.h * view.scale
      );
    }

    // Crisp room edge with a soft accent glow.
    if (data.room) {
      const poly = data.room.outline.map(([x, y]) => toScreen(x, y));
      ctx.save();
      ctx.beginPath();
      poly.forEach(([x, y], i) => (i ? ctx.lineTo(x, y) : ctx.moveTo(x, y)));
      ctx.closePath();
      ctx.strokeStyle = isDark ? "rgba(45, 212, 191, 0.5)" : "rgba(15, 118, 110, 0.5)";
      ctx.lineWidth = 1.6;
      ctx.shadowColor = isDark ? "rgba(45, 212, 191, 0.35)" : "rgba(15, 118, 110, 0.25)";
      ctx.shadowBlur = 16;
      ctx.stroke();
      ctx.restore();
    }

    // Room dimensions along the bottom and left edges.
    if (data.room && data.room.width_m && data.room.depth_m) {
      const [bx0, by0] = toScreen(size.minX, size.minY);
      const [bx1] = toScreen(size.minX + size.w, size.minY);
      ctx.save();
      ctx.fillStyle = themeCol("--muted");
      ctx.font = "600 10.5px 'Segoe UI', system-ui, sans-serif";
      ctx.textAlign = "center";
      ctx.fillText(`${data.room.width_m.toFixed(1)} m`, (bx0 + bx1) / 2, by0 + 16);

      const [lx, ly0] = toScreen(size.minX, size.minY);
      const [, ly1] = toScreen(size.minX, size.minY + size.h);
      ctx.translate(lx - 16, (ly0 + ly1) / 2);
      ctx.rotate(-Math.PI / 2);
      ctx.textAlign = "center";
      ctx.fillText(`${data.room.depth_m.toFixed(1)} m`, 0, 0);
      ctx.restore();
    }

    // Suggested next spot
    if (data.suggestion && data.points.length > 0) {
      const [sx, sy] = toScreen(data.suggestion.x, data.suggestion.y);
      ctx.save();
      ctx.setLineDash([5, 4]);
      ctx.strokeStyle = themeCol("--accent");
      ctx.lineWidth = 1.8;
      ctx.beginPath();
      ctx.arc(sx, sy, 15, 0, Math.PI * 2);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = themeCol("--accent");
      ctx.font = "600 10.5px 'Segoe UI', system-ui, sans-serif";
      ctx.textAlign = "center";
      ctx.fillText("next", sx, sy - 20);
      ctx.restore();
    }

    // Points
    if (data.points.length) {
      ctx.font = "600 10.5px 'Segoe UI', system-ui, sans-serif";
      for (const point of data.points) {
        const [px, py] = toScreen(point.x, point.y);
        ctx.beginPath();
        ctx.arc(px, py, 6.5, 0, Math.PI * 2);
        ctx.fillStyle = colourFor(point.median_dbm, 1);
        ctx.fill();
        ctx.lineWidth = 1.6;
        ctx.strokeStyle = isDark ? "rgba(13, 18, 24, .9)" : "rgba(255, 255, 255, .92)";
        ctx.stroke();
        const label = `${Math.round(point.median_dbm)}`;
        ctx.lineWidth = 3;
        ctx.strokeStyle = isDark ? "rgba(13, 18, 24, .88)" : "rgba(255, 255, 255, .92)";
        ctx.strokeText(label, px + 9, py - 8);
        ctx.fillStyle = isDark ? "#e6ecf2" : "#13202c";
        ctx.fillText(label, px + 9, py - 8);
      }
    }

    // Transmitter with subtle RF rings
    if (data.tx && data.tx.placed) {
      const [tx, ty] = toScreen(data.tx.x, data.tx.y);
      ctx.save();
      for (const r of [16, 26]) {
        ctx.beginPath();
        ctx.arc(tx, ty, r, 0, Math.PI * 2);
        ctx.strokeStyle = r === 16 ? "rgba(239, 68, 68, 0.35)" : "rgba(239, 68, 68, 0.16)";
        ctx.lineWidth = 1.2;
        ctx.stroke();
      }
      ctx.beginPath();
      ctx.moveTo(tx, ty - 11);
      ctx.lineTo(tx - 9, ty + 7);
      ctx.lineTo(tx + 9, ty + 7);
      ctx.closePath();
      ctx.fillStyle = "#ef4444";
      ctx.fill();
      ctx.lineWidth = 1.5;
      ctx.strokeStyle = isDark ? "#0d1218" : "#ffffff";
      ctx.stroke();
      ctx.font = "700 10.5px 'Segoe UI', system-ui, sans-serif";
      ctx.fillStyle = "#ef4444";
      ctx.fillText("TX", tx + 13, ty + 4);
      ctx.restore();
    }

    // Receiver mark: where the measurement was taken
    if (data.rx && data.rx.available) {
      const [rx, ry] = toScreen(data.rx.x, data.rx.y);
      ctx.save();
      ctx.beginPath();
      ctx.arc(rx, ry, 9, 0, Math.PI * 2);
      ctx.fillStyle = "rgba(96, 165, 250, 0.18)";
      ctx.fill();
      ctx.strokeStyle = "rgba(96, 165, 250, 0.9)";
      ctx.lineWidth = 1.5;
      ctx.setLineDash([4, 3]);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.font = "700 10.5px 'Segoe UI', system-ui, sans-serif";
      ctx.fillStyle = "#60a5fa";
      ctx.fillText("RX", rx + 12, ry + 4);
      ctx.restore();
    }

    // Pin
    if (data.pin) {
      const [px, py] = toScreen(data.pin.x, data.pin.y);
      const accent = themeCol("--accent");
      ctx.beginPath();
      ctx.arc(px, py, 12, 0, Math.PI * 2);
      ctx.strokeStyle = accent;
      ctx.lineWidth = 2;
      ctx.setLineDash([3, 3]);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.beginPath();
      ctx.arc(px, py, 3.5, 0, Math.PI * 2);
      ctx.fillStyle = accent;
      ctx.fill();
      if (data.liveRssi !== null && data.liveRssi !== undefined) {
        const text = `${Math.round(data.liveRssi)} dBm`;
        ctx.font = "600 11px 'Segoe UI', system-ui, sans-serif";
        const tw = ctx.measureText(text).width;
        ctx.fillStyle = isDark ? "rgba(20, 27, 36, .95)" : "rgba(255, 255, 255, .95)";
        ctx.strokeStyle = accent;
        ctx.lineWidth = 1;
        roundRect(ctx, px + 16, py - 26, tw + 14, 20, 6);
        ctx.fill();
        ctx.stroke();
        ctx.fillStyle = accent;
        ctx.fillText(text, px + 23, py - 12);
      }
    }

    updateScaleBar(size);
    drawHover();
  }

  function roundRect(c, x, y, w, h, r) {
    c.beginPath();
    c.moveTo(x + r, y);
    c.arcTo(x + w, y, x + w, y + h, r);
    c.arcTo(x + w, y + h, x, y + h, r);
    c.arcTo(x, y + h, x, y, r);
    c.arcTo(x, y, x + w, y, r);
    c.closePath();
  }

  function drawTrace(size) {
    if (traceObstacles.length) {
      ctx.save();
      ctx.strokeStyle = "rgba(90, 104, 118, .9)";
      ctx.fillStyle = "rgba(120, 134, 148, .18)";
      ctx.lineWidth = 1.5;
      for (const rect of traceObstacles) {
        const [x0, y0] = toScreen(rect.x, rect.y);
        const [x1, y1] = toScreen(rect.x + rect.w, rect.y + rect.h);
        ctx.fillRect(x0, y1, x1 - x0, y0 - y1);
        ctx.strokeRect(x0, y1, x1 - x0, y0 - y1);
      }
      ctx.restore();
    }
    if (tracePoints.length) {
      ctx.save();
      ctx.strokeStyle = "#0f766e";
      ctx.fillStyle = "rgba(15, 118, 110, .18)";
      ctx.lineWidth = 2;
      ctx.beginPath();
      tracePoints.forEach((point, i) => {
        const [x, y] = toScreen(point.x, point.y);
        if (i) ctx.lineTo(x, y);
        else ctx.moveTo(x, y);
      });
      if (tracePoints.length > 2) ctx.closePath();
      ctx.fill();
      ctx.stroke();
      for (const point of tracePoints) {
        const [x, y] = toScreen(point.x, point.y);
        ctx.beginPath();
        ctx.arc(x, y, 4.5, 0, Math.PI * 2);
        ctx.fillStyle = "#0f766e";
        ctx.fill();
        ctx.strokeStyle = "#fff";
        ctx.lineWidth = 1.5;
        ctx.stroke();
      }
      ctx.restore();
    }
    if (scalePoints.length) {
      ctx.save();
      ctx.strokeStyle = "#d1462f";
      ctx.lineWidth = 2;
      ctx.setLineDash([4, 3]);
      ctx.beginPath();
      scalePoints.forEach((point, i) => {
        const [x, y] = toScreen(point.x, point.y);
        if (i) ctx.lineTo(x, y);
        else ctx.moveTo(x, y);
      });
      ctx.stroke();
      ctx.setLineDash([]);
      for (const point of scalePoints) {
        const [x, y] = toScreen(point.x, point.y);
        ctx.beginPath();
        ctx.arc(x, y, 4, 0, Math.PI * 2);
        ctx.fillStyle = "#d1462f";
        ctx.fill();
      }
      ctx.restore();
    }
    void size;
  }

  function updateScaleBar(size) {
    const el = document.getElementById("map-scale");
    const label = document.getElementById("scale-label");
    if (!el || !label) return;
    if (!size) {
      el.hidden = true;
      return;
    }
    const targetMeters = Math.max(0.2, 130 / Math.max(4, view.scale));
    let metres = 20;
    for (const candidate of [0.25, 0.5, 1, 2, 5, 10, 20]) {
      if (candidate >= targetMeters * 0.7) {
        metres = candidate;
        break;
      }
    }
    if (space === "image") {
      el.hidden = true;
      return;
    }
    el.hidden = false;
    label.textContent = `${metres} m`;
    const bar = el.querySelector(".scale-bar");
    if (bar) bar.style.width = `${Math.max(24, Math.min(180, metres * view.scale))}px`;
  }

  // ---------- hover ----------

  function nearestPoint(world) {
    if (!world || !data.points.length) return null;
    let best = null;
    for (const point of data.points) {
      const [sx, sy] = toScreen(point.x, point.y);
      const [mx, my] = toScreen(world.x, world.y);
      const d = Math.hypot(sx - mx, sy - my);
      if (d <= 14 && (!best || d < best.d)) best = { point, d };
    }
    return best?.point ?? null;
  }

  function sampleHeat(world) {
    const heat = data.heat;
    const room = data.room;
    if (!heat || !heat.ready || !heat.values_dbm) return null;
    const [minX, minY, maxX, maxY] = room.bounds;
    const col = Math.round(((world.x - minX) / (maxX - minX)) * (heat.cols - 1));
    const row = Math.round(((world.y - minY) / (maxY - minY)) * (heat.rows - 1));
    if (row < 0 || col < 0 || row >= heat.rows || col >= heat.cols) return null;
    if (!heat.inside?.[row]?.[col]) return null;
    const value = heat.values_dbm[row][col];
    if (value === null || value === undefined) return { unknown: true };
    return { value, confidence: heat.confidence?.[row]?.[col] ?? 0 };
  }

  function drawHover() {
    const tip = document.getElementById("hover-tip");
    if (!tip) return;
    if (!hover) {
      tip.hidden = true;
      return;
    }
    const world = toWorld(hover.sx, hover.sy);
    if (!world || !data.room || !pointInPolygon(world.x, world.y, data.room.outline)) {
      tip.hidden = true;
      return;
    }
    const point = nearestPoint(world);
    let html = "";
    if (point) {
      html = `<strong>${point.median_dbm.toFixed(1)} dBm</strong> · about ${pct(point.median_dbm)} % measured<br>${point.x.toFixed(2)} m, ${point.y.toFixed(2)} m · std ${point.std_db.toFixed(1)} dB · ${point.samples} samples`;
    } else {
      const sample = sampleHeat(world);
      if (!sample) {
        tip.hidden = true;
        return;
      }
      if (sample.unknown) {
        html = `${world.x.toFixed(2)} m, ${world.y.toFixed(2)} m<br><span class="muted">no data — beyond the ${data.heat?.max_gap_m ?? "?"} m limit</span>`;
      } else {
        const err = data.heat?.typical_error_db;
        html = `${world.x.toFixed(2)} m, ${world.y.toFixed(2)} m<br><strong>${sample.value.toFixed(1)} dBm</strong> estimated${err ? ` ± ${err.toFixed(1)} dB` : ""}`;
      }
    }
    tip.innerHTML = html;
    tip.hidden = false;
    tip.style.left = `${hover.sx}px`;
    tip.style.top = `${hover.sy}px`;
  }

  // ---------- pointer ----------

  function localPoint(event) {
    const rect = canvas.getBoundingClientRect();
    return { sx: event.clientX - rect.left, sy: event.clientY - rect.top };
  }

  canvas.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    const { sx, sy } = localPoint(event);
    drag = { sx, sy, ox: view.ox, oy: view.oy, moved: false };
    if (mode === "obstacle" && space === "image") {
      const world = toWorld(sx, sy);
      drag.obstacleStart = world;
    }
    canvas.setPointerCapture(event.pointerId);
  });

  canvas.addEventListener("pointermove", (event) => {
    const { sx, sy } = localPoint(event);
    if (drag) {
      const dx = sx - drag.sx;
      const dy = sy - drag.sy;
      if (Math.hypot(dx, dy) > 3) drag.moved = true;
      if (drag.moved && mode !== "obstacle") {
        view.ox = drag.ox + dx;
        view.oy = drag.oy + dy;
        canvas.classList.add("is-panning");
        draw();
        return;
      }
      if (drag.moved && mode === "obstacle" && drag.obstacleStart) {
        draw();
        const start = toScreen(drag.obstacleStart.x, drag.obstacleStart.y);
        ctx.save();
        ctx.setLineDash([4, 3]);
        ctx.strokeStyle = "#5a6876";
        ctx.strokeRect(start[0], start[1], sx - start[0], sy - start[1]);
        ctx.restore();
        return;
      }
    }
    hover = { sx, sy };
    drawHover();
  });

  canvas.addEventListener("pointerup", (event) => {
    const { sx, sy } = localPoint(event);
    const wasPanning = drag?.moved && mode !== "obstacle";
    const obstacleStart = drag?.obstacleStart;
    drag = null;
    canvas.classList.remove("is-panning");
    if (wasPanning) return;

    const world = toWorld(sx, sy);
    if (!world) return;

    if (mode === "obstacle" && space === "image" && obstacleStart) {
      const x = Math.min(obstacleStart.x, world.x);
      const y = Math.min(obstacleStart.y, world.y);
      const w = Math.abs(world.x - obstacleStart.x);
      const h = Math.abs(world.y - obstacleStart.y);
      if (w > 4 && h > 4) {
        traceObstacles.push({ x, y, w, h });
        notify("onTraceUpdate", { points: tracePoints, obstacles: traceObstacles });
      }
      draw();
      return;
    }

    if (mode === "pin") {
      if (data.room && pointInPolygon(world.x, world.y, data.room.outline)) {
        notify("onPin", { x: world.x, y: world.y });
      } else {
        notify("onInvalid", "Click inside the room outline.");
      }
      return;
    }
    if (mode === "tx") {
      if (data.room && pointInPolygon(world.x, world.y, data.room.outline)) {
        notify("onTx", { x: world.x, y: world.y });
      } else {
        notify("onInvalid", "Click inside the room outline.");
      }
      return;
    }
    if (mode === "trace" && space === "image") {
      tracePoints.push({ x: world.x, y: world.y });
      notify("onTraceUpdate", { points: tracePoints, obstacles: traceObstacles });
      draw();
      return;
    }
    if (mode === "scale" && space === "image") {
      scalePoints.push({ x: world.x, y: world.y });
      if (scalePoints.length > 2) scalePoints = scalePoints.slice(-2);
      if (scalePoints.length === 2) {
        notify("onScale", { p1: scalePoints[0], p2: scalePoints[1] });
      }
      draw();
    }
  });

  canvas.addEventListener("pointercancel", () => {
    drag = null;
    canvas.classList.remove("is-panning");
  });

  canvas.addEventListener("pointerleave", () => {
    hover = null;
    drawHover();
  });

  canvas.addEventListener(
    "wheel",
    (event) => {
      event.preventDefault();
      const { sx, sy } = localPoint(event);
      const before = toWorld(sx, sy);
      const factor = event.deltaY > 0 ? 0.88 : 1.14;
      view.scale = Math.max(4, Math.min(4000, view.scale * factor));
      const after = toWorld(sx, sy);
      if (before && after) {
        view.ox += (after.x - before.x) * view.scale;
        view.oy -= (after.y - before.y) * view.scale;
      }
      draw();
    },
    { passive: false }
  );

  canvas.addEventListener("dblclick", (event) => {
    event.preventDefault();
    if (mode === "trace") notify("onTraceFinish", { points: tracePoints, obstacles: traceObstacles });
  });

  // ---------- public API ----------

  const api = {
    setData(patch) {
      Object.assign(data, patch);
      if (data.room && !view.fitted) fit();
      if (space === "room") draw();
    },
    setOptions(patch) {
      Object.assign(options, patch);
      if (space === "room") draw();
    },
    setMode(next) {
      mode = next;
      canvas.style.cursor = next === "idle" ? "grab" : "crosshair";
    },
    getMode() {
      return mode;
    },
    setTraceImage(info) {
      space = info ? "image" : "room";
      tracePoints = [];
      traceObstacles = [];
      scalePoints = [];
      if (!info) {
        traceImage = null;
        view.fitted = false;
        draw();
        return;
      }
      const image = new Image();
      image.onload = () => {
        traceImage = { image, width: info.width, height: info.height, url: info.url };
        view.fitted = false;
        fit();
      };
      image.src = info.url;
    },
    setTracePoints(points) {
      tracePoints = points.slice();
      draw();
    },
    clearScalePoints() {
      scalePoints = [];
      draw();
    },
    getTrace() {
      return { points: tracePoints.slice(), obstacles: traceObstacles.slice() };
    },
    undoTracePoint() {
      tracePoints.pop();
      notify("onTraceUpdate", { points: tracePoints, obstacles: traceObstacles });
      draw();
    },
    exitTrace() {
      space = "room";
      traceImage = null;
      tracePoints = [];
      traceObstacles = [];
      scalePoints = [];
      view.fitted = false;
      fit();
    },
    isTracing() {
      return space === "image";
    },
    setSketch(url) {
      if (!url) {
        data.sketchImage = null;
        data.sketchUrl = null;
        worldKey = "";
        draw();
        return;
      }
      if (data.sketchUrl === url) return;
      const image = new Image();
      image.onload = () => {
        data.sketchImage = image;
        data.sketchUrl = url;
        worldKey = "";
        draw();
      };
      image.src = url;
    },
    fit,
    reset,
    resize,
    zoom(factor) {
      view.scale = Math.max(4, Math.min(4000, view.scale * factor));
      draw();
    },
    centerOn(x, y) {
      const [sx, sy] = toScreen(x, y);
      view.ox += width / 2 - sx;
      view.oy += height / 2 - sy;
      draw();
    },
    draw,
  };

  const observer = new ResizeObserver(() => resize());
  observer.observe(wrap);
  resize();
  return api;
}
