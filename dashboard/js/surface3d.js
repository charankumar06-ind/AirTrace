// AirTrace — Offline 3D Signal Surface Renderer (Canvas 2D, no external libs).
// Renders X = room length (m), Y = room width (m), Z = signal strength (dBm).
// Reuses the exact same interpolation and colour scale as the 2D view.

export function createSurface3D(opts) {
  const cam = {
    yaw: -0.68,
    pitch: 0.56,
    zoom: 1.0,
  };

  function resetCamera() {
    cam.yaw = -0.68;
    cam.pitch = 0.56;
    cam.zoom = 1.0;
  }

  function zScaleFactor(heightScale, length, width) {
    const base = Math.max(2.2, Math.min(length, width) * 0.45);
    if (heightScale === "low") return base * 0.6;
    if (heightScale === "medium") return base * 1.0;
    if (heightScale === "high") return base * 1.45;
    return base; // "auto"
  }

  function meshResolution(smoothness, length, width) {
    const maxCells = smoothness === "high" ? 36 : smoothness === "low" ? 16 : 26;
    const aspect = length / Math.max(0.5, width);
    let nx, ny;
    if (aspect >= 1) {
      nx = maxCells;
      ny = Math.max(8, Math.round(maxCells / aspect));
    } else {
      ny = maxCells;
      nx = Math.max(8, Math.round(maxCells * aspect));
    }
    return { nx, ny };
  }

  function dbmToZ(dbm, minDbm, maxDbm, zMax) {
    const t = Math.max(0, Math.min(1, (dbm - minDbm) / Math.max(1, maxDbm - minDbm)));
    return t * zMax;
  }

  function makeProjector(room, zMax, widthPx, heightPx, { topPad = 40, bottomPad = 44 } = {}) {
    const cx = room.length / 2;
    const cy = room.width / 2;
    const cz = zMax * 0.42;
    const span = Math.max(room.length, room.width, zMax * 1.2, 2);
    const availW = Math.max(40, widthPx - 80);
    const availH = Math.max(40, heightPx - topPad - bottomPad);
    const scale = (Math.min(availW, availH) * 0.62 * cam.zoom) / span;

    const cosY = Math.cos(cam.yaw);
    const sinY = Math.sin(cam.yaw);
    const cosP = Math.cos(cam.pitch);
    const sinP = Math.sin(cam.pitch);

    const originX = widthPx / 2;
    const originY = topPad + availH / 2 + zMax * 0.1 * scale;

    return (x, y, z = 0) => {
      const dx = x - cx;
      const dy = y - cy;
      const dz = z - cz;
      const rx = dx * cosY - dy * sinY;
      const ry = dx * sinY + dy * cosY;
      return {
        sx: originX + rx * scale,
        sy: originY + (ry * sinP - dz * cosP) * scale,
        depth: ry * cosP + dz * sinP,
      };
    };
  }

  function draw(ctx, widthPx, heightPx, scene, { chrome = false } = {}) {
    const {
      room,
      points,
      settings,
      network,
      txPos,
      predictAt,
      colorFor,
      rampStops,
      cssVar,
      formatDate,
    } = scene;

    const ink = cssVar("--ink");
    const muted = cssVar("--muted");
    const card = cssVar("--map-card");
    const line = cssVar("--line");
    const accent = cssVar("--accent");

    ctx.clearRect(0, 0, widthPx, heightPx);
    ctx.fillStyle = card;
    ctx.fillRect(0, 0, widthPx, heightPx);

    if (chrome) {
      ctx.fillStyle = ink;
      ctx.font = "700 44px Segoe UI, system-ui, sans-serif";
      ctx.fillText("Wi-Fi signal heatmap (3D)", 72, 62);
      ctx.fillStyle = muted;
      ctx.font = "400 22px Segoe UI, system-ui, sans-serif";
      const subtitle = network
        ? `${network.ssid || "(hidden network)"} · channel ${network.channel ?? "—"} · ${room.length.toFixed(1)} × ${room.width.toFixed(1)} m`
        : "No network chosen";
      ctx.fillText(subtitle, 72, 94);
    }

    if (!room || room.length < 1 || room.width < 1 || !points.length) {
      ctx.fillStyle = muted;
      ctx.font = "600 16px Segoe UI, system-ui, sans-serif";
      ctx.textAlign = "center";
      ctx.fillText("Record at least 1 point to view the 3D surface.", widthPx / 2, heightPx / 2);
      ctx.textAlign = "left";
      return [];
    }

    const zMax = zScaleFactor(settings.heightScale3d, room.length, room.width);
    const proj = makeProjector(room, zMax, widthPx, heightPx, {
      topPad: chrome ? 115 : 28,
      bottomPad: chrome ? 115 : 32,
    });

    // 1. Floor outline & 1 m grid
    const corners = [
      proj(0, 0, 0),
      proj(room.length, 0, 0),
      proj(room.length, room.width, 0),
      proj(0, room.width, 0),
    ];
    ctx.beginPath();
    corners.forEach((p, i) => (i === 0 ? ctx.moveTo(p.sx, p.sy) : ctx.lineTo(p.sx, p.sy)));
    ctx.closePath();
    ctx.fillStyle = cssVar("--bg");
    ctx.fill();
    ctx.strokeStyle = line;
    ctx.lineWidth = chrome ? 2.5 : 1.5;
    ctx.stroke();

    ctx.save();
    ctx.strokeStyle = line;
    ctx.globalAlpha = 0.45;
    ctx.lineWidth = 1;
    const step = Math.max(room.length, room.width) > 16 ? 2 : 1;
    for (let x = step; x < room.length; x += step) {
      const a = proj(x, 0, 0);
      const b = proj(x, room.width, 0);
      ctx.beginPath();
      ctx.moveTo(a.sx, a.sy);
      ctx.lineTo(b.sx, b.sy);
      ctx.stroke();
    }
    for (let y = step; y < room.width; y += step) {
      const a = proj(0, y, 0);
      const b = proj(room.length, y, 0);
      ctx.beginPath();
      ctx.moveTo(a.sx, a.sy);
      ctx.lineTo(b.sx, b.sy);
      ctx.stroke();
    }
    ctx.restore();

    // 2. Vertical Z-axis reference at back-left corner (0, room.width)
    const zAxisBase = proj(0, room.width, 0);
    const zAxisTop = proj(0, room.width, zMax);
    ctx.strokeStyle = muted;
    ctx.lineWidth = chrome ? 2 : 1.2;
    ctx.beginPath();
    ctx.moveTo(zAxisBase.sx, zAxisBase.sy);
    ctx.lineTo(zAxisTop.sx, zAxisTop.sy);
    ctx.stroke();

    ctx.fillStyle = muted;
    ctx.font = chrome ? "600 18px Segoe UI, system-ui, sans-serif" : "600 11px Segoe UI, system-ui, sans-serif";
    ctx.textAlign = "right";
    for (const frac of [0, 0.5, 1]) {
      const dbm = Math.round(settings.min + frac * (settings.max - settings.min));
      const pt = proj(0, room.width, frac * zMax);
      ctx.beginPath();
      ctx.moveTo(pt.sx - 5, pt.sy);
      ctx.lineTo(pt.sx, pt.sy);
      ctx.stroke();
      ctx.fillText(`${dbm} dBm`, pt.sx - 8, pt.sy + 4);
    }

    // X and Y floor axis labels
    ctx.textAlign = "center";
    const xMid = proj(room.length / 2, 0, 0);
    ctx.fillText(`${room.length.toFixed(1)} m (Length)`, xMid.sx, xMid.sy + (chrome ? 28 : 18));
    const yMid = proj(room.length, room.width / 2, 0);
    ctx.fillText(`${room.width.toFixed(1)} m (Width)`, yMid.sx + (chrome ? 28 : 14), yMid.sy + (chrome ? 22 : 14));
    ctx.textAlign = "left";

    // 3. Build interpolated 3D surface mesh
    const { nx, ny } = meshResolution(settings.smoothness3d, room.length, room.width);
    const dx = room.length / nx;
    const dy = room.width / ny;

    const grid = [];
    for (let iy = 0; iy <= ny; iy += 1) {
      const row = [];
      const y = iy * dy;
      for (let ix = 0; ix <= nx; ix += 1) {
        const x = ix * dx;
        const pred = predictAt(x, y);
        const dbm = pred ? pred.value : null;
        const std = pred ? pred.std : 10;
        const z = dbm === null ? null : dbmToZ(dbm, settings.min, settings.max, zMax);
        const p = z === null ? null : proj(x, y, z);
        row.push({ x, y, dbm, std, z, p });
      }
      grid.push(row);
    }

    const quads = [];
    for (let iy = 0; iy < ny; iy += 1) {
      for (let ix = 0; ix < nx; ix += 1) {
        const a = grid[iy][ix];
        const b = grid[iy][ix + 1];
        const c = grid[iy + 1][ix + 1];
        const d = grid[iy + 1][ix];
        if (!a.p || !b.p || !c.p || !d.p) continue;
        const avgDbm = (a.dbm + b.dbm + c.dbm + d.dbm) / 4;
        const avgStd = (a.std + b.std + c.std + d.std) / 4;
        const depth = (a.p.depth + b.p.depth + c.p.depth + d.p.depth) / 4;
        // Simple slope shading for 3D depth perception
        const slope = (b.z - a.z) * 0.4 + (d.z - a.z) * 0.4;
        const shade = Math.max(0.78, Math.min(1.16, 0.96 + slope * 0.14));
        // Uncertainty as surface transparency (low std = solid, high std = translucent)
        const alpha = Math.max(0.28, Math.min(0.94, 0.98 - Math.max(0, avgStd - 1.5) * 0.08));
        quads.push({ a, b, c, d, avgDbm, depth, shade, alpha });
      }
    }

    // Painter's algorithm: draw farthest quads first
    quads.sort((q1, q2) => q2.depth - q1.depth);

    for (const q of quads) {
      const rgb = colorFor(q.avgDbm);
      const r = Math.min(255, Math.round(rgb[0] * q.shade));
      const g = Math.min(255, Math.round(rgb[1] * q.shade));
      const b = Math.min(255, Math.round(rgb[2] * q.shade));
      ctx.beginPath();
      ctx.moveTo(q.a.p.sx, q.a.p.sy);
      ctx.lineTo(q.b.p.sx, q.b.p.sy);
      ctx.lineTo(q.c.p.sx, q.c.p.sy);
      ctx.lineTo(q.d.p.sx, q.d.p.sy);
      ctx.closePath();
      ctx.fillStyle = `rgba(${r},${g},${b},${q.alpha.toFixed(2)})`;
      ctx.fill();
      if (settings.wireframe3d) {
        ctx.strokeStyle = "rgba(15, 23, 42, 0.28)";
        ctx.lineWidth = 0.8;
        ctx.stroke();
      } else {
        // Hairline stroke prevents sub-pixel gaps between quads
        ctx.strokeStyle = `rgba(${r},${g},${b},0.35)`;
        ctx.lineWidth = 0.6;
        ctx.stroke();
      }
    }

    // 4. Real measured-point pins (sorted back-to-front)
    const hitTargets = [];
    if (settings.pins3d) {
      const pins = points
        .map((pt) => {
          const z = dbmToZ(pt.dbm, settings.min, settings.max, zMax);
          const top = proj(pt.x, pt.y, z);
          const base = proj(pt.x, pt.y, 0);
          return { pt, top, base };
        })
        .sort((p1, p2) => p2.top.depth - p1.top.depth);

      for (const item of pins) {
        const { pt, top, base } = item;
        ctx.strokeStyle = ink;
        ctx.globalAlpha = 0.55;
        ctx.lineWidth = chrome ? 2.2 : 1.5;
        ctx.beginPath();
        ctx.moveTo(base.sx, base.sy);
        ctx.lineTo(top.sx, top.sy);
        ctx.stroke();
        ctx.globalAlpha = 1;

        const rgb = colorFor(pt.dbm);
        const radius = chrome ? 9 : 6;
        ctx.beginPath();
        ctx.arc(top.sx, top.sy, radius, 0, Math.PI * 2);
        ctx.fillStyle = `rgb(${rgb[0]},${rgb[1]},${rgb[2]})`;
        ctx.fill();
        ctx.lineWidth = chrome ? 3 : 2;
        ctx.strokeStyle = ink;
        ctx.stroke();

        hitTargets.push({ sx: top.sx, sy: top.sy, r: radius + 6, point: pt });
      }
    }

    // 5. Router / TX beacon marker on floor
    if (txPos) {
      const rxClamped = Math.max(-1.5, Math.min(room.length + 1.5, txPos.x));
      const ryClamped = Math.max(-1.5, Math.min(room.width + 1.5, txPos.y));
      const rpBase = proj(rxClamped, ryClamped, 0);
      const rpTop = proj(rxClamped, ryClamped, zMax * 0.25);
      ctx.save();
      ctx.strokeStyle = accent;
      ctx.lineWidth = chrome ? 3 : 2;
      if (txPos.estimated) ctx.setLineDash([4, 4]);
      ctx.beginPath();
      ctx.moveTo(rpBase.sx, rpBase.sy);
      ctx.lineTo(rpTop.sx, rpTop.sy);
      ctx.stroke();
      ctx.beginPath();
      ctx.arc(rpTop.sx, rpTop.sy, chrome ? 10 : 7, 0, Math.PI * 2);
      ctx.fillStyle = accent;
      ctx.fill();
      ctx.strokeStyle = card;
      ctx.lineWidth = 2;
      ctx.stroke();
      ctx.fillStyle = ink;
      ctx.font = chrome ? "700 16px Segoe UI, system-ui, sans-serif" : "700 11px Segoe UI, system-ui, sans-serif";
      ctx.fillText(txPos.estimated ? "Est. AP" : "AP/TX", rpTop.sx + 9, rpTop.sy + 4);
      ctx.restore();
    }

    if (chrome) {
      const stops = rampStops();
      const left = 72;
      const barW = 440;
      const gradient = ctx.createLinearGradient(left, 0, left + barW, 0);
      stops.forEach((stop, index) => {
        gradient.addColorStop(index / (stops.length - 1), `rgb(${stop.color.join(",")})`);
      });
      ctx.fillStyle = gradient;
      ctx.fillRect(left, heightPx - 80, barW, 16);
      ctx.fillStyle = muted;
      ctx.font = "500 17px Segoe UI, system-ui, sans-serif";
      ctx.fillText(`${Math.round(stops[0].value)} dBm`, left, heightPx - 44);
      ctx.textAlign = "right";
      ctx.fillText(`${Math.round(stops[stops.length - 1].value)} dBm`, left + barW, heightPx - 44);
      ctx.textAlign = "left";
      const rel = settings.stretchScale ? "Relative colours · " : "";
      ctx.fillText(`${rel}● Measured   ░ Predicted`, left + barW + 28, heightPx - 64);
      ctx.textAlign = "right";
      ctx.fillText(`${points.filter((p) => !p.missing).length} points · ${formatDate()}`, widthPx - 64, heightPx - 44);
      ctx.textAlign = "left";
    }

    return hitTargets;
  }

  return {
    cam,
    resetCamera,
    draw,
    orbit(dx, dy) {
      cam.yaw += dx * 0.0085;
      cam.pitch = Math.max(0.18, Math.min(1.42, cam.pitch + dy * 0.0075));
    },
    zoomBy(factor) {
      cam.zoom = Math.max(0.5, Math.min(2.6, cam.zoom * factor));
    },
  };
}
