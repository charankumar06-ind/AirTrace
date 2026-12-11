// AirTrace v8 (Final) — Router-Anchored Physical Trend + Simple Kriging on Residuals
// Pure JS, offline, zero dependencies.

export const COLOUR_STOPS = [
  { value: -90, color: [215, 48, 39] },   // #d73027
  { value: -80, color: [244, 109, 67] },  // #f46d43
  { value: -70, color: [253, 174, 97] },  // #fdae61
  { value: -65, color: [254, 224, 139] }, // #fee08b
  { value: -60, color: [166, 217, 106] }, // #a6d96a
  { value: -50, color: [102, 189, 99] },  // #66bd63
  { value: -40, color: [26, 152, 80] },   // #1a9850
  { value: -30, color: [26, 152, 80] },   // #1a9850
];

export function colourStopsFor(stretchRange = null) {
  if (stretchRange && stretchRange.max - stretchRange.min >= 3) {
    const { min, max } = stretchRange;
    const span = max - min;
    return [
      { value: min, color: [215, 48, 39] },
      { value: min + span * 0.17, color: [244, 109, 67] },
      { value: min + span * 0.35, color: [253, 174, 97] },
      { value: min + span * 0.50, color: [254, 224, 139] },
      { value: min + span * 0.65, color: [166, 217, 106] },
      { value: min + span * 0.83, color: [102, 189, 99] },
      { value: max, color: [26, 152, 80] },
    ];
  }
  return COLOUR_STOPS;
}

// Single colour mapping used by 2D, 3D, markers, legend, PNG, and summary
export function colour(dbm, stretchRange = null) {
  const stops = colourStopsFor(stretchRange);
  if (dbm <= stops[0].value) return stops[0].color;
  if (dbm >= stops[stops.length - 1].value) return stops[stops.length - 1].color;
  for (let i = 1; i < stops.length; i += 1) {
    if (dbm <= stops[i].value) {
      const a = stops[i - 1];
      const b = stops[i];
      const t = (dbm - a.value) / Math.max(1e-6, b.value - a.value);
      return a.color.map((c, idx) => Math.round(c + (b.color[idx] - c) * t));
    }
  }
  return stops[stops.length - 1].color;
}

export const WALL_LOSS_DB = {
  drywall: 3,
  brick: 6,
  concrete: 10,
  glass: 2,
  metal: 12,
};

export function wallLossTotal(count, type) {
  const c = Math.max(0, Number(count) || 0);
  const per = WALL_LOSS_DB[type] ?? 3;
  return Math.min(30, c * per);
}

function dist(ax, ay, bx, by) {
  return Math.hypot(ax - bx, ay - by);
}

// 2D segment intersection for multi-room wall lines
function segmentsIntersect(ax, ay, bx, by, cx, cy, dx, dy) {
  const ccw = (p1x, p1y, p2x, p2y, p3x, p3y) =>
    (p3y - p1y) * (p2x - p1x) > (p2y - p1y) * (p3x - p1x);
  return (
    ccw(ax, ay, cx, cy, dx, dy) !== ccw(bx, by, cx, cy, dx, dy) &&
    ccw(ax, ay, bx, by, cx, cy) !== ccw(ax, ay, bx, by, dx, dy)
  );
}

export function wallLossAlongPath(tx, ty, x, y, walls, baseWallCount, baseWallType) {
  let loss = wallLossTotal(baseWallCount, baseWallType);
  if (Array.isArray(walls) && walls.length) {
    for (const w of walls) {
      if (segmentsIntersect(tx, ty, x, y, w.x1, w.y1, w.x2, w.y2)) {
        loss += WALL_LOSS_DB[w.type] ?? 3;
      }
    }
  }
  return Math.min(30, loss);
}

function solveLinear(A, b) {
  const n = b.length;
  const M = A.map((row, i) => [...row, b[i]]);
  for (let col = 0; col < n; col += 1) {
    let pivot = col;
    let best = Math.abs(M[col][col]);
    for (let r = col + 1; r < n; r += 1) {
      if (Math.abs(M[r][col]) > best) {
        best = Math.abs(M[r][col]);
        pivot = r;
      }
    }
    if (best < 1e-10) return null;
    if (pivot !== col) {
      const tmp = M[col];
      M[col] = M[pivot];
      M[pivot] = tmp;
    }
    const diag = M[col][col];
    for (let j = col; j <= n; j += 1) M[col][j] /= diag;
    for (let r = 0; r < n; r += 1) {
      if (r === col) continue;
      const factor = M[r][col];
      if (factor === 0) continue;
      for (let j = col; j <= n; j += 1) {
        M[r][j] -= factor * M[col][j];
      }
    }
  }
  return M.map((row) => row[n]);
}

// Least-squares router position estimator for "I don't know" (requires 4+ points)
export function estimateRouterPosition(points, room, settings) {
  const valid = points.filter((p) => !p.missing && Number.isFinite(p.dbm));
  if (valid.length < 4) {
    return { x: room.length / 2, y: room.width / 2, estimated: false, confidenceRadius: null };
  }
  const n = Number(settings.pathLossN) || 3.0;
  const p0 = Number(settings.p0Dbm) || -40;
  const wLoss = wallLossTotal(settings.wallCount, settings.wallType);
  const pad = Math.max(room.length, room.width) * 0.6;

  let best = { x: room.length / 2, y: room.width / 2, err: Infinity };
  const steps = 16;
  for (let ix = 0; ix <= steps; ix += 1) {
    const tx = -pad + (ix / steps) * (room.length + 2 * pad);
    for (let iy = 0; iy <= steps; iy += 1) {
      const ty = -pad + (iy / steps) * (room.width + 2 * pad);
      let err = 0;
      for (const p of valid) {
        const d = Math.max(1.0, dist(p.x, p.y, tx, ty));
        const pred = p0 - 10 * n * Math.log10(d) - wLoss;
        err += (p.dbm - pred) ** 2;
      }
      if (err < best.err) best = { x: tx, y: ty, err };
    }
  }
  let step = Math.max(room.length, room.width) * 0.1;
  for (let iter = 0; iter < 14; iter += 1) {
    let improved = false;
    for (const [dx, dy] of [[1, 0], [-1, 0], [0, 1], [0, -1]]) {
      const tx = best.x + dx * step;
      const ty = best.y + dy * step;
      let err = 0;
      for (const p of valid) {
        const d = Math.max(1.0, dist(p.x, p.y, tx, ty));
        const pred = p0 - 10 * n * Math.log10(d) - wLoss;
        err += (p.dbm - pred) ** 2;
      }
      if (err < best.err) {
        best = { x: tx, y: ty, err };
        improved = true;
      }
    }
    if (!improved) step *= 0.5;
  }
  const rmse = Math.sqrt(best.err / valid.length);
  const confidenceRadius = Math.max(1.2, Math.min(Math.max(room.length, room.width) * 0.45, rmse * 0.8));
  return { x: best.x, y: best.y, estimated: true, confidenceRadius };
}

export function resolveRouterPosition(routerConfig, room, points, settings) {
  if (!routerConfig) return { x: room.length / 2, y: room.width / 2, estimated: false };
  if (routerConfig.mode === "click" || routerConfig.mode === "coords" || routerConfig.mode === "inside") {
    return {
      x: Number.isFinite(Number(routerConfig.x)) ? Number(routerConfig.x) : 1.0,
      y: Number.isFinite(Number(routerConfig.y)) ? Number(routerConfig.y) : 1.0,
      estimated: false,
    };
  }
  if (routerConfig.mode === "outside") {
    const d = Math.max(0.5, Number(routerConfig.outsideDist) || 3);
    const side = routerConfig.outsideSide || "N";
    if (side === "N") return { x: room.length / 2, y: room.width + d, estimated: false, side, outsideDist: d };
    if (side === "S") return { x: room.length / 2, y: -d, estimated: false, side, outsideDist: d };
    if (side === "E") return { x: room.length + d, y: room.width / 2, estimated: false, side, outsideDist: d };
    return { x: -d, y: room.width / 2, estimated: false, side, outsideDist: d };
  }
  return estimateRouterPosition(points, room, settings);
}

// Robust constrained least squares for P0 in [-60, -20], n in [2.0, 5.0], W in [0, 30]
// Defaults: P0 = -32, n = 3.5, W = 0 until Auto-fit has >= 3 points at different distances with >= 3 dB spread
export function fitTrendParams(points, txPos, walls, settings) {
  const valid = points.filter((p) => !p.missing && !p.noReliableSignal && Number.isFinite(p.dbm));
  const baseW = wallLossTotal(settings.wallCount, settings.wallType);
  let n = Math.max(2.0, Math.min(5.0, Number(settings.pathLossN) || 3.5));
  let p0 = Math.max(-60, Math.min(-20, Number(settings.p0Dbm) || -32));
  let notEnoughVariation = false;
  let degenerate = false;

  if (valid.length < 3) {
    return { n, p0, wLoss: baseW, degenerate: valid.length > 0, notEnoughVariation: false };
  }

  const logDs = valid.map((p) => Math.log10(Math.max(1.0, dist(p.x, p.y, txPos.x, txPos.y))));
  const ys = valid.map((p) => p.dbm + wallLossAlongPath(txPos.x, txPos.y, p.x, p.y, walls, settings.wallCount, settings.wallType));
  const logSpan = Math.max(...logDs) - Math.min(...logDs);
  const rawSpread = Math.max(...valid.map((p) => p.dbm)) - Math.min(...valid.map((p) => p.dbm));

  if (rawSpread < 3.0) {
    notEnoughVariation = true;
    degenerate = true;
    return { n: 3.5, p0: -32, wLoss: baseW, degenerate, notEnoughVariation };
  }

  if (logSpan < 0.15) {
    degenerate = true;
    return { n: 3.5, p0: -32, wLoss: baseW, degenerate, notEnoughVariation: false };
  }

  if (settings.autoFitN || settings.autoFitP0) {
    const mx = logDs.reduce((a, b) => a + b, 0) / logDs.length;
    const my = ys.reduce((a, b) => a + b, 0) / ys.length;
    let num = 0;
    let den = 0;
    for (let i = 0; i < logDs.length; i += 1) {
      num += (logDs[i] - mx) * (ys[i] - my);
      den += (logDs[i] - mx) ** 2;
    }
    if (den > 1e-4 && settings.autoFitN) {
      const slope = num / den; // slope = -10 * n
      n = Math.max(2.0, Math.min(5.0, -slope / 10));
    }
    if (settings.autoFitP0) {
      p0 = Math.max(-60, Math.min(-20, my + 10 * n * mx));
    }
  }
  return { n, p0, wLoss: baseW, degenerate: false, notEnoughVariation: false };
}

function fitVariogram(residuals, points, room, settings) {
  const sigma = Math.max(1.0, Number(settings.shadowSigma) || 4.0);
  const nugget = sigma * sigma * 0.35;
  const meanR = residuals.reduce((a, b) => a + b, 0) / Math.max(1, residuals.length);
  const sampleVar =
    residuals.reduce((a, b) => a + (b - meanR) ** 2, 0) / Math.max(1, residuals.length - 1);
  const sill = Math.max(nugget + 2.0, sampleVar || sigma * sigma);
  const diag = Math.hypot(room.length, room.width);
  let range = Math.max(2.0, diag * 0.35);

  if (points.length >= 6) {
    const pairs = [];
    for (let i = 0; i < points.length; i += 1) {
      for (let j = i + 1; j < points.length; j += 1) {
        const h = dist(points[i].x, points[i].y, points[j].x, points[j].y);
        const g = 0.5 * (residuals[i] - residuals[j]) ** 2;
        if (h > 0.2) pairs.push({ h, g });
      }
    }
    if (pairs.length >= 5) {
      pairs.sort((a, b) => a.h - b.h);
      const target = nugget + 0.63 * (sill - nugget);
      const hit = pairs.find((p) => p.g >= target);
      if (hit) range = Math.max(1.8, Math.min(diag * 0.65, hit.h));
    }
  }
  return { nugget, sill, range, kind: settings.variogram === "gaussian" ? "gaussian" : "exponential" };
}

function covariance(h, v) {
  if (h <= 1e-6) return v.sill;
  const c1 = Math.max(0.5, v.sill - v.nugget);
  if (v.kind === "gaussian") {
    return c1 * Math.exp(-((h / v.range) ** 2));
  }
  return c1 * Math.exp(-h / v.range);
}

export function buildEstimator(points, room, routerConfig, walls, settings) {
  const valid = points.filter((p) => !p.missing && Number.isFinite(p.dbm));
  const missing = points.filter((p) => p.missing);
  const txPos = resolveRouterPosition(routerConfig, room, valid, settings);
  const trend = fitTrendParams(valid, txPos, walls, settings);

  const trendAt = (x, y) => {
    const d = Math.max(1.0, dist(x, y, txPos.x, txPos.y));
    const w = wallLossAlongPath(txPos.x, txPos.y, x, y, walls, settings.wallCount, settings.wallType);
    return trend.p0 - 10 * trend.n * Math.log10(d) - w;
  };

  const requestedMethod = settings.method || "auto";
  const lowPointFallback = valid.length >= 1 && valid.length < 6;
  const activeMethod =
    requestedMethod === "rbf" ? "rbf" : valid.length >= 3 ? "kriging" : "physical";

  const measuredRange = Math.max(2.5, Math.min(8.0, Math.hypot(room.length, room.width) * 0.25));

  // Simple Kriging (zero-mean GP) on residuals -> falls back strictly to physical model far from points
  let krigingData = null;
  if (activeMethod === "kriging" && valid.length >= 3) {
    const residuals = valid.map((p) => p.dbm - trendAt(p.x, p.y));
    const variogram = fitVariogram(residuals, valid, room, settings);
    const m = valid.length;
    const C = Array.from({ length: m }, (_, i) =>
      Array.from({ length: m }, (__, j) =>
        i === j ? variogram.sill : covariance(dist(valid[i].x, valid[i].y, valid[j].x, valid[j].y), variogram),
      ),
    );
    krigingData = { residuals, variogram, C, m };
  }

  // RBF on residuals
  let rbfData = null;
  if (activeMethod === "rbf" && valid.length >= 2) {
    const m = valid.length;
    const eps = Math.max(1.5, Math.min(room.length, room.width) * 0.3);
    const A = Array.from({ length: m }, (_, i) =>
      Array.from({ length: m }, (__, j) => {
        const h = dist(valid[i].x, valid[i].y, valid[j].x, valid[j].y);
        return Math.exp(-((h / eps) ** 2)) + (i === j ? 0.08 : 0);
      }),
    );
    const weights = solveLinear(A, valid.map((p) => p.dbm - trendAt(p.x, p.y)));
    if (weights) rbfData = { weights, eps };
  }

  function nearestMissingDist(x, y) {
    let minD = Infinity;
    for (const mp of missing) {
      const d = dist(x, y, mp.x, mp.y);
      if (d < minD) minD = d;
    }
    return minD;
  }

  function predict(x, y) {
    if (!valid.length) return null;
    if (nearestMissingDist(x, y) < 0.45) return null;

    let nearest = Infinity;
    for (const p of valid) {
      const d = dist(x, y, p.x, p.y);
      if (d < nearest) nearest = d;
      if (d < 0.08) {
        return {
          value: Math.max(-95, Math.min(-30, p.dbm)),
          std: 0.5,
          nearest: d,
          predictedOnly: false,
        };
      }
    }

    const predictedOnly = nearest > measuredRange;
    const baseTrend = trendAt(x, y);

    if (activeMethod === "kriging" && krigingData) {
      const { residuals, variogram, C, m } = krigingData;
      const k = Array(m).fill(0);
      for (let i = 0; i < m; i += 1) {
        k[i] = covariance(dist(x, y, valid[i].x, valid[i].y), variogram);
      }
      const w = solveLinear(C, k);
      if (w) {
        let resEst = 0;
        let covDot = 0;
        for (let i = 0; i < m; i += 1) {
          resEst += w[i] * residuals[i];
          covDot += w[i] * k[i];
        }
        const variance = Math.max(0.25, variogram.sill - covDot);
        const value = Math.max(-95, Math.min(-30, baseTrend + resEst));
        return { value, std: Math.sqrt(variance), nearest, predictedOnly };
      }
    }

    if (activeMethod === "rbf" && rbfData) {
      let resEst = 0;
      for (let i = 0; i < valid.length; i += 1) {
        const h = dist(x, y, valid[i].x, valid[i].y);
        resEst += rbfData.weights[i] * Math.exp(-((h / rbfData.eps) ** 2));
      }
      const value = Math.max(-95, Math.min(-30, baseTrend + resEst));
      const std = Math.min(12, 1.5 + nearest * 1.1);
      return { value, std, nearest, predictedOnly };
    }

    // Physical model + smooth decayed residual when < 3 points
    let wSum = 0;
    let rSum = 0;
    const decay = Math.max(2.0, Math.min(6.0, measuredRange));
    for (const p of valid) {
      const d = dist(x, y, p.x, p.y);
      const wt = Math.exp(-d / decay);
      wSum += wt;
      rSum += wt * (p.dbm - trendAt(p.x, p.y));
    }
    const resEst = wSum > 0 ? (rSum / (wSum + 0.5)) : 0;
    const value = Math.max(-95, Math.min(-30, baseTrend + resEst));
    const std = Math.min(14, 2.0 + nearest * 1.2);
    return { value, std, nearest, predictedOnly };
  }

  // Goodness of fit: RMSE & LOOCV
  let rmse = null;
  let loocv = null;
  let rating = null;
  if (valid.length >= 2) {
    let sqErr = 0;
    let loocvSq = 0;
    for (let i = 0; i < valid.length; i += 1) {
      const p = valid[i];
      const fitVal = Math.max(-95, Math.min(-30, trendAt(p.x, p.y)));
      sqErr += (p.dbm - fitVal) ** 2;

      const others = valid.filter((_, idx) => idx !== i);
      const subTrend = fitTrendParams(others, txPos, walls, settings);
      const d = Math.max(1.0, dist(p.x, p.y, txPos.x, txPos.y));
      const w = wallLossAlongPath(txPos.x, txPos.y, p.x, p.y, walls, settings.wallCount, settings.wallType);
      const predVal = Math.max(-95, Math.min(-30, subTrend.p0 - 10 * subTrend.n * Math.log10(d) - w));
      loocvSq += (p.dbm - predVal) ** 2;
    }
    rmse = Math.sqrt(sqErr / valid.length);
    loocv = Math.sqrt(loocvSq / valid.length);
    rating = loocv < 3 ? "Excellent" : loocv < 5 ? "Good" : loocv < 7 ? "Fair" : "Poor";
  }

  // Room coverage confidence
  let meanStd = 10;
  if (valid.length >= 1) {
    const gx = 10;
    const gy = 8;
    let sumStd = 0;
    let cnt = 0;
    for (let ix = 0; ix < gx; ix += 1) {
      const x = ((ix + 0.5) / gx) * room.length;
      for (let iy = 0; iy < gy; iy += 1) {
        const y = ((iy + 0.5) / gy) * room.width;
        const p = predict(x, y);
        sumStd += p ? p.std : 10;
        cnt += 1;
      }
    }
    meanStd = cnt ? sumStd / cnt : 10;
  }
  const targetStd = Math.max(1.5, Number(settings.targetStd) || 3.0);
  const coverageConfidence = valid.length
    ? Math.round(Math.max(5, Math.min(99, 100 * Math.exp(-Math.max(0, meanStd - targetStd * 0.6) / 6.5))))
    : 0;

  return {
    activeMethod,
    lowPointFallback,
    txPos,
    trend,
    trendAt,
    variogram: krigingData?.variogram || null,
    rmse,
    loocv,
    rating,
    meanStd,
    coverageConfidence,
    measuredRange,
    predict,
  };
}

// Suggest next point: first 3 distinct distances from router (near ~2m, mid, far) in different directions, then highest uncertainty
export function suggestNextPoint(points, room, preset, routerConfig, estimator, settings) {
  const targetStd = Math.max(1.5, Number(settings.targetStd) || 3.0);
  if (points.length >= 16 || (points.length >= 6 && estimator.meanStd < targetStd)) {
    return { done: true, reason: "Map is reliable. You can finish." };
  }

  const tx = resolveRouterPosition(routerConfig, room, points, settings);
  const snap = (x, y) => {
    const cx = Math.max(0.2, Math.min(room.length - 0.2, x));
    const cy = Math.max(0.2, Math.min(room.width - 0.2, y));
    if (settings.free) return { x: cx, y: cy };
    const c = Math.max(0, Math.min(Math.ceil(room.length / preset) - 1, Math.floor(cx / preset)));
    const r = Math.max(0, Math.min(Math.ceil(room.width / preset) - 1, Math.floor(cy / preset)));
    return {
      x: Math.min(room.length - 0.1, (c + 0.5) * preset),
      y: Math.min(room.width - 0.1, (r + 0.5) * preset),
    };
  };

  // Find max possible distance inside room from router
  const corners = [
    [0.4, 0.4],
    [room.length - 0.4, 0.4],
    [room.length - 0.4, room.width - 0.4],
    [0.4, room.width - 0.4],
  ];
  const maxD = Math.max(...corners.map(([cx, cy]) => dist(tx.x, tx.y, cx, cy)));

  // First 3 points: near (~2 m), mid (~0.45 * maxD), far (~0.85 * maxD) in spread directions
  if (points.length < 3) {
    const targets = [Math.min(2.2, maxD * 0.25), maxD * 0.5, maxD * 0.85];
    const targetD = targets[points.length];
    let bestCand = null;
    let bestScore = Infinity;
    const cols = Math.max(1, Math.ceil(room.length / preset));
    const rows = Math.max(1, Math.ceil(room.width / preset));
    for (let c = 0; c < cols; c += 1) {
      for (let r = 0; r < rows; r += 1) {
        const pt = snap((c + 0.5) * preset, (r + 0.5) * preset);
        const minSep = points.reduce((m, p) => Math.min(m, dist(p.x, p.y, pt.x, pt.y)), Infinity);
        if (minSep < 1.0) continue;
        const dR = dist(pt.x, pt.y, tx.x, tx.y);
        const score = Math.abs(dR - targetD) - Math.min(minSep, 5.0) * 0.4;
        if (score < bestScore) {
          bestScore = score;
          bestCand = pt;
        }
      }
    }
    if (bestCand) {
      const dR = dist(bestCand.x, bestCand.y, tx.x, tx.y);
      return { done: false, point: bestCand, index: points.length + 1, targetDistance: dR, kind: "distance" };
    }
  }

  // Subsequent points: highest uncertainty with >= 1.0 m separation
  const cols = Math.max(1, Math.ceil(room.length / preset));
  const rows = Math.max(1, Math.ceil(room.width / preset));
  let best = null;
  let bestScore = -1;
  for (let c = 0; c < cols; c += 1) {
    for (let r = 0; r < rows; r += 1) {
      const cx = Math.min(room.length - 0.1, (c + 0.5) * preset);
      const cy = Math.min(room.width - 0.1, (r + 0.5) * preset);
      const minD = points.reduce((m, p) => Math.min(m, dist(p.x, p.y, cx, cy)), Infinity);
      if (minD < 1.0) continue;
      const pred = estimator.predict(cx, cy);
      const score = pred ? pred.std : 12;
      if (score > bestScore) {
        bestScore = score;
        best = { x: cx, y: cy };
      }
    }
  }
  if (!best) return { done: true, reason: "Map is reliable. You can finish." };
  const dR = dist(best.x, best.y, tx.x, tx.y);
  return { done: false, point: best, index: points.length + 1, targetDistance: dR, kind: "uncertainty", std: bestScore };
}

export function summarizeSamples(rawSamples, totalRequested = null, minSamples = 8) {
  const valid = rawSamples
    .map(Number)
    .filter((v) => Number.isFinite(v) && v >= -95 && v <= -20);
  const total = totalRequested ?? rawSamples.length;
  const missed = Math.max(0, total - valid.length);
  const missRate = total > 0 ? missed / total : 1;

  if (valid.length < minSamples) {
    return {
      tooFew: true,
      missing: true,
      noReliableSignal: false,
      weakOrUnstable: true,
      median: null,
      mean: null,
      sigma: 0,
      spread: 0,
      kept: valid.length,
      missed,
    };
  }

  const meanRaw = valid.reduce((a, b) => a + b, 0) / valid.length;
  const varRaw = valid.reduce((a, b) => a + (b - meanRaw) ** 2, 0) / valid.length;
  const sdRaw = Math.sqrt(varRaw);
  const filtered = sdRaw > 0.5 ? valid.filter((v) => Math.abs(v - meanRaw) <= 2 * sdRaw) : valid;
  const used = filtered.length >= minSamples ? filtered : valid;

  const sorted = used.slice().sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  const median = sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
  const mean = used.reduce((a, b) => a + b, 0) / used.length;
  const variance = used.reduce((a, b) => a + (b - mean) ** 2, 0) / used.length;
  const sigma = Math.sqrt(variance);
  const spread = (sorted[sorted.length - 1] - sorted[0]) / 2;

  const noReliableSignal = median < -90;
  const weakOrUnstable = missRate > 0.4;

  return {
    tooFew: false,
    missing: noReliableSignal,
    noReliableSignal,
    weakOrUnstable,
    median: Math.round(median * 10) / 10,
    mean: Math.round(mean * 10) / 10,
    sigma: Math.round(sigma * 100) / 100,
    spread: Math.round(spread * 10) / 10,
    kept: used.length,
    missed,
  };
}
