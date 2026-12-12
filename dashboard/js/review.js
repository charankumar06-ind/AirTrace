// AirTrace — Review Edition (v7).
// Four steps, one room, one Wi-Fi network. Real hardware goes through the
// existing Python backend. Demo Mode is generated in this page and is always
// labelled "Simulated". No value is ever invented for a real point.

import { createSurface3D } from "./surface3d.js";
import {
  buildEstimator,
  colour,
  colourStopsFor,
  resolveRouterPosition,
  suggestNextPoint,
  summarizeSamples,
  wallLossTotal,
} from "./kriging.js";

const $ = (id) => document.getElementById(id);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

const REAL_SOURCE = "ESP32";
const DEMO_SOURCE = "Simulated";
const AUTOSAVE_KEY = "airtrace-v8-autosave";

const DEFAULTS = {
  samples: 15,
  smoothing: 60,
  method: "auto",
  variogram: "exponential",
  wallCount: 0,
  wallType: "drywall",
  pathLossN: 3.5,
  p0Dbm: -32,
  autoFitN: true,
  autoFitP0: true,
  shadowSigma: 4,
  targetStd: 3.0,
  stretchScale: false,
  bothMode: false,
  min: -90,
  max: -30,
  mask: true,
  free: false,
  sketchOpacity: 35,
  baud: 115200,
  heightScale3d: "auto",
  smoothness3d: "medium",
  pins3d: true,
  wireframe3d: false,
};

// Fixed measurement bands, in dBm. These words also appear in the legend.
const BANDS = [
  { key: "poor", word: "Poor", min: -200, max: -85 },
  { key: "weak", word: "Weak", min: -85, max: -75 },
  { key: "fair", word: "Fair", min: -75, max: -65 },
  { key: "good", word: "Good", min: -65, max: -55 },
  { key: "excellent", word: "Excellent", min: -55, max: 0 },
];

const state = {
  step: 1,
  demo: false,
  connected: false,
  port: "",
  scanPorts: [],
  sourceMode: "wifi", // "wifi" | "tx" | "both"
  apMatchMode: "strongest", // "strongest" | "bssid"
  network: null,
  sourceKind: null, // board | laptop | tx | demo
  txConfig: { channel: 6, power: 20, lossPct: null, pps: null, active: false },
  calibratedN: null,
  room: { length: 8, width: 6 },
  unit: "m", // "m" | "ft"
  router: { mode: "click", x: 1.0, y: 1.0, outsideSide: "N", outsideDist: 3 },
  walls: [],
  wallDraw: { active: false, start: null, type: "drywall" },
  preset: 1,
  points: [],
  selected: null,
  suggestion: null,
  showConfidence: false,
  estimator: null,
  live: { rssi: null, raw: null, channel: null, lastFreshAt: 0, misses: 0, band: null, bandAt: 0, lastRenderAt: 0 },
  liveHistory: [], // { ts, rssi }
  sourceConfirmed: false,
  noSignal: false,
  sourceReason: "",
  lastBootCount: 0,
  firmwareVersion: null,
  mixedSources: false,
  rawLogTimer: null,
  lastRawLog: null,
  recording: false,
  settings: { ...DEFAULTS },
  viewMode: "2d", // "2d" | "3d"
  sketch: null,
  ws: null,
  wsTimer: null,
  demoLiveTimer: null,
  statusFix: null,
  centreTab: "map", // "map" | "wifi" | "devices"
  mineKeys: new Set(),
  wifiRows: [],
  connectedDevices: {
    onlineCount: null,
    gateway: null,
    devices: [],
    state: "idle",
    message: "",
    allowed: false,
    scanning: false,
    autoRefreshTimer: null,
    progressTimer: null,
  },
};

const surface3d = createSurface3D();
let hitTargets3d = [];
let drag3d = null;
let dragRouter2d = false;

// --------------------------------------------------------------------------
// Small helpers
// --------------------------------------------------------------------------

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!response.ok) {
    let detail = response.statusText;
    try {
      detail = (await response.json()).detail ?? detail;
    } catch {
      /* keep the status text */
    }
    const error = new Error(detail || `HTTP ${response.status}`);
    error.status = response.status;
    throw error;
  }
  return response.json();
}

function escapeHtml(text) {
  return String(text ?? "").replace(/[&<>"]/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[char]);
}

function clamp(value, low, high) {
  return Math.max(low, Math.min(high, value));
}

// [SIGNAL BANDS & PCT]
// Maps live dBm to human bands (Excellent >= -55, Good -55..-65, Fair -65..-75,
// Weak -75..-85, Poor < -85) and percentage = clamp(2 * (dBm + 100), 0, 100).
function qualityFor(dbm) {
  if (dbm === null || dbm === undefined || !Number.isFinite(Number(dbm))) return null;
  const v = Number(dbm);
  if (v >= -55) return BANDS[4]; // Excellent
  if (v >= -65) return BANDS[3]; // Good
  if (v >= -75) return BANDS[2]; // Fair
  if (v >= -85) return BANDS[1]; // Weak
  return BANDS[0]; // Poor
}

function signalPct(dbm) {
  if (dbm === null || dbm === undefined || !Number.isFinite(Number(dbm))) return null;
  return clamp(Math.round(2 * (Number(dbm) + 100)), 0, 100);
}

function clearLiveState() {
  state.live.rssi = null;
  state.live.raw = null;
  state.live.lastFreshAt = 0;
  state.live.misses = 0;
  state.live.band = null;
  state.liveHistory = [];
  state.noSignal = false;
}

function toast(message, kind = "") {
  const el = $("toast");
  el.textContent = message;
  el.className = `r-toast${kind ? ` is-${kind}` : ""}`;
  el.hidden = false;
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => {
    el.hidden = true;
  }, 4200);
}

function setStatus(kind, text, detail = "", fix = null) {
  const bar = $("statusbar");
  bar.className = `r-statusbar${kind ? ` is-${kind}` : ""}`;
  $("status-text").textContent = text;
  $("status-detail").textContent = detail;
  state.statusFix = fix;
  const button = $("status-fix");
  button.hidden = !fix;
  button.textContent = fix?.label || "Fix this";
}

function setMsg(id, text, kind = "") {
  const el = $(id);
  el.textContent = text || "";
  el.className = `r-msg${kind ? ` is-${kind}` : ""}`;
}

function setNeed(id, text, shown) {
  const el = $(id);
  if (text) el.textContent = text;
  el.classList.toggle("is-shown", Boolean(shown));
}

function download(blob, filename) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 3000);
}

function stampForFile(date = new Date()) {
  const pad = (value) => String(value).padStart(2, "0");
  return `${date.getFullYear()}${pad(date.getMonth() + 1)}${pad(date.getDate())}-${pad(date.getHours())}${pad(date.getMinutes())}`;
}

function formatDate(date = new Date()) {
  return date.toLocaleString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

// --------------------------------------------------------------------------
// Theme
// --------------------------------------------------------------------------

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  localStorage.setItem("airtrace-theme", theme);
  paint();
}

// --------------------------------------------------------------------------
// Steps
// --------------------------------------------------------------------------

function roomValid() {
  return state.room.length >= 1 && state.room.width >= 1;
}

function stepValid(step) {
  if (step === 1) return state.demo || state.connected;
  if (step === 2) {
    if (state.sourceMode === "tx") return Boolean(state.txConfig.active);
    return Boolean(state.network);
  }
  if (step === 3) return roomValid();
  return true;
}

function maxReachableStep() {
  let step = 1;
  while (step < 4 && stepValid(step)) step += 1;
  return step;
}

function renderSteps() {
  const progress = $("progress-text");
  progress.textContent = `Step ${state.step} of 4`;
  $("progress-fill").style.width = `${(state.step / 4) * 100}%`;

  for (const section of document.querySelectorAll(".r-step")) {
    const step = Number(section.dataset.step);
    section.classList.toggle("is-open", step === state.step);
    section.classList.toggle("is-done", step < state.step);
  }

  for (const button of document.querySelectorAll("[data-next]")) {
    const step = Number(button.dataset.next);
    button.disabled = !stepValid(step);
  }
  $("export-btn").disabled = state.points.length < 3;

  setNeed("need-1", "Connect the ESP32, or turn on Demo Mode, to continue.", state.step === 1 && !stepValid(1));
  setNeed("need-2", "Pick one network from the list.", state.step === 2 && !stepValid(2));
  setNeed("need-3", "Type a length and a width of at least 1 m.", state.step === 3 && !stepValid(3));
  setNeed("need-4", "Record at least 3 points. Then you can export.", state.step === 4 && state.points.length < 3);

  const sourceBlocked = !state.demo && (state.sourceKind === "board" || state.sourceKind === "tx") && !state.sourceConfirmed;
  $("record-btn").disabled = state.recording || !state.selected || sourceBlocked;

  $("map-sub").textContent = state.network
    ? `${state.network.ssid || "(hidden network)"} · channel ${state.network.channel ?? "—"} · ${state.room.length.toFixed(1)} × ${state.room.width.toFixed(1)} m`
    : "Connect, pick a network and set the room. The map fills as you record.";
}

function setStep(step, { force = false } = {}) {
  const target = clamp(step, 1, 4);
  if (!force) {
    const reachable = maxReachableStep();
    if (target > reachable) {
      toast(missingReason(target), "error");
      return false;
    }
  }
  state.step = target;
  renderSteps();
  if (target === 4) {
    $("map-empty").hidden = true;
    paint();
    startMeasurePoller();
  } else {
    stopMeasurePoller();
  }
  return true;
}

function missingReason(step) {
  if (step === 2) return "Connect the ESP32 or turn on Demo Mode first.";
  if (step === 3) return "Pick a Wi-Fi network first.";
  if (step === 4) return "Type the room length and width first.";
  return "Finish the earlier steps first.";
}

async function goNext(step) {
  if (!stepValid(step)) {
    toast(missingReason(step + 1), "error");
    return;
  }
  if (step === 3) {
    if (!(await ensureRoomInBackend())) return;
  }
  setStep(step + 1);
}

// --------------------------------------------------------------------------
// Devices: port, connect
// --------------------------------------------------------------------------

function renderPorts(payload) {
  const select = $("port-select");
  const rows = payload?.ports || [];
  const known = new Set();
  const options = [];
  for (const row of rows) {
    if (!row.port) continue;
    known.add(row.port);
    const label = row.status === "rx" ? "ESP32 (receiver)" : row.status === "tx" ? "ESP32 (transmitter)" : row.product || row.description || "Serial port";
    options.push(`<option value="${escapeHtml(row.port)}">${escapeHtml(row.port)} — ${escapeHtml(label)}</option>`);
  }
  const rx = payload?.rx || {};
  for (const port of [rx.port, rx.configured_port]) {
    if (port && !known.has(port)) {
      known.add(port);
      options.push(`<option value="${escapeHtml(port)}">${escapeHtml(port)} — saved port</option>`);
    }
  }
  if (!options.length) options.push('<option value="">No port found</option>');
  select.innerHTML = options.join("");
  const wanted = rx.port || rx.configured_port || rows.find((row) => row.status === "rx")?.port;
  if (wanted) select.value = wanted;
}

function applyDeviceState(payload) {
  const rx = payload?.rx || {};
  const isBackendSim = Boolean(payload?.simulated || rx.port === "SIMULATED");
  if (isBackendSim && !state.demo) {
    setDemo(true);
    return;
  }
  state.connected = Boolean(rx.found && !isBackendSim);
  state.port = rx.port || rx.configured_port || "";

  if (state.demo) {
    setMsg("connect-msg", "Demo Mode is on. The ESP32 is simulated, not connected.", "is-ok");
  } else if (state.connected) {
    setMsg("connect-msg", `ESP32 connected on ${rx.port}.${rx.firmware ? ` Firmware ${rx.firmware}.` : ""}`, "is-ok");
    setStatus("ok", "ESP32 connected", `${rx.port} · ${rx.streaming ? "sending data" : "ready (pick Wi-Fi in Step 2)"}`);
  } else if (rx.configured_port) {
    setMsg("connect-msg", `Saved port ${rx.configured_port}. Press Connect.`);
  } else {
    setMsg("connect-msg", rx.port_error || "No ESP32 found. Check the USB cable, then press Scan ports.", "is-error");
  }
  if (rx.firmware) state.firmwareVersion = rx.firmware;
  renderStartupChecks();
  renderSteps();
}

function renderStartupChecks() {
  const setRow = (id, ok, text) => {
    const el = $(id);
    if (!el) return;
    el.className = `r-chk-row ${ok ? "is-ok" : "is-bad"}`;
    el.innerHTML = `<span>${ok ? "✓" : "✗"}</span> ${text}`;
  };
  setRow("chk-port", state.demo || Boolean(state.port), state.demo ? "Port: Simulated" : state.port ? `Port found (${state.port})` : "Port not found — plug USB data cable");
  setRow("chk-fw", state.demo || Boolean(state.firmwareVersion), state.demo ? "Firmware: Simulated" : state.firmwareVersion ? `Firmware reply (${state.firmwareVersion})` : "No firmware reply — close Serial Monitor");
  const hasBeacon = state.demo || (state.live.lastFreshAt > 0 && Date.now() - state.live.lastFreshAt < 5000);
  setRow("chk-beacon", hasBeacon, hasBeacon ? "Beacon / RSSI received" : "Waiting for first beacon / RSSI");
  setRow("chk-net", Boolean(state.network), state.network ? `Network: ${escapeHtml(state.network.ssid || state.network.bssid)}` : "Pick a network in Step 2");
}

async function refreshDevices({ quiet = true } = {}) {
  try {
    const payload = await api("/api/devices");
    renderPorts(payload.scan && payload.scan.ports?.length ? { ...payload, ports: payload.scan.ports } : payload);
    applyDeviceState(payload);
    return payload;
  } catch (error) {
    if (!quiet) setStatus("error", "Cannot reach AirTrace", error.message, { label: "Retry", run: refreshDevices });
    return null;
  }
}

async function scanPorts() {
  $("rescan-btn").disabled = true;
  setStatus("busy", "Scanning USB ports…", "This takes about 6 seconds.");
  try {
    const result = await api("/api/devices/scan", { method: "POST" });
    const payload = await api("/api/devices");
    renderPorts({ ...payload, ports: result.ports || [] });
    applyDeviceState(payload);
    setStatus(result.selected_port ? "ok" : "error", result.selected_port ? "Board found" : "No board found", result.message || "", {
      label: "Scan again",
      run: scanPorts,
    });
  } catch (error) {
    setStatus("error", "Port scan failed", error.message, { label: "Scan again", run: scanPorts });
  } finally {
    $("rescan-btn").disabled = false;
    renderSteps();
  }
}

async function connectBoard() {
  let port = $("port-select").value || state.port;
  if (!port) {
    await scanPorts();
    port = $("port-select").value || state.port;
  }
  if (!port) {
    setStatus("error", "No port selected", "Check the USB cable, then press Scan ports.", { label: "Scan ports", run: scanPorts });
    return;
  }
  $("connect-btn").disabled = true;
  setStatus("busy", `Opening ${port}…`, "The board must answer within 10 seconds.");
  try {
    await api("/api/devices/serial", {
      method: "POST",
      body: JSON.stringify({ port, baud: state.settings.baud }),
    });
    let payload = null;
    for (let attempt = 0; attempt < 20; attempt += 1) {
      await sleep(500);
      payload = await refreshDevices();
      if (payload?.rx?.found) break;
    }
    if (payload?.rx?.found) {
      setStatus("ok", "ESP32 connected", `${payload.rx.port}${payload.rx.streaming ? "" : " · waiting for data"}`);
      setMsg("connect-msg", `ESP32 connected on ${payload.rx.port}.`, "is-ok");
    } else {
      const reason = payload?.rx?.port_error || "The board did not answer. Close the Arduino Serial Monitor and try another port.";
      setMsg("connect-msg", reason, "is-error");
      setStatus("error", "Connect failed", reason, { label: "Try again", run: connectBoard });
    }
  } catch (error) {
    setMsg("connect-msg", error.message, "is-error");
    setStatus("error", "Connect failed", error.message, { label: "Try again", run: connectBoard });
  } finally {
    $("connect-btn").disabled = false;
    renderSteps();
  }
}

// --------------------------------------------------------------------------
// Wi-Fi scan and selection
// --------------------------------------------------------------------------

function demoNetworks() {
  return [
    { ssid: "College-WiFi", bssid: "a4:2b:8c:10:22:01", channel: 6, rssi: -47, band: "2.4 GHz" },
    { ssid: "Lab-5G-Lab", bssid: "a4:2b:8c:10:22:02", channel: 11, rssi: -58, band: "2.4 GHz" },
    { ssid: "Library-Guest", bssid: "b8:27:eb:44:19:03", channel: 1, rssi: -66, band: "2.4 GHz" },
    { ssid: "Hostel_Block_B", bssid: "c0:56:27:aa:31:04", channel: 9, rssi: -73, band: "2.4 GHz" },
    { ssid: "TP-Link_2C41", bssid: "98:da:c4:2c:41:05", channel: 3, rssi: -81, band: "2.4 GHz" },
    { ssid: "printer-setup", bssid: "34:97:f6:00:1a:06", channel: 13, rssi: -88, band: "2.4 GHz" },
  ];
}

function barsFor(rssi) {
  const filled = rssi >= -50 ? 4 : rssi >= -62 ? 3 : rssi >= -74 ? 2 : 1;
  return [0, 1, 2, 3].map((index) => `<i class="${index < filled ? "on" : ""}" style="height:${6 + index * 4}px"></i>`).join("");
}

function setSourceMode(mode) {
  state.sourceMode = mode;
  for (const btn of document.querySelectorAll("#source-mode-group [data-src]")) {
    btn.classList.toggle("is-active", btn.dataset.src === mode);
  }
  $("src-wifi-pane").hidden = mode === "tx";
  $("src-tx-pane").hidden = mode === "wifi";
  if (mode === "both") {
    setMsg("tx-msg", "Step 1: Measure ESP32 TX to calibrate path-loss n, then switch to Existing Wi-Fi.", "is-ok");
  }
  renderSteps();
}

async function activateTxSource() {
  const ch = clamp(Number($("tx-channel").value) || 6, 1, 13);
  const pwr = clamp(Number($("tx-power").value) || 20, 2, 20);
  state.txConfig.channel = ch;
  state.txConfig.power = pwr;
  state.live.channel = ch;

  if (state.demo) {
    state.txConfig.active = true;
    state.sourceKind = "demo";
    state.network = { ssid: `ESP32-TX (ch ${ch})`, bssid: "esp32:tx:beacon", channel: ch, rssi: -45 };
    setMsg("tx-msg", `Simulated ESP32 TX active on channel ${ch} at ${pwr} dBm.`, "is-ok");
    renderLive();
    renderSteps();
    return;
  }

  setStatus("busy", "Switching ESP32 to TX link mode…", `Channel ${ch} · ${pwr} dBm`);
  clearLiveState();
  state.sourceConfirmed = false;
  state.sourceReason = "Configuring selected source";
  try {
    await api("/api/source/v2", { method: "POST", body: JSON.stringify({ mode: "ESPNOW", channel: ch }) });
    await api("/api/tx/v2", { method: "POST", body: JSON.stringify({ command: `CH ${ch}` }) }).catch(() => null);
    await api("/api/tx/v2", { method: "POST", body: JSON.stringify({ command: `PWR ${pwr}` }) }).catch(() => null);
    state.txConfig.active = true;
    state.sourceKind = "tx";
    state.network = { ssid: `ESP32-TX (ch ${ch})`, bssid: "esp32:tx:beacon", channel: ch, rssi: null };
    setMsg("tx-msg", `ESP32 TX requested on channel ${ch} (${pwr} dBm). Waiting for RX confirmation…`, "is-ok");
  } catch (error) {
    state.txConfig.active = false;
    setMsg("tx-msg", `Could not switch to ESP32 TX: ${error.message}`, "is-error");
    setStatus("error", "TX setup failed", error.message);
  }
  renderLive({ force: true });
  renderSteps();
}

function setRouterMode(mode) {
  state.router.mode = mode;
  const sel = $("router-mode-select");
  if (sel && sel.value !== mode) sel.value = mode;
  $("router-click-hint").hidden = mode !== "click";
  $("router-coords-fields").hidden = mode !== "coords";
  $("router-outside-fields").hidden = mode !== "outside";
  $("router-unknown-hint").hidden = mode !== "unknown";
  rebuildEstimator();
  renderLive();
  paint();
}

function drawSignalVsDistanceChart() {
  const canvas = $("svd-chart");
  if (!canvas) return;
  const ctx = canvas.getContext("2d");
  const w = canvas.width;
  const h = canvas.height;
  ctx.clearRect(0, 0, w, h);
  ctx.fillStyle = cssVar("--bg") || "#0b121b";
  ctx.fillRect(0, 0, w, h);

  const valid = state.points.filter((p) => !p.missing && Number.isFinite(p.dbm));
  const est = state.estimator;
  if (!est || valid.length < 2) {
    ctx.fillStyle = cssVar("--muted") || "#94a3b8";
    ctx.font = "600 11px Segoe UI, sans-serif";
    ctx.textAlign = "center";
    ctx.fillText("Need 2+ points to plot signal vs distance", w / 2, h / 2);
    ctx.textAlign = "left";
    return;
  }

  const tx = est.txPos;
  const ds = valid.map((p) => Math.max(0.5, Math.hypot(p.x - tx.x, p.y - tx.y)));
  const maxD = Math.max(5, ...ds) * 1.1;
  const pad = { l: 34, r: 10, t: 10, b: 22 };
  const pw = w - pad.l - pad.r;
  const ph = h - pad.t - pad.b;
  const toX = (d) => pad.l + (d / maxD) * pw;
  const toY = (dbm) => pad.t + ((clamp(dbm, -95, -30) - -30) / (-95 - -30)) * ph;

  // Axes
  ctx.strokeStyle = cssVar("--line") || "#243244";
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(pad.l, pad.t);
  ctx.lineTo(pad.l, h - pad.b);
  ctx.lineTo(w - pad.r, h - pad.b);
  ctx.stroke();

  ctx.fillStyle = cssVar("--muted") || "#94a3b8";
  ctx.font = "10px Segoe UI, sans-serif";
  ctx.fillText("-35", 4, pad.t + 8);
  ctx.fillText("-90", 4, h - pad.b);
  ctx.fillText(`${maxD.toFixed(0)} m`, w - 28, h - 6);

  // Fitted model curve
  ctx.strokeStyle = cssVar("--accent") || "#2dd4bf";
  ctx.lineWidth = 2;
  ctx.beginPath();
  for (let i = 0; i <= 40; i += 1) {
    const d = 1 + (i / 40) * (maxD - 1);
    const y = clamp(est.trend.p0 - 10 * est.trend.n * Math.log10(d) - est.trend.wLoss, -95, -30);
    const sx = toX(d);
    const sy = toY(y);
    if (i === 0) ctx.moveTo(sx, sy);
    else ctx.lineTo(sx, sy);
  }
  ctx.stroke();

  // Measured dots
  for (let i = 0; i < valid.length; i += 1) {
    const rgb = colorFor(valid[i].dbm);
    ctx.beginPath();
    ctx.arc(toX(ds[i]), toY(valid[i].dbm), 4, 0, Math.PI * 2);
    ctx.fillStyle = `rgb(${rgb[0]},${rgb[1]},${rgb[2]})`;
    ctx.fill();
    ctx.strokeStyle = cssVar("--ink") || "#fff";
    ctx.lineWidth = 1;
    ctx.stroke();
  }

  const cap = $("svd-caption");
  if (cap) {
    cap.textContent = `P0=${est.trend.p0.toFixed(1)} dBm · n=${est.trend.n.toFixed(2)} · RMSE=${est.rmse !== null ? `${est.rmse.toFixed(1)} dB` : "—"}`;
  }
}

function rebuildEstimator() {
  const effectiveSettings = { ...state.settings };
  if (state.sourceMode === "both" && state.calibratedN !== null) {
    effectiveSettings.pathLossN = state.calibratedN;
    effectiveSettings.autoFitN = false;
  }
  state.estimator = buildEstimator(state.points, state.room, state.router, state.walls, effectiveSettings);

  if (state.sourceMode === "both" && state.points.filter((p) => !p.missing).length >= 4) {
    state.calibratedN = Math.round(state.estimator.trend.n * 100) / 100;
  }

  const valid = state.points.filter((p) => !p.missing && !p.noReliableSignal);
  const validCount = valid.length;

  // Data sanity check: 3+ points at different distances with identical medians OR any point sigma === 0
  if (validCount >= 3) {
    const tx = state.estimator.txPos;
    const ds = valid.map((p) => Math.hypot(p.x - tx.x, p.y - tx.y));
    const rssis = valid.map((p) => p.dbm);
    const anyZeroSigma = valid.some((p) => p.sigma === 0 && !state.demo);
    if ((Math.max(...ds) - Math.min(...ds) > 2.0 && Math.max(...rssis) - Math.min(...rssis) < 0.5) || anyZeroSigma) {
      setMsg("record-msg", "Readings look constant. Check the raw data log.", "is-error");
    } else if (state.estimator.trend.notEnoughVariation) {
      setMsg("record-msg", "Not enough variation, add points at different distances.");
    } else if (state.estimator.trend.degenerate) {
      setMsg("record-msg", "Using default propagation model (P0=-32, n=3.5), add points at different distances.");
    }
  }

  const line = $("coverage-line");
  if (line) {
    if (validCount >= 16 || (validCount >= 6 && state.estimator.meanStd < state.settings.targetStd)) {
      line.textContent = `Coverage confidence: ${state.estimator.coverageConfidence}% · Map is reliable. You can finish.`;
    } else if (state.estimator.lowPointFallback && validCount >= 1) {
      line.textContent = `Coverage confidence: ${state.estimator.coverageConfidence}% · ${validCount} of ~12 pts · Add points at varied distances`;
    } else {
      line.textContent = `Coverage confidence: ${state.estimator.coverageConfidence}% · ${validCount} of ~12 points`;
    }
  }

  const bssids = new Set(state.points.map((p) => p.bssid).filter(Boolean));
  if (state.sourceMode !== "tx" && bssids.size >= 2) {
    setMsg("wifi-msg", `Network is served by multiple access points (${bssids.size} BSSIDs seen).`, "is-ok");
  }
  drawSignalVsDistanceChart();
}

function onSuggestPoint() {
  if (!roomValid()) {
    toast("Set the room size in Step 3 first.", "error");
    return;
  }
  rebuildEstimator();
  const res = suggestNextPoint(state.points, state.room, state.preset, state.router, state.estimator, state.settings);
  if (res.done) {
    state.suggestion = null;
    setMsg("record-msg", res.reason, "is-ok");
    toast(res.reason, "ok");
    paint();
    return;
  }
  state.suggestion = res;
  selectCell(res.point.x, res.point.y);
  const dStr = res.targetDistance ? `Stand about ${res.targetDistance.toFixed(0)} m from the router.` : "";
  setMsg("record-msg", `Suggested #${res.index}: ${dStr} (x ${res.point.x.toFixed(1)} m, y ${res.point.y.toFixed(1)} m).`, "is-ok");
  paint();
}

function renderNetworks(networks) {
  state.wifiRows = networks.slice();
  const list = $("wifi-list");
  const sorted = networks.slice().sort((a, b) => (b.rssi ?? -999) - (a.rssi ?? -999));
  if (!sorted.length) {
    list.innerHTML = "";
    list.dataset.rows = "[]";
  } else {
    list.innerHTML = sorted
      .map((net) => {
        const bUp = normBssid(net.bssid);
        const active = normBssid(state.network?.bssid) === bUp;
        const sec = net.security || net.auth || "";
        const isMine = isNetworkMine(net.ssid, bUp);
        return `<button class="r-net${active ? " is-active" : ""}" type="button" data-bssid="${escapeHtml(bUp)}">
        <span class="r-net-name">${escapeHtml(net.ssid || "(hidden)")}${isMine ? '<span class="r-net-mine-badge">Mine</span>' : ""}</span>
        <span class="r-net-signal">
          <span class="r-bars">${barsFor(net.rssi ?? -100)}</span>
          <span class="r-net-dbm">${net.rssi ?? "—"} dBm</span>
        </span>
        <span class="r-net-meta">${escapeHtml(bUp)} · Ch ${net.channel ?? "—"}${sec ? ` · ${escapeHtml(sec)}` : ""}${net.band ? ` · ${escapeHtml(net.band)}` : ""}${net.approximate ? " · laptop estimate" : ""}</span>
      </button>`;
      })
      .join("");
    list.dataset.rows = JSON.stringify(sorted);
  }
  renderWifiTabTable(sorted);
}

function mineKeyFor(ssid, bssid) {
  return `${ssid || ""}|${String(bssid || "").trim().toLowerCase()}`;
}

function isNetworkMine(ssid, bssid) {
  if (!bssid) return false;
  const norm = String(bssid).trim().toLowerCase();
  if (state.mineKeys.has(mineKeyFor(ssid, norm))) return true;
  for (const key of state.mineKeys) {
    if (key.endsWith(`|${norm}`)) return true;
  }
  return false;
}

function renderWifiTabTable(sorted) {
  const tbody = $("wifi-tab-rows");
  if (!tbody) return;
  if (!sorted.length) {
    tbody.innerHTML = '<tr><td colspan="5" class="r-muted">Press Scan Wi-Fi in Step 2 or above to list nearby networks.</td></tr>';
    return;
  }
  tbody.innerHTML = sorted
    .map((net) => {
      const bUp = normBssid(net.bssid);
      const active = normBssid(state.network?.bssid) === bUp;
      const isMine = isNetworkMine(net.ssid, bUp);
      const sec = net.security || net.auth || "—";
      return `<tr class="${active ? "is-active-row" : ""}" data-bssid="${escapeHtml(bUp)}" data-ssid="${escapeHtml(net.ssid || "")}">
        <td><strong>${escapeHtml(net.ssid || "(hidden)")}</strong><br><span class="r-muted r-small">${escapeHtml(bUp)}</span></td>
        <td>Ch ${net.channel ?? "—"}${net.band ? ` · ${escapeHtml(net.band)}` : ""}</td>
        <td>${net.rssi ?? "—"} dBm</td>
        <td>${escapeHtml(sec)}</td>
        <td><input type="checkbox" data-mine-toggle ${isMine ? "checked" : ""} aria-label="Mark ${escapeHtml(net.ssid || bUp)} as Mine"></td>
      </tr>`;
    })
    .join("");
}

async function loadMineKeys() {
  try {
    const snap = await api("/api/wifi/networks");
    state.mineKeys = new Set(snap.mine || []);
    if (!state.wifiRows.length && Array.isArray(snap.networks) && snap.networks.length) {
      const rows = snap.networks.map((row) => ({
        ssid: row.ssid,
        bssid: row.bssid,
        channel: row.channel,
        rssi: row.signal_dbm ?? null,
        band: row.band || (row.channel > 14 ? "5 GHz" : "2.4 GHz"),
        security: row.security,
        approximate: row.approximate,
        fromBoard: false,
      }));
      renderNetworks(rows);
    } else if (state.wifiRows.length) {
      renderNetworks(state.wifiRows);
    }
  } catch {
    /* backend may still be starting */
  }
}

async function setNetworkMine(ssid, bssid, mine) {
  await api("/api/wifi/mine", {
    method: "POST",
    body: JSON.stringify({ ssid: ssid || "", bssid, mine: Boolean(mine) }),
  });
  const snap = await api("/api/wifi/networks");
  state.mineKeys = new Set(snap.mine || []);
  renderNetworks(state.wifiRows);
  refreshConnectedDevices();
}

function normBssid(b) {
  return String(b || "").trim().toUpperCase().replace(/-/g, ":");
}

function pipeLog(stage, detail) {
  console.log(`[AIRTRACE-PIPE] ${stage}:`, detail);
}

function fmtAge(tsSec) {
  if (!tsSec) return "—";
  const age = Math.max(0, Date.now() / 1000 - tsSec);
  return `${new Date(tsSec * 1000).toLocaleTimeString()} (${age.toFixed(1)}s ago)`;
}

function networkFromEvent(event) {
  const button = event.target.closest("[data-bssid]");
  if (!button) return null;
  const target = normBssid(button.dataset.bssid);
  const rows = JSON.parse($("wifi-list").dataset.rows || "[]");
  return rows.find((row) => normBssid(row.bssid) === target) || null;
}

async function chooseNetwork(net) {
  state.network = { ...net, bssid: normBssid(net.bssid) };
  state.live.channel = net.channel ?? null;
  clearLiveState();
  state.sourceConfirmed = false;
  state.sourceReason = "Waiting for AP confirmation";
  pipeLog("SELECT_NET", { ssid: state.network.ssid, bssid: state.network.bssid, ch: state.network.channel, fromBoard: net.fromBoard });
  renderNetworks(JSON.parse($("wifi-list").dataset.rows || "[]"));
  renderLive({ force: true });
  renderSteps();
  refreshConnectedDevices();

  if (state.demo) {
    state.sourceKind = "demo";
    state.sourceConfirmed = true;
    setMsg("wifi-msg", `${net.ssid || "(hidden)"} selected. Simulated readings will use this name.`, "is-ok");
    return;
  }
  const canUseBoard =
    state.connected &&
    (net.fromBoard || (net.channel !== null && net.channel !== undefined && Number(net.channel) >= 1 && Number(net.channel) <= 14));
  if (canUseBoard) {
    setStatus("busy", `Measuring: ${net.ssid || "(hidden)"}`, "Waiting for AP confirmation");
    try {
      await api("/api/source/v2", {
        method: "POST",
        body: JSON.stringify({ mode: "AP", bssid: net.bssid, channel: net.channel }),
      });
      state.sourceKind = "board";
      setMsg("wifi-msg", `${net.ssid || "(hidden)"} selected. Waiting for RX $STATUS confirmation…`, "is-ok");
    } catch (error) {
      state.sourceKind = null;
      setMsg("wifi-msg", `The ESP32 did not accept this router: ${error.message}`, "is-error");
      setStatus("error", "Network not set", error.message, { label: "Try again", run: () => chooseNetwork(net) });
    }
    renderLive({ force: true });
    renderSteps();
    return;
  }
  state.sourceKind = "laptop";
  state.sourceConfirmed = true;
  setMsg("wifi-msg", `${net.ssid || "(hidden)"} selected. Readings will come from this laptop's Wi-Fi adapter.`, "is-ok");
  setStatus("ok", `Measuring: ${net.ssid || net.bssid}`, "Laptop scan");
  renderLive({ force: true });
  renderSteps();
}

async function scanWifi() {
  if (state.demo) {
    $("wifi-scan-btn").disabled = true;
    setStatus("busy", "Scanning (simulated)…", "Demo Mode creates six realistic networks.");
    await sleep(700);
    renderNetworks(demoNetworks().map((net) => ({ ...net, fromBoard: false })));
    setMsg("wifi-msg", "Six simulated networks. Click one to map it.", "is-ok");
    setStatus("ok", "Scan finished", "6 simulated networks");
    $("wifi-scan-btn").disabled = false;
    return;
  }

  $("wifi-scan-btn").disabled = true;
  setMsg("wifi-msg", "Scanning…");
  setStatus("busy", "Scanning Wi-Fi…", "The ESP32 pauses measurements for 2–4 seconds.");
  let boardRows = [];
  let boardError = null;

  try {
    const source = await api("/api/source/v2");
    if (!source.available) throw new Error("No serial port in this mode.");
    await api("/api/source/v2/scan", { method: "POST" });
    for (let attempt = 0; attempt < 40; attempt += 1) {
      await sleep(500);
      const scan = await api("/api/source/v2/scan");
      if (!scan.scanning) {
        boardRows = (scan.rows || []).map((row) => ({
          ssid: row.ssid,
          bssid: normBssid(row.bssid),
          channel: row.channels?.[0] ?? row.channel ?? null,
          rssi: row.rssi ?? null,
          security: row.security || row.auth || "unknown",
          band: "2.4 GHz",
          fromBoard: true,
        }));
        boardError = scan.error;
        break;
      }
    }
  } catch (error) {
    boardError = error.message;
  }

  let laptopRows = [];
  let laptopError = null;
  try {
    const laptop = await api("/api/wifi/scan");
    laptopRows = (laptop.networks || []).map((row) => ({
      ssid: row.ssid,
      bssid: row.bssid,
      channel: row.channel,
      rssi: row.signal_dbm ?? null,
      band: row.band || (row.channel > 14 ? "5 GHz" : "2.4 GHz"),
      approximate: laptop.approximate,
      fromBoard: false,
    }));
    if (!laptopRows.length && laptop.error) laptopError = laptop.error;
  } catch (error) {
    laptopError = error.message;
  }

  // Merge ESP32 (2.4 GHz) + laptop Wi-Fi scan (2.4 GHz & 5 GHz) so all nearby SSIDs appear.
  const byBssid = new Map();
  for (const row of laptopRows) {
    if (!row.bssid) continue;
    const key = normBssid(row.bssid);
    byBssid.set(key, { ...row, bssid: key });
  }
  for (const row of boardRows) {
    if (!row.bssid) continue;
    const key = normBssid(row.bssid);
    const prev = byBssid.get(key);
    byBssid.set(key, {
      ...prev,
      ...row,
      bssid: key,
      ssid: row.ssid || prev?.ssid || "",
      fromBoard: true,
    });
  }
  const rows = Array.from(byBssid.values());

  if (!rows.length) {
    const reason = boardError || laptopError || "No Wi-Fi networks were found.";
    setMsg("wifi-msg", reason, "is-error");
    setStatus("error", "Scan failed", reason, { label: "Try again", run: scanWifi });
    renderNetworks([]);
    $("wifi-scan-btn").disabled = false;
    return;
  }

  if (boardRows.length && laptopRows.length) {
    setMsg("wifi-msg", `${rows.length} networks found (${boardRows.length} via ESP32 + all laptop Wi-Fi SSIDs). Click one.`, "is-ok");
  } else if (boardRows.length) {
    setMsg("wifi-msg", `${rows.length} 2.4 GHz networks from the ESP32. Click one.`, "is-ok");
  } else {
    setMsg("wifi-msg", `${rows.length} networks from this laptop's Wi-Fi adapter. Click one.`, "is-ok");
  }

  renderNetworks(rows);
  const selected = state.network ? rows.find((row) => row.bssid === state.network.bssid) : null;
  if (selected) state.network = selected;
  setStatus("ok", "Scan finished", `${rows.length} networks`);
  $("wifi-scan-btn").disabled = false;
}

// --------------------------------------------------------------------------
// Room
// --------------------------------------------------------------------------

function readRoomInputs() {
  const unit = $("room-unit")?.value === "ft" ? "ft" : "m";
  state.unit = unit;
  const factor = unit === "ft" ? 0.3048 : 1;
  const rawL = Number($("room-length").value) * factor;
  const rawW = Number($("room-width").value) * factor;
  state.room = {
    length: Number.isFinite(rawL) && rawL >= 1 ? Math.min(rawL, 100) : 0,
    width: Number.isFinite(rawW) && rawW >= 1 ? Math.min(rawW, 100) : 0,
  };
  const maxDim = Math.max(state.room.length, state.room.width);
  if (maxDim > 35 && state.preset < 5) {
    state.preset = 5;
  } else if (maxDim > 16 && maxDim <= 35 && state.preset < 2) {
    setPreset(2);
  }
  if (state.selected) state.selected = null;
  rebuildEstimator();
  renderSelection();
  renderSteps();
  paint();
}

function setPreset(value) {
  state.preset = value;
  for (const button of document.querySelectorAll("#grid-preset [data-preset]")) {
    button.classList.toggle("is-active", Number(button.dataset.preset) === value);
  }
  state.selected = null;
  renderSelection();
  paint();
}

let roomTimer = null;
function onRoomInput() {
  clearTimeout(roomTimer);
  roomTimer = setTimeout(readRoomInputs, 250);
}

async function ensureRoomInBackend() {
  if (!roomValid()) return false;
  if (state.demo) return true;
  try {
    await api("/api/room", {
      method: "PUT",
      body: JSON.stringify({
        width_m: state.room.length,
        depth_m: state.room.width,
        quality: "Review Edition rectangle, typed size",
      }),
    });
    // The backend needs a fixed transmitter before it accepts a recording.
    // In router mode this position is metadata only: the map uses your points.
    await api("/api/tx", {
      method: "PUT",
      body: JSON.stringify({ x: state.room.length / 2, y: state.room.width / 2 }),
    });
    return true;
  } catch (error) {
    setMsg("room-msg", `AirTrace could not save the room: ${error.message}`, "is-error");
    setStatus("error", "Room not saved", error.message, { label: "Retry", run: ensureRoomInBackend });
    return false;
  }
}

// --------------------------------------------------------------------------
// Selection and points
// --------------------------------------------------------------------------

function cellCounts() {
  const size = state.preset;
  return {
    cols: Math.max(1, Math.ceil(state.room.length / size)),
    rows: Math.max(1, Math.ceil(state.room.width / size)),
  };
}

function selectCell(x, y, col = null, row = null) {
  const size = state.preset;
  const cols = Math.ceil(state.room.length / size);
  const rows = Math.ceil(state.room.width / size);
  let cx = x;
  let cy = y;
  let c = col;
  let r = row;
  if (!state.settings.free) {
    c = clamp(Math.floor(x / size), 0, cols - 1);
    r = clamp(Math.floor(y / size), 0, rows - 1);
    cx = Math.min(state.room.length, (c + 0.5) * size);
    cy = Math.min(state.room.width, (r + 0.5) * size);
  }
  state.selected = { x: cx, y: cy, col: c, row: r };
  renderSelection();
  renderSteps();
  paint();
}

function renderSelection() {
  const el = $("selected-spot");
  if (!state.selected) {
    el.textContent = state.room.length ? "No cell selected yet" : "Set the room size first";
  } else {
    const { x, y, col, row } = state.selected;
    el.textContent = `x ${x.toFixed(2)} m · y ${y.toFixed(2)} m${col === null ? "" : ` · cell ${col + 1}/${row + 1}`}`;
  }
  renderLive();
}

function pointAt(x, y) {
  return state.points.find((point) => Math.hypot(point.x - x, point.y - y) < state.preset * 0.35);
}

function pointSourceName(point) {
  return point.source === "simulated" ? DEMO_SOURCE : point.source === "laptop" ? "Laptop scan" : REAL_SOURCE;
}

// --------------------------------------------------------------------------
// Recording
// --------------------------------------------------------------------------

function setRecordingUi(active, ratio = 0, text = "") {
  state.recording = active;
  const sourceBlocked = !state.demo && (state.sourceKind === "board" || state.sourceKind === "tx") && !state.sourceConfirmed;
  $("record-btn").disabled = active || !state.selected || sourceBlocked;
  $("record-progress").hidden = !active;
  $("record-bar").style.width = `${clamp(ratio, 0, 1) * 100}%`;
  if (text) setMsg("record-msg", text);
  renderSteps();
}

function simulatedRssi(x, y) {
  const router = resolveRouterPosition(state.router, state.room, state.points, state.settings);
  const distance = Math.max(1.0, Math.hypot(x - router.x, y - router.y));
  const n = Number(state.settings.pathLossN) || 3.0;
  const p0 = Number(state.settings.p0Dbm) || -40;
  const wLoss = wallLossTotal(state.settings.wallCount, state.settings.wallType);
  const sigma = Number(state.settings.shadowSigma) || 4.0;
  const base = p0 - 10 * n * Math.log10(distance) - wLoss;
  const jitter = (Math.random() - 0.5) * sigma * 1.6;
  return Math.round(Math.max(-95, Math.min(-30, base + jitter)));
}

function distanceToRouter(x, y) {
  const tx = state.estimator?.txPos || resolveRouterPosition(state.router, state.room, state.points, state.settings);
  return Math.round(Math.hypot(x - tx.x, y - tx.y) * 10) / 10;
}

function pushLiveSample(rssi) {
  if (rssi === null || rssi === undefined || !Number.isFinite(Number(rssi))) return;
  const val = Number(rssi);
  const now = Date.now();
  state.live.raw = val;
  state.live.lastFreshAt = now;
  state.live.misses = 0;
  state.liveHistory.push({ ts: now, rssi: val });
  const cutoff = now - 30000;
  while (state.liveHistory.length > 0 && state.liveHistory[0].ts < cutoff) {
    state.liveHistory.shift();
  }
  const recent10 = state.liveHistory.slice(-10).map((item) => item.rssi).sort((a, b) => a - b);
  const mid = Math.floor(recent10.length / 2);
  const med = recent10.length % 2 ? recent10[mid] : (recent10[mid - 1] + recent10[mid]) / 2;
  state.live.rssi = Math.round(med * 10) / 10;
}

function checkMixedSources(newSource) {
  if (!state.points.length) return;
  const hasSim = state.points.some((p) => p.source === "simulated") || newSource === "simulated";
  const hasReal = state.points.some((p) => p.source !== "simulated") || newSource !== "simulated";
  if (hasSim && hasReal) state.mixedSources = true;
}

async function recordDemo() {
  const { x, y } = state.selected;
  const count = Math.max(8, state.settings.samples);
  const values = [];
  for (let index = 0; index < count; index += 1) {
    await sleep(55);
    const val = simulatedRssi(x, y);
    values.push(val);
    pushLiveSample(val);
    renderLive({ force: true });
    setRecordingUi(true, (index + 1) / count, `Simulated reading ${index + 1} of ${count}…`);
  }
  const summary = summarizeSamples(values, count, 8);
  if (summary.tooFew) {
    setRecordingUi(false, 0, "Not enough fresh readings, move closer or retry.");
    setMsg("record-msg", "Not enough fresh readings, move closer or retry.", "is-error");
    return;
  }
  checkMixedSources("simulated");
  const distM = distanceToRouter(x, y);
  state.points.push({
    x,
    y,
    distance_m: distM,
    dbm: summary.median,
    mean: summary.mean,
    sigma: summary.sigma,
    spread: summary.spread,
    samples: summary.kept,
    missed: summary.missed,
    missing: summary.noReliableSignal,
    noReliableSignal: summary.noReliableSignal,
    weakOrUnstable: summary.weakOrUnstable,
    bssid: state.network?.bssid || "sim:ap:01",
    channel: state.network?.channel ?? state.txConfig.channel ?? 6,
    sourceMode: state.sourceMode,
    source: "simulated",
    time: new Date().toISOString(),
  });
  state.suggestion = null;
  const unstable = summary.sigma > 6 ? " · Unstable (σ>6 dB), re-measure" : summary.weakOrUnstable ? " · Weak or unstable" : "";
  const msg = summary.noReliableSignal
    ? `No reliable signal (${summary.median.toFixed(1)} dBm < -90, simulated) at ${distM.toFixed(1)} m.`
    : `Saved ${summary.median.toFixed(1)} dBm (±${summary.spread.toFixed(1)} dB, ${summary.kept} samples) at ${distM.toFixed(1)} m${unstable}.`;
  setRecordingUi(false, 1, msg);
  setMsg("record-msg", msg, summary.noReliableSignal || summary.sigma > 6 ? "is-error" : "is-ok");
  afterPoint();
}

async function recordLaptop() {
  const { x, y } = state.selected;
  const net = state.network;
  const count = Math.max(8, state.settings.samples);
  const values = [];
  let usedBssid = net.bssid;
  let usedChannel = net.channel;
  for (let index = 0; index < count; index += 1) {
    setRecordingUi(true, (index + 0.3) / count, `Laptop Wi-Fi scan ${index + 1} of ${count}…`);
    setStatus("busy", `Recording point ${index + 1} of ${count}`, "Each laptop scan takes 2–4 seconds.");
    const payload = await api("/api/wifi/scan");
    const list = payload.networks || [];
    let row = null;
    if (state.apMatchMode === "strongest" && net.ssid) {
      const matches = list
        .filter((item) => item.ssid === net.ssid && item.signal_dbm !== null && item.signal_dbm !== undefined)
        .sort((a, b) => Number(b.signal_dbm) - Number(a.signal_dbm));
      row = matches[0] || null;
    } else {
      row = list.find((item) => String(item.bssid).toLowerCase() === String(net.bssid).toLowerCase()) || null;
    }
    if (row && row.signal_dbm !== null && row.signal_dbm !== undefined) {
      const v = Number(row.signal_dbm);
      if (v >= -95 && v <= -20) {
        values.push(v);
        pushLiveSample(v);
      }
      usedBssid = row.bssid || usedBssid;
      usedChannel = row.channel ?? usedChannel;
      state.live.channel = usedChannel;
      renderLive({ force: true });
    }
    if (index < count - 1) await sleep(250);
  }
  const summary = summarizeSamples(values, count, 8);
  if (summary.tooFew) {
    setRecordingUi(false, 0, "Not enough fresh readings, move closer or retry.");
    setMsg("record-msg", "Not enough fresh readings, move closer or retry.", "is-error");
    setStatus("error", "Not enough readings", "Move closer or retry.");
    return;
  }
  checkMixedSources("laptop");
  const distM = distanceToRouter(x, y);
  state.points.push({
    x,
    y,
    distance_m: distM,
    dbm: summary.median,
    mean: summary.mean,
    sigma: summary.sigma,
    spread: summary.spread,
    samples: summary.kept,
    missed: summary.missed,
    missing: summary.noReliableSignal,
    noReliableSignal: summary.noReliableSignal,
    weakOrUnstable: summary.weakOrUnstable,
    bssid: usedBssid,
    channel: usedChannel,
    sourceMode: state.sourceMode,
    source: "laptop",
    time: new Date().toISOString(),
  });
  state.suggestion = null;
  const msg = summary.noReliableSignal
    ? `No reliable signal (${summary.median.toFixed(1)} dBm < -90).`
    : `Saved ${summary.median.toFixed(1)} dBm (±${summary.spread.toFixed(1)} dB, ${summary.kept} samples).`;
  setRecordingUi(false, 1, msg);
  setMsg("record-msg", msg, summary.noReliableSignal || summary.sigma > 6 ? "is-error" : "is-ok");
  setStatus(summary.noReliableSignal ? "error" : "ok", summary.noReliableSignal ? "No reliable signal" : "Point saved", msg);
  afterPoint();
}

async function recordBoard() {
  const { x, y } = state.selected;
  const samples = Math.max(8, state.settings.samples);
  if (state.sourceMode === "wifi" && state.network?.bssid && state.network?.channel) {
    const bssidKey = normBssid(state.network.bssid);
    const t0 = Date.now() / 1000;
    const seenSeq = new Set();
    const collected = [];
    let missed = 0;
    pipeLog("RECORD_START", { x, y, bssid: bssidKey, ch: state.network.channel, samples, t0 });

    setStatus("busy", "Tracking fresh beacons…", `${samples} samples on ch ${state.network.channel}`);
    setRecordingUi(true, 0.05, `Tracking ${samples} fresh readings…`);

    let useScanFallback = false;
    try {
      const res = await api("/api/track", {
        method: "POST",
        body: JSON.stringify({ bssid: bssidKey, channel: state.network.channel, samples }),
      });
      if (res.fallback === "scan") useScanFallback = true;
    } catch {
      useScanFallback = true;
    }

    if (!useScanFallback) {
      for (let attempt = 0; attempt < 80; attempt += 1) {
        await sleep(250);
        const tr = await api("/api/track");
        for (const s of tr.samples || []) {
          const seqKey = `${s.seq}-${s.rx_ts}`;
          if ((s.rx_ts ?? s.ts ?? 0) >= t0 - 0.5 && !seenSeq.has(seqKey)) {
            seenSeq.add(seqKey);
            collected.push(Number(s.rssi));
            pushLiveSample(Number(s.rssi));
          }
        }
        missed = tr.missed || 0;
        setRecordingUi(true, (collected.length + missed) / samples, `Tracking ${collected.length}/${samples} fresh (${missed} missed)…`);
        renderLive({ force: true });
        if (!tr.tracking) {
          if (tr.error && !collected.length) {
            useScanFallback = true;
            break;
          }
          break;
        }
      }
    }

    if (useScanFallback) {
      pipeLog("RECORD_FALLBACK", "Using SCAN loop for fresh samples");
      for (let sIdx = 0; sIdx < samples && collected.length < samples; sIdx += 1) {
        await api("/api/source/v2/scan", { method: "POST" }).catch(() => null);
        for (let w = 0; w < 14; w += 1) {
          await sleep(450);
          const scan = await api("/api/source/v2/scan");
          if (!scan.scanning) break;
        }
        const pipe = await api(`/api/pipeline?bssid=${encodeURIComponent(bssidKey)}`);
        const rec = pipe.selected_record;
        if (rec && rec.rx_ts > t0 && !seenSeq.has(rec.seq)) {
          seenSeq.add(rec.seq);
          collected.push(Number(rec.rssi));
          pushLiveSample(Number(rec.rssi));
          renderLive({ force: true });
        } else {
          missed += 1;
        }
        setRecordingUi(true, (sIdx + 1) / samples, `SCAN sample ${collected.length}/${samples}…`);
      }
    }

    const summary = summarizeSamples(collected, samples, 8);
    pipeLog("RECORD_DONE", { collected: collected.length, missed, summary });
    if (summary.tooFew) {
      setRecordingUi(false, 0, `Not enough fresh readings (got ${summary.kept}, need 8). Move closer or retry.`);
      setMsg("record-msg", `Not enough fresh readings (got ${summary.kept}, need 8). Move closer or retry.`, "is-error");
      setStatus("error", "Not enough readings", "Move closer or retry.");
      return;
    }
    checkMixedSources("board");
    const distM = distanceToRouter(x, y);
    state.points.push({
      x,
      y,
      distance_m: distM,
      dbm: summary.median,
      mean: summary.mean,
      sigma: summary.sigma,
      spread: summary.spread,
      samples: summary.kept,
      missed: summary.missed,
      missing: summary.noReliableSignal,
      noReliableSignal: summary.noReliableSignal,
      weakOrUnstable: summary.weakOrUnstable,
      bssid: bssidKey,
      channel: state.network.channel,
      sourceMode: state.sourceMode,
      source: "board",
      time: new Date().toISOString(),
    });
    state.suggestion = null;
    const flag = summary.weakOrUnstable ? " · Weak or unstable" : summary.sigma > 6 ? " · Unstable (σ>6 dB)" : "";
    const msg = summary.noReliableSignal
      ? `No reliable signal (${summary.median.toFixed(1)} dBm < -90).`
      : `Saved ${summary.median.toFixed(1)} dBm (±${summary.spread.toFixed(1)} dB, ${summary.kept} fresh)${flag}.`;
    setRecordingUi(false, 1, msg);
    setMsg("record-msg", msg, summary.noReliableSignal || summary.sigma > 6 ? "is-error" : "is-ok");
    setStatus(summary.noReliableSignal ? "error" : "ok", summary.noReliableSignal ? "No reliable signal" : "Point saved", msg);
    afterPoint();
    return;
  }

  if (!(await ensureRoomInBackend())) return;
  setStatus("busy", "Recording…", "Stand still. AirTrace averages the readings.");
  const started = await api("/api/points/record", {
    method: "POST",
    body: JSON.stringify({ x, y, samples, timeout_s: Math.max(8, samples * 2 + 6) }),
  });
  setRecordingUi(true, started.progress || 0, `Recording at x ${x.toFixed(2)} m, y ${y.toFixed(2)} m…`);

  for (let attempt = 0; attempt < 200; attempt += 1) {
    await sleep(400);
    const payload = await api("/api/points");
    if (payload.recording?.active) {
      const ratio = payload.recording.progress ?? 0;
      const got = payload.recording.samples ?? 0;
      const target = payload.recording.target_samples ?? samples;
      setRecordingUi(true, ratio, `Recording ${got} of ${target} readings…`);
      if (payload.recording.median_dbm !== null && payload.recording.median_dbm !== undefined) {
        pushLiveSample(payload.recording.median_dbm);
        state.live.channel = state.network?.channel ?? null;
        renderLive({ force: true });
      }
      continue;
    }
    const result = payload.last_result || {};
    if (result.accepted) {
      checkMixedSources("board");
      state.points = (payload.points || []).map((row) => {
        const dbm = Number(row.median_dbm);
        return {
          id: row.id,
          x: Number(row.x),
          y: Number(row.y),
          distance_m: distanceToRouter(Number(row.x), Number(row.y)),
          dbm: Math.round(dbm * 10) / 10,
          mean: Math.round(dbm * 10) / 10,
          sigma: row.std_db !== undefined && row.std_db !== null ? Math.round(Number(row.std_db) * 100) / 100 : 0,
          spread: row.std_db !== undefined && row.std_db !== null ? Math.round(Number(row.std_db) * 10) / 10 : 0,
          samples: row.samples,
          missed: 0,
          missing: dbm < -90,
          noReliableSignal: dbm < -90,
          weakOrUnstable: false,
          bssid: state.network?.bssid || "esp32",
          channel: state.network?.channel ?? state.txConfig.channel ?? 6,
          sourceMode: state.sourceMode,
          source: "board",
          time: row.timestamp || new Date().toISOString(),
        };
      });
      state.suggestion = null;
      const msg = `Saved ${Number(result.median_dbm).toFixed(1)} dBm.`;
      setRecordingUi(false, 1, msg);
      setMsg("record-msg", msg, "is-ok");
      setStatus("ok", "Point saved", `${Number(result.median_dbm).toFixed(1)} dBm · ESP32`);
      afterPoint();
    } else {
      setRecordingUi(false, 0, "");
      const reason = result.message || "The recording was not saved.";
      setMsg("record-msg", reason, "is-error");
      setStatus("error", "Point not saved", reason, { label: "Try again", run: recordBoard });
    }
    return;
  }
  setRecordingUi(false, 0, "");
  setMsg("record-msg", "The recording did not finish. Press Record again.", "is-error");
  setStatus("error", "Recording timed out", "Check the board and press Record again.");
}

async function recordPoint() {
  if (state.recording) return;
  if (!state.selected) {
    toast("Click a cell on the map first.", "error");
    return;
  }
  if (state.sourceMode !== "tx" && !state.network) {
    toast("Pick a Wi-Fi network in step 2 first.", "error");
    return;
  }
  if (state.sourceMode === "tx" && !state.txConfig.active) {
    toast("Activate ESP32 transmitter in step 2 first.", "error");
    return;
  }
  if (!state.demo && !state.connected) {
    toast("Connect the ESP32, or turn on Demo Mode.", "error");
    return;
  }
  if (state.demo) {
    try {
      await recordDemo();
    } catch (error) {
      setRecordingUi(false, 0, "");
      setMsg("record-msg", error.message, "is-error");
    }
    return;
  }
  if (state.sourceKind !== "board" && state.sourceKind !== "laptop" && state.sourceKind !== "tx") {
    toast("Choose the signal source in step 2, then record.", "error");
    return;
  }
  try {
    if (state.sourceKind === "laptop") await recordLaptop();
    else await recordBoard();
  } catch (error) {
    setRecordingUi(false, 0, "");
    setMsg("record-msg", error.message, "is-error");
    setStatus("error", "Recording failed", error.message, { label: "Try again", run: recordPoint });
  }
}

function autosaveSession() {
  try {
    if (!state.points.length) return;
    localStorage.setItem(AUTOSAVE_KEY, JSON.stringify(sessionPayload()));
  } catch {
    /* ignore storage quota */
  }
}

function recoverSession() {
  try {
    const raw = localStorage.getItem(AUTOSAVE_KEY);
    if (!raw) return;
    const blob = new Blob([raw], { type: "application/json" });
    loadSessionFile(blob);
  } catch {
    toast("Could not recover autosaved session.", "error");
  }
}

function afterPoint() {
  rebuildEstimator();
  renderSteps();
  renderLive({ force: true });
  updateViewToggle();
  paint();
  updateExportButtons();
  autosaveSession();
}

function updateViewToggle() {
  const btn2d = $("view-2d");
  const btn3d = $("view-3d");
  const resetBtn = $("reset-3d-btn");
  if (btn3d) {
    btn3d.disabled = false;
    btn3d.classList.toggle("is-active", state.viewMode === "3d");
    btn3d.setAttribute("aria-pressed", String(state.viewMode === "3d"));
  }
  if (btn2d) {
    btn2d.classList.toggle("is-active", state.viewMode === "2d");
    btn2d.setAttribute("aria-pressed", String(state.viewMode === "2d"));
  }
  if (resetBtn) resetBtn.hidden = state.viewMode !== "3d";
  const canvas = $("map-canvas");
  if (canvas) canvas.style.cursor = state.viewMode === "3d" ? "grab" : "crosshair";
}

function setViewMode(mode) {
  const next = mode === "3d" ? "3d" : "2d";
  state.viewMode = next;
  $("map-tooltip").hidden = true;
  updateViewToggle();
  if (next === "3d" && state.points.length >= 1) {
    const loader = $("map-loading");
    if (loader) loader.hidden = false;
    requestAnimationFrame(() => {
      paint();
      setTimeout(() => {
        if (loader) loader.hidden = true;
      }, 180);
    });
  } else {
    paint();
  }
}

async function undoLast() {
  if (!state.points.length) {
    toast("No point to undo.", "error");
    return;
  }
  const last = state.points[state.points.length - 1];
  try {
    if (last.id !== undefined) {
      await api(`/api/points/${last.id}`, { method: "DELETE" });
    }
    state.points.pop();
    const payload = state.connected && !state.demo ? await api("/api/points").catch(() => null) : null;
    if (payload) {
      state.points = (payload.points || []).map((row) => ({
        id: row.id,
        x: Number(row.x),
        y: Number(row.y),
        dbm: Number(row.median_dbm),
        samples: row.samples,
        source: "board",
        time: row.timestamp,
      }));
    }
    setMsg("record-msg", "Last point removed.");
    afterPoint();
  } catch (error) {
    toast(`Could not undo: ${error.message}`, "error");
  }
}

async function clearAll() {
  if (!state.points.length) {
    toast("There are no points to clear.", "error");
    return;
  }
  if (!window.confirm(`Delete all ${state.points.length} points in this session? This cannot be undone.`)) return;
  try {
    if (!state.demo && state.points.some((point) => point.id !== undefined)) {
      await api("/api/points/clear", { method: "POST", body: "{}" });
    }
    state.points = [];
    state.selected = null;
    setMsg("record-msg", "All points cleared.");
    renderSelection();
    afterPoint();
  } catch (error) {
    toast(`Could not clear: ${error.message}`, "error");
  }
}

// --------------------------------------------------------------------------
// Heatmap maths and drawing
// --------------------------------------------------------------------------

function smoothingRadius() {
  return 1.2 + (state.settings.smoothing / 100) * 4.8;
}

function predictAt(x, y) {
  if (!state.points.length) return null;
  if (!state.estimator) rebuildEstimator();
  return state.estimator ? state.estimator.predict(x, y) : null;
}

function interpolateAt(x, y) {
  const pred = predictAt(x, y);
  return pred ? pred.value : null;
}

function stretchRange() {
  if (!state.settings.stretchScale) return null;
  const valid = state.points.filter((p) => !p.missing && !p.noReliableSignal && Number.isFinite(p.dbm));
  if (valid.length < 2) return null;
  const lo = Math.min(...valid.map((p) => p.dbm));
  const hi = Math.max(...valid.map((p) => p.dbm));
  if (hi - lo < 3) return null;
  return { min: lo, max: hi };
}

function rampStops() {
  return colourStopsFor(stretchRange());
}

function colorFor(dbm) {
  return colour(dbm, stretchRange());
}

function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

function buildHeatImage(widthPx, heightPx) {
  const { length, width } = state.room;
  const off = document.createElement("canvas");
  off.width = widthPx;
  off.height = heightPx;
  const ctx = off.getContext("2d");
  const image = ctx.createImageData(widthPx, heightPx);
  const radius = smoothingRadius();
  for (let row = 0; row < heightPx; row += 1) {
    const y = width - ((row + 0.5) / heightPx) * width;
    for (let col = 0; col < widthPx; col += 1) {
      const x = ((col + 0.5) / widthPx) * length;
      const pred = predictAt(x, y);
      if (!pred) continue;
      const color = colorFor(pred.value);
      let alpha = 235;
      if (pred.predictedOnly && state.settings.mask) {
        // Subtle diagonal hatch for predicted cells beyond measured range
        const hatch = ((row + col) % 6) < 2;
        alpha = hatch ? 115 : 195;
      }
      if (state.showConfidence) {
        const conf = clamp(1 - Math.max(0, pred.std - 2.0) / 8.0, 0.22, 1);
        alpha = Math.round(alpha * conf);
      }
      const index = (row * widthPx + col) * 4;
      image.data[index] = color[0];
      image.data[index + 1] = color[1];
      image.data[index + 2] = color[2];
      image.data[index + 3] = alpha;
    }
  }
  ctx.putImageData(image, 0, 0);
  return off;
}

function drawScene(ctx, width, height, { chrome = false } = {}) {
  const ink = cssVar("--ink");
  const muted = cssVar("--muted");
  const card = cssVar("--map-card");
  const line = cssVar("--line");
  const accent = cssVar("--accent");

  ctx.clearRect(0, 0, width, height);
  ctx.fillStyle = card;
  ctx.fillRect(0, 0, width, height);

  const top = chrome ? 118 : 30;
  const bottom = chrome ? 128 : 34;
  const left = chrome ? 92 : 40;
  const right = chrome ? 64 : 40;
  const innerW = Math.max(10, width - left - right);
  const innerH = Math.max(10, height - top - bottom);

  if (chrome) {
    ctx.fillStyle = ink;
    ctx.font = "700 46px Segoe UI, system-ui, sans-serif";
    ctx.fillText("Wi-Fi signal heatmap", left, 66);
    ctx.fillStyle = muted;
    ctx.font = "400 24px Segoe UI, system-ui, sans-serif";
    const subtitle = state.network
      ? `${state.network.ssid || "(hidden network)"} · channel ${state.network.channel ?? "—"} · ${state.room.length.toFixed(1)} × ${state.room.width.toFixed(1)} m`
      : "No network chosen";
    ctx.fillText(subtitle, left, 98);
  }

  if (!roomValid()) {
    ctx.fillStyle = muted;
    ctx.font = "600 26px Segoe UI, system-ui, sans-serif";
    ctx.textAlign = "center";
    ctx.fillText("Set the room size first.", width / 2, height / 2);
    ctx.textAlign = "left";
    return;
  }

  const scale = Math.min(innerW / state.room.length, innerH / state.room.width);
  const roomW = state.room.length * scale;
  const roomH = state.room.width * scale;
  const ox = left + (innerW - roomW) / 2;
  const oy = top + (innerH - roomH) / 2;

  const toPx = (x, y) => [ox + x * scale, oy + (state.room.width - y) * scale];

  // room floor
  ctx.fillStyle = cssVar("--bg");
  ctx.fillRect(ox, oy, roomW, roomH);

  ctx.save();
  ctx.beginPath();
  ctx.rect(ox, oy, roomW, roomH);
  ctx.clip();

  if (state.sketch) {
    ctx.globalAlpha = state.settings.sketchOpacity / 100;
    ctx.drawImage(state.sketch, ox, oy, roomW, roomH);
    ctx.globalAlpha = 1;
  }

  if (state.points.length) {
    const heat = buildHeatImage(180, Math.max(40, Math.round((180 * state.room.width) / state.room.length)));
    ctx.imageSmoothingEnabled = true;
    ctx.drawImage(heat, ox, oy, roomW, roomH);
  }
  ctx.restore();

  // grid
  const cellPx = state.preset * scale;
  if (cellPx >= 14) {
    ctx.strokeStyle = line;
    ctx.globalAlpha = 0.75;
    ctx.lineWidth = chrome ? 1.4 : 1;
    for (let x = 0; x <= state.room.length + 1e-6; x += state.preset) {
      const [px] = toPx(x, 0);
      ctx.beginPath();
      ctx.moveTo(px, oy);
      ctx.lineTo(px, oy + roomH);
      ctx.stroke();
    }
    for (let y = 0; y <= state.room.width + 1e-6; y += state.preset) {
      const [, py] = toPx(0, y);
      ctx.beginPath();
      ctx.moveTo(ox, py);
      ctx.lineTo(ox + roomW, py);
      ctx.stroke();
    }
    ctx.globalAlpha = 1;
  }

  // adaptive distance rings around router
  const txPos = state.estimator?.txPos || resolveRouterPosition(state.router, state.room, state.points, state.settings);
  if (txPos && (state.router.mode !== "unknown" || txPos.estimated)) {
    const [txPx, txPy] = toPx(txPos.x, txPos.y);
    const maxDim = Math.max(state.room.length, state.room.width);
    const ringStep = maxDim > 40 ? 10 : maxDim > 15 ? 5 : 2;
    ctx.save();
    ctx.beginPath();
    ctx.rect(ox, oy, roomW, roomH);
    ctx.clip();
    ctx.strokeStyle = muted;
    ctx.globalAlpha = 0.28;
    ctx.lineWidth = 1;
    ctx.setLineDash([4, 4]);
    for (let r = ringStep; r <= maxDim * 1.4; r += ringStep) {
      ctx.beginPath();
      ctx.arc(txPx, txPy, r * scale, 0, Math.PI * 2);
      ctx.stroke();
    }
    ctx.setLineDash([]);
    ctx.restore();
  }

  // marked walls (multi-room mode)
  for (const w of state.walls) {
    const [x1, y1] = toPx(w.x1, w.y1);
    const [x2, y2] = toPx(w.x2, w.y2);
    ctx.save();
    ctx.strokeStyle = ink;
    ctx.lineWidth = w.type === "concrete" ? 5 : w.type === "brick" ? 4 : 2.5;
    ctx.beginPath();
    ctx.moveTo(x1, y1);
    ctx.lineTo(x2, y2);
    ctx.stroke();
    ctx.restore();
  }

  // room outline
  ctx.strokeStyle = ink;
  ctx.lineWidth = chrome ? 3 : 2;
  ctx.strokeRect(ox, oy, roomW, roomH);

  // selected cell
  if (state.selected) {
    const size = state.settings.free ? Math.max(0.5, state.preset * 0.6) : state.preset;
    const half = size / 2;
    const x0 = state.settings.free ? state.selected.x - half : Math.floor(state.selected.x / state.preset) * state.preset;
    const y0 = state.settings.free ? state.selected.y - half : Math.floor(state.selected.y / state.preset) * state.preset;
    const [px, py] = toPx(x0, Math.min(state.room.width, y0 + size));
    ctx.strokeStyle = accent;
    ctx.lineWidth = chrome ? 5 : 3.5;
    ctx.setLineDash([8, 6]);
    ctx.strokeRect(px + 1.5, py + 1.5, Math.min(roomW, size * scale) - 3, Math.min(roomH, size * scale) - 3);
    ctx.setLineDash([]);
  }

  // router / TX marker
  let routerChipPos = null;
  if (txPos) {
    if (state.router.mode === "click" || state.router.mode === "coords" || state.router.mode === "inside") {
      const [rx, ry] = toPx(clamp(txPos.x, 0, state.room.length), clamp(txPos.y, 0, state.room.width));
      routerChipPos = [rx, ry];
      ctx.beginPath();
      ctx.arc(rx, ry, chrome ? 12 : 8, 0, Math.PI * 2);
      ctx.fillStyle = accent;
      ctx.fill();
      ctx.lineWidth = 2.5;
      ctx.strokeStyle = card;
      ctx.stroke();
      ctx.fillStyle = ink;
      ctx.font = chrome ? "700 16px Segoe UI, system-ui, sans-serif" : "700 11px Segoe UI, system-ui, sans-serif";
      ctx.fillText("AP/TX", rx + 11, ry + 4);
    } else if (state.router.mode === "outside") {
      const clampedX = clamp(txPos.x, 0, state.room.length);
      const clampedY = clamp(txPos.y, 0, state.room.width);
      const [ex, ey] = toPx(clampedX, clampedY);
      const dx = txPos.x < 0 ? -18 : txPos.x > state.room.length ? 18 : 0;
      const dy = txPos.y < 0 ? 18 : txPos.y > state.room.width ? -18 : 0;
      const ax = ex + dx;
      const ay = ey + dy;
      routerChipPos = [ax, ay];
      ctx.save();
      ctx.strokeStyle = accent;
      ctx.lineWidth = 2.5;
      ctx.beginPath();
      ctx.moveTo(ax, ay);
      ctx.lineTo(ex, ey);
      ctx.stroke();
      ctx.beginPath();
      ctx.arc(ax, ay, chrome ? 10 : 7, 0, Math.PI * 2);
      ctx.fillStyle = accent;
      ctx.fill();
      ctx.strokeStyle = card;
      ctx.stroke();
      ctx.fillStyle = ink;
      ctx.font = chrome ? "700 14px Segoe UI, sans-serif" : "700 10px Segoe UI, sans-serif";
      ctx.fillText(`AP (${state.router.outsideDist}m)`, ax + 9, ay + 3);
      ctx.restore();
    } else if (state.router.mode === "unknown" && txPos.estimated) {
      const [rx, ry] = toPx(clamp(txPos.x, -2, state.room.length + 2), clamp(txPos.y, -2, state.room.width + 2));
      routerChipPos = [rx, ry];
      ctx.save();
      ctx.strokeStyle = accent;
      ctx.lineWidth = 2;
      ctx.setLineDash([5, 4]);
      if (txPos.confidenceRadius) {
        ctx.beginPath();
        ctx.arc(rx, ry, txPos.confidenceRadius * scale, 0, Math.PI * 2);
        ctx.stroke();
      }
      ctx.beginPath();
      ctx.arc(rx, ry, chrome ? 11 : 7.5, 0, Math.PI * 2);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = accent;
      ctx.font = chrome ? "700 15px Segoe UI, sans-serif" : "700 11px Segoe UI, sans-serif";
      ctx.fillText("Est. AP", rx + 10, ry + 4);
      ctx.restore();
    }
  }
  if (!chrome) updateRouterChip(routerChipPos, width, height);

  // ghost suggested point
  if (state.suggestion && !state.suggestion.done) {
    const [gx, gy] = toPx(state.suggestion.point.x, state.suggestion.point.y);
    ctx.save();
    ctx.strokeStyle = accent;
    ctx.lineWidth = 2.5;
    ctx.setLineDash([4, 4]);
    ctx.beginPath();
    ctx.arc(gx, gy, chrome ? 16 : 12, 0, Math.PI * 2);
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = accent;
    ctx.font = chrome ? "800 16px Segoe UI, system-ui, sans-serif" : "800 11px Segoe UI, system-ui, sans-serif";
    ctx.textAlign = "center";
    ctx.fillText(String(state.suggestion.index), gx, gy + 4);
    ctx.textAlign = "left";
    ctx.restore();
  }

  // 5 dB contour lines with labels
  if (state.points.length >= 2) {
    const cNx = 24;
    const cNy = 18;
    const cGrid = Array.from({ length: cNy + 1 }, (_, iy) =>
      Array.from({ length: cNx + 1 }, (__, ix) => {
        const x = (ix / cNx) * state.room.length;
        const y = (iy / cNy) * state.room.width;
        return interpolateAt(x, y);
      }),
    );
    ctx.save();
    ctx.beginPath();
    ctx.rect(ox, oy, roomW, roomH);
    ctx.clip();
    ctx.strokeStyle = "rgba(15, 23, 42, 0.38)";
    ctx.lineWidth = chrome ? 1.5 : 1;
    ctx.font = chrome ? "600 13px Segoe UI, sans-serif" : "600 10px Segoe UI, sans-serif";
    ctx.fillStyle = "rgba(15, 23, 42, 0.75)";
    for (let level = -85; level <= -35; level += 5) {
      let labeled = false;
      for (let iy = 0; iy < cNy; iy += 1) {
        for (let ix = 0; ix < cNx; ix += 1) {
          const v00 = cGrid[iy][ix];
          const v10 = cGrid[iy][ix + 1];
          const v11 = cGrid[iy + 1][ix + 1];
          const v01 = cGrid[iy + 1][ix];
          if (v00 === null || v10 === null || v11 === null || v01 === null) continue;
          const x0 = (ix / cNx) * state.room.length;
          const x1 = ((ix + 1) / cNx) * state.room.length;
          const y0 = (iy / cNy) * state.room.width;
          const y1 = ((iy + 1) / cNy) * state.room.width;
          const pts = [];
          const interp = (va, vb, xa, ya, xb, yb) => {
            if ((va < level && vb >= level) || (va >= level && vb < level)) {
              const t = (level - va) / (vb - va);
              pts.push(toPx(xa + t * (xb - xa), ya + t * (yb - ya)));
            }
          };
          interp(v00, v10, x0, y0, x1, y0);
          interp(v10, v11, x1, y0, x1, y1);
          interp(v11, v01, x1, y1, x0, y1);
          interp(v01, v00, x0, y1, x0, y0);
          if (pts.length >= 2) {
            ctx.beginPath();
            ctx.moveTo(pts[0][0], pts[0][1]);
            ctx.lineTo(pts[1][0], pts[1][1]);
            ctx.stroke();
            if (!labeled && ix > 1 && iy > 1) {
              ctx.fillText(`${level}`, pts[0][0] + 3, pts[0][1] - 2);
              labeled = true;
            }
          }
        }
      }
    }
    ctx.restore();
  }

  // points (same colour as cell beneath; grey if weakOrUnstable; 1-decimal dBm label)
  for (const point of state.points) {
    const [px, py] = toPx(point.x, point.y);
    if (point.missing || point.noReliableSignal) {
      ctx.strokeStyle = "#dc2626";
      ctx.lineWidth = 2.5;
      ctx.beginPath();
      ctx.moveTo(px - 5, py - 5);
      ctx.lineTo(px + 5, py + 5);
      ctx.moveTo(px + 5, py - 5);
      ctx.lineTo(px - 5, py + 5);
      ctx.stroke();
      continue;
    }
    const rgb = point.weakOrUnstable ? [148, 163, 184] : colorFor(point.dbm);
    ctx.beginPath();
    ctx.arc(px, py, chrome ? 10 : 6, 0, Math.PI * 2);
    ctx.fillStyle = `rgb(${rgb[0]},${rgb[1]},${rgb[2]})`;
    ctx.fill();
    ctx.lineWidth = chrome ? 3 : 2;
    ctx.strokeStyle = ink;
    ctx.stroke();

    const label = `${Number(point.dbm).toFixed(1)}`;
    ctx.font = chrome ? "700 17px Segoe UI, system-ui, sans-serif" : "700 11px Segoe UI, system-ui, sans-serif";
    ctx.textAlign = "center";
    ctx.lineWidth = chrome ? 4 : 3;
    ctx.strokeStyle = card;
    ctx.strokeText(label, px, py - (chrome ? 15 : 9));
    ctx.fillStyle = ink;
    ctx.fillText(label, px, py - (chrome ? 15 : 9));
    ctx.textAlign = "left";
  }

  // axis labels
  ctx.fillStyle = muted;
  ctx.font = chrome ? "500 20px Segoe UI, system-ui, sans-serif" : "500 12px Segoe UI, system-ui, sans-serif";
  ctx.textAlign = "center";
  const [midX, bottomY] = toPx(state.room.length / 2, 0);
  ctx.fillText(`${state.room.length.toFixed(1)} m`, midX, bottomY + (chrome ? 34 : 20));
  ctx.save();
  ctx.translate(ox - (chrome ? 30 : 16), toPx(0, state.room.width / 2)[1]);
  ctx.rotate(-Math.PI / 2);
  ctx.fillText(`${state.room.width.toFixed(1)} m`, 0, 0);
  ctx.restore();
  ctx.textAlign = "left";

  if (chrome) {
    const stops = rampStops();
    const barW = 440;
    const gradient = ctx.createLinearGradient(left, 0, left + barW, 0);
    stops.forEach((stop, index) => {
      gradient.addColorStop(index / (stops.length - 1), `rgb(${stop.color.join(",")})`);
    });
    ctx.fillStyle = gradient;
    ctx.fillRect(left, height - 80, barW, 16);
    ctx.fillStyle = muted;
    ctx.font = "500 17px Segoe UI, system-ui, sans-serif";
    ctx.fillText(`${Math.round(stops[0].value)} dBm`, left, height - 42);
    ctx.textAlign = "right";
    ctx.fillText(`${Math.round(stops[stops.length - 1].value)} dBm`, left + barW, height - 42);
    ctx.textAlign = "left";
    const rel = state.settings.stretchScale ? "Relative colours · " : "";
    ctx.fillText(`${rel}● Measured   ░ Predicted`, left + barW + 24, height - 64);
    ctx.textAlign = "right";
    ctx.fillText(`${state.points.filter((p) => !p.missing).length} points · ${formatDate()}`, width - right, height - 42);
    ctx.textAlign = "left";
  }

  if (!state.points.length) {
    ctx.fillStyle = muted;
    ctx.font = chrome ? "600 30px Segoe UI, system-ui, sans-serif" : "600 15px Segoe UI, system-ui, sans-serif";
    ctx.textAlign = "center";
    ctx.fillText("Click a cell, then press Record.", ox + roomW / 2, oy + roomH / 2);
    ctx.textAlign = "left";
  }
}

function sceneContext() {
  const txPos = state.estimator?.txPos || resolveRouterPosition(state.router, state.room, state.points, state.settings);
  return {
    room: state.room,
    points: state.points,
    settings: state.settings,
    network: state.network,
    txPos,
    predictAt,
    interpolateAt,
    colorFor,
    rampStops,
    cssVar,
    formatDate,
  };
}

function paint() {
  const canvas = $("map-canvas");
  if (!canvas) return;
  const rect = canvas.getBoundingClientRect();
  if (rect.width < 10 || rect.height < 10) return;
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  canvas.width = Math.round(rect.width * dpr);
  canvas.height = Math.round(rect.height * dpr);
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  if (state.viewMode === "3d") {
    hitTargets3d = surface3d.draw(ctx, rect.width, rect.height, sceneContext(), { chrome: false });
    $("map-empty").hidden = roomValid() && state.points.length >= 1 ? true : state.viewMode === "3d";
  } else {
    hitTargets3d = [];
    drawScene(ctx, rect.width, rect.height, { chrome: false });
    $("map-empty").hidden = roomValid();
  }
}

function canvasToRoom(clientX, clientY) {
  const canvas = $("map-canvas");
  const rect = canvas.getBoundingClientRect();
  const chrome = false;
  const top = chrome ? 118 : 30;
  const bottom = chrome ? 128 : 34;
  const left = chrome ? 92 : 40;
  const right = chrome ? 64 : 40;
  const innerW = rect.width - left - right;
  const innerH = rect.height - top - bottom;
  const scale = Math.min(innerW / state.room.length, innerH / state.room.width);
  const roomW = state.room.length * scale;
  const roomH = state.room.width * scale;
  const ox = left + (innerW - roomW) / 2;
  const oy = top + (innerH - roomH) / 2;
  const localX = clientX - rect.left;
  const localY = clientY - rect.top;
  const x = (localX - ox) / scale;
  const y = state.room.width - (localY - oy) / scale;
  if (x < 0 || y < 0 || x > state.room.length || y > state.room.width) return null;
  return { x, y };
}

function onMapClick(event) {
  if (state.viewMode === "3d") {
    const rect = $("map-canvas").getBoundingClientRect();
    const lx = event.clientX - rect.left;
    const ly = event.clientY - rect.top;
    const hit = hitTargets3d.find((t) => Math.hypot(t.sx - lx, t.sy - ly) <= t.r);
    if (hit) {
      const tip = $("map-tooltip");
      tip.hidden = false;
      tip.textContent = `${hit.point.x.toFixed(1)} m, ${hit.point.y.toFixed(1)} m · ${Math.round(hit.point.dbm)} dBm (measured)`;
      tip.style.left = `${lx}px`;
      tip.style.top = `${ly}px`;
    }
    return;
  }
  if (!roomValid()) {
    toast("Set the room size in step 3 first.", "error");
    return;
  }
  const spot = canvasToRoom(event.clientX, event.clientY);
  if (!spot) return;
  if (state.wallDraw.active) {
    if (!state.wallDraw.start) {
      state.wallDraw.start = { x: Math.round(spot.x * 10) / 10, y: Math.round(spot.y * 10) / 10 };
      setMsg("wall-draw-msg", "Now click the second endpoint of the wall.");
    } else {
      state.walls.push({
        x1: state.wallDraw.start.x,
        y1: state.wallDraw.start.y,
        x2: Math.round(spot.x * 10) / 10,
        y2: Math.round(spot.y * 10) / 10,
        type: $("wall-draw-type")?.value || "drywall",
      });
      state.wallDraw.start = null;
      state.wallDraw.active = false;
      setMsg("wall-draw-msg", `Wall added (${state.walls.length} total). Click "Draw wall" for another.`);
      rebuildEstimator();
      paint();
    }
    return;
  }
  if (state.step === 3 && state.router.mode === "click") {
    state.router.x = Math.round(spot.x * 10) / 10;
    state.router.y = Math.round(spot.y * 10) / 10;
    const lbl = $("router-xy-label");
    if (lbl) lbl.textContent = `${state.router.x.toFixed(1)}, ${state.router.y.toFixed(1)} m`;
    rebuildEstimator();
    renderLive();
    paint();
    toast(`Router placed at x ${state.router.x.toFixed(1)} m, y ${state.router.y.toFixed(1)} m.`, "ok");
    return;
  }
  if (state.step < 4 && !stepValid(1)) {
    toast("Connect the ESP32, or turn on Demo Mode, first.", "error");
    return;
  }
  if (state.suggestion && !state.suggestion.done && Math.hypot(spot.x - state.suggestion.point.x, spot.y - state.suggestion.point.y) < 0.8) {
    selectCell(state.suggestion.point.x, state.suggestion.point.y);
    return;
  }
  if (!state.points.length && state.step < 4 && stepValid(1) && stepValid(2)) {
    setStep(4, { force: true });
  }
  selectCell(spot.x, spot.y);
}

function onMapMove(event) {
  if (state.viewMode === "3d") {
    if (drag3d) return;
    const rect = $("map-canvas").getBoundingClientRect();
    const lx = event.clientX - rect.left;
    const ly = event.clientY - rect.top;
    const hit = hitTargets3d.find((t) => Math.hypot(t.sx - lx, t.sy - ly) <= t.r);
    const tip = $("map-tooltip");
    if (!hit) {
      tip.hidden = true;
      return;
    }
    tip.hidden = false;
    tip.textContent = `${hit.point.x.toFixed(1)} m, ${hit.point.y.toFixed(1)} m · ${Math.round(hit.point.dbm)} dBm (measured)`;
    tip.style.left = `${lx}px`;
    tip.style.top = `${ly}px`;
    return;
  }
  if (!roomValid() || !state.points.length) {
    $("map-tooltip").hidden = true;
    return;
  }
  const spot = canvasToRoom(event.clientX, event.clientY);
  if (!spot) {
    $("map-tooltip").hidden = true;
    return;
  }
  const value = interpolateAt(spot.x, spot.y);
  const tip = $("map-tooltip");
  if (value === null) {
    tip.hidden = true;
    return;
  }
  const rect = $("canvas-wrap").getBoundingClientRect();
  tip.hidden = false;
  tip.textContent = `${spot.x.toFixed(1)} m, ${spot.y.toFixed(1)} m · ${value.toFixed(0)} dBm`;
  tip.style.left = `${event.clientX - rect.left}px`;
  tip.style.top = `${event.clientY - rect.top}px`;
}

// --------------------------------------------------------------------------
// Live signal card
// --------------------------------------------------------------------------

function drawSparkline() {
  const canvas = $("live-sparkline");
  if (!canvas) return;
  const ctx = canvas.getContext("2d");
  const w = canvas.width;
  const h = canvas.height;
  ctx.clearRect(0, 0, w, h);
  ctx.fillStyle = cssVar("--bg") || "#080d14";
  ctx.fillRect(0, 0, w, h);
  if (state.liveHistory.length < 2) return;
  const now = Date.now();
  const minT = now - 30000;
  ctx.strokeStyle = cssVar("--accent") || "#2dd4bf";
  ctx.lineWidth = 2;
  ctx.beginPath();
  state.liveHistory.forEach((pt, idx) => {
    const x = clamp((pt.ts - minT) / 30000, 0, 1) * w;
    const y = h - clamp((pt.rssi - -95) / 65, 0, 1) * (h - 6) - 3;
    if (idx === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  });
  ctx.stroke();
}

function qualityWithHysteresis(dbm) {
  if (dbm === null || dbm === undefined) return null;
  const candidate = qualityFor(dbm);
  const now = Date.now();
  if (!state.live.band) {
    state.live.band = candidate;
    state.live.bandAt = now;
    return candidate;
  }
  if (candidate.key === state.live.band.key) {
    state.live.bandAt = now;
    return state.live.band;
  }
  // 2 dB hysteresis for 1 s before switching quality word
  const prev = state.live.band;
  const margin = dbm > prev.max ? dbm - prev.max : prev.min - dbm;
  if (margin >= 2 && now - state.live.bandAt >= 1000) {
    state.live.band = candidate;
    state.live.bandAt = now;
  }
  return state.live.band;
}

function selectedSourceLabel() {
  if (state.demo) return DEMO_SOURCE;
  if (state.sourceMode === "tx") return `ESP32 TX (ch ${state.txConfig.channel ?? 6})`;
  return state.network?.ssid || state.network?.bssid || "Wi-Fi";
}

// [LIVE UI & STATUS]
// Updates the live RSSI card (hides value until $STATUS confirms source, shows
// dash on NO_SIGNAL or >2s stale) and sets the green/amber "Measuring:" status bar.
function renderLive({ force = false } = {}) {
  const now = Date.now();
  if (!force && now - state.live.lastRenderAt < 500) return;
  state.live.lastRenderAt = now;

  const ageMs = state.live.lastFreshAt ? now - state.live.lastFreshAt : Infinity;
  const stale2s = ageMs > 2000;
  const unconfirmed =
    !state.demo &&
    (state.sourceKind === "board" || state.sourceKind === "tx") &&
    !state.sourceConfirmed;
  const noSignal = !unconfirmed && (state.noSignal || state.live.misses >= 3 || (stale2s && ageMs > 9000));
  const rssi = unconfirmed || stale2s || noSignal ? null : state.live.rssi;

  const rssiEl = $("live-rssi");
  rssiEl.style.opacity = unconfirmed || stale2s ? "0.45" : "1";
  rssiEl.innerHTML = `${rssi === null || rssi === undefined ? "—" : Number(rssi).toFixed(1)}<small>dBm</small>`;

  const recentVals = state.liveHistory.slice(-10).map((p) => p.rssi);
  let spreadTxt = "";
  if (recentVals.length >= 2 && !stale2s && !unconfirmed && !noSignal) {
    const mean = recentVals.reduce((a, b) => a + b, 0) / recentVals.length;
    const sd = Math.sqrt(recentVals.reduce((a, b) => a + (b - mean) ** 2, 0) / recentVals.length);
    spreadTxt = `± ${sd.toFixed(1)} dB`;
  }
  if ($("live-spread")) $("live-spread").textContent = spreadTxt;
  if ($("live-raw")) {
    $("live-raw").textContent =
      state.live.raw !== null && !stale2s && !unconfirmed && !noSignal
        ? `Raw: ${Math.round(state.live.raw)} dBm`
        : "Raw: —";
  }

  $("live-network").textContent = state.network?.ssid || "—";
  $("live-channel").textContent = state.network?.channel ?? state.live.channel ?? "—";
  $("live-points").textContent = String(state.points.length);
  const distEl = $("live-distance");
  if (distEl) {
    distEl.textContent = state.selected ? `${distanceToRouter(state.selected.x, state.selected.y).toFixed(1)} m` : "—";
  }

  const source = state.demo
    ? DEMO_SOURCE
    : state.sourceKind === "laptop"
      ? "Laptop scan"
      : state.connected
        ? `ESP32 · ${state.port || "connected"}`
        : "—";
  $("live-source").textContent = source;

  const band = qualityWithHysteresis(rssi);
  const pct = signalPct(rssi);
  const quality = $("live-quality");
  if (unconfirmed) {
    quality.textContent =
      state.sourceMode === "tx" ? "Not measuring ESP32 TX yet" : "Not measuring selected Wi-Fi yet";
    quality.className = "r-quality";
  } else if (noSignal) {
    quality.textContent =
      state.sourceMode === "tx" ? "ESP32 TX not heard at this spot" : "Wi-Fi not heard at this spot";
    quality.className = "r-quality q-poor";
  } else if (stale2s) {
    quality.textContent = "Waiting for signal…";
    quality.className = "r-quality";
  } else {
    quality.textContent = band ? `${band.word} · ${pct}%` : "Waiting for signal…";
    quality.className = `r-quality${band ? ` q-${band.key}` : ""}`;
  }

  if (!state.demo && (state.sourceKind === "board" || state.sourceKind === "tx")) {
    const label = `Measuring: ${selectedSourceLabel()}`;
    if (!state.connected) {
      setStatus("busy", label, "Waiting for RX connection.");
    } else if (unconfirmed) {
      setStatus("busy", label, `${state.sourceReason || "Configuring selected source"}.`);
    } else if (noSignal) {
      setStatus("busy", label, "No signal detected.");
    } else if (stale2s || rssi === null || rssi === undefined) {
      setStatus("busy", label, "No recent measurements.");
    } else {
      setStatus("ok", label, `${Number(rssi).toFixed(0)} dBm (${band?.word || ""})`);
    }
  }

  drawSparkline();
  renderStartupChecks();

  $("sim-badge").hidden = !state.demo;
  $("source-note").innerHTML = state.demo
    ? "<b>Simulated.</b> Every point and every live number is generated. Do not present it as a measurement."
    : "<b>Real data.</b> Demo Mode is off. Every point comes from the ESP32.";

  $("live-note").textContent = state.demo
    ? "Demo readings are generated in the browser. They are labelled Simulated."
    : "The number is the median of the last 10 fresh samples.";
}

async function checkReading() {
  const out = $("check-reading-result");
  if (!out) return;
  out.hidden = false;
  if (state.sourceMode === "tx") {
    out.className = "r-msg";
    out.textContent = "ESP32 TX mode: router scan comparison is only used in Router/Wi-Fi mode.";
    return;
  }
  if (!state.network?.bssid) {
    out.className = "r-msg is-error";
    out.textContent = "Select a Wi-Fi network first.";
    return;
  }
  const btn = $("check-reading-btn");
  if (btn) btn.disabled = true;
  out.className = "r-msg";
  out.textContent = "Running fresh Wi-Fi scan to check reading…";
  try {
    await api("/api/source/v2/scan", { method: "POST" });
    let scan = null;
    for (let attempt = 0; attempt < 40; attempt += 1) {
      await sleep(500);
      scan = await api("/api/source/v2/scan");
      if (!scan.scanning) break;
    }
    const targetBssid = normBssid(state.network.bssid);
    const match = (scan?.rows || []).find((row) => normBssid(row.bssid) === targetBssid);
    if (!match || match.rssi === null || match.rssi === undefined) {
      out.className = "r-msg is-error";
      out.textContent = "Selected network was not heard in the fresh scan.";
      return;
    }
    const scanRssi = Math.round(Number(match.rssi));
    const liveRssi =
      state.sourceConfirmed && !state.noSignal && state.live.rssi !== null
        ? Math.round(Number(state.live.rssi))
        : null;
    if (liveRssi === null) {
      out.className = "r-msg";
      out.textContent = `Scan says ${scanRssi} dBm; no verified live reading yet.`;
      return;
    }
    const diff = Math.abs(scanRssi - liveRssi);
    const baseText = `Scan says ${scanRssi} dBm, live reading ${liveRssi} dBm.`;
    if (diff > 6) {
      out.className = "r-msg is-error";
      out.textContent = `${baseText} Significant RSSI difference detected. Check source selection and measurement accuracy.`;
    } else {
      out.className = "r-msg is-ok";
      out.textContent = baseText;
    }
  } catch (error) {
    out.className = "r-msg is-error";
    out.textContent = `Check Reading failed: ${error.message}`;
  } finally {
    if (btn) btn.disabled = false;
  }
}

// --------------------------------------------------------------------------
// WebSocket: real live RSSI
// --------------------------------------------------------------------------

function connectSocket() {
  if (state.ws) {
    try {
      state.ws.close();
    } catch {
      /* ignore */
    }
    state.ws = null;
  }
  const protocol = location.protocol === "https:" ? "wss" : "ws";
  try {
    const socket = new WebSocket(`${protocol}://${location.host}/ws`);
    state.ws = socket;
    socket.onmessage = (event) => {
      if (state.demo) return;
      try {
        const snapshot = JSON.parse(event.data);
        const link = snapshot.link || {};
        const v2 = link.v2_source || {};
        const bootCount = Number(v2.boot_count || 0);
        if (bootCount > state.lastBootCount) {
          state.lastBootCount = bootCount;
          clearLiveState();
        }
        const expectedMode = state.sourceMode === "tx" ? "link" : "router";
        const modeMatches = !link.measure_mode || link.measure_mode === expectedMode;
        const verified = Boolean(link.source_verified) && modeMatches;
        state.sourceConfirmed = verified;
        state.noSignal = Boolean(link.no_signal);
        if (v2.restarted) state.sourceReason = "RX board restarted";
        else if (!modeMatches || (v2.reported && v2.desired && v2.reported !== v2.desired)) state.sourceReason = "Source mismatch";
        else if (v2.desired === "AP" && !v2.status_verified) state.sourceReason = "Waiting for AP confirmation";
        else if (!verified) state.sourceReason = "Configuring selected source";
        else state.sourceReason = "";

        const rssi = link.rssi;
        if (verified && !state.noSignal && rssi !== undefined && rssi !== null && Number(rssi) >= -95 && Number(rssi) <= -20) {
          pushLiveSample(Number(rssi));
        } else if (!verified) {
          clearLiveState();
        } else if (state.live.lastFreshAt > 0 && Date.now() - state.live.lastFreshAt > 2000) {
          state.live.misses = Math.min(10, state.live.misses + 1);
        }
        state.live.channel = link.channel ?? state.network?.channel ?? null;
        if (snapshot.link) {
          const pps = link.pps !== undefined && link.pps !== null ? `${Number(link.pps).toFixed(1)}/s` : "—";
          const loss = link.loss_pct !== undefined && link.loss_pct !== null ? `${Number(link.loss_pct).toFixed(0)}%` : "—";
          const txEl = $("tx-pkt-stats");
          if (txEl) txEl.textContent = `Packets: ${pps} · Loss: ${loss}`;
        }
        const txMac = snapshot.devices?.selected_tx;
        if (state.sourceMode === "tx" && verified && txMac && link.rssi !== undefined && link.rssi !== null) {
          const ch = link.channel ?? state.txConfig.channel ?? 1;
          state.network = { ssid: `ESP32-TX (${txMac})`, bssid: txMac, channel: ch, rssi: Number(link.rssi) };
          setMsg("tx-msg", `ESP32 TX detected (${txMac}) on channel ${ch} · ${Math.round(Number(link.rssi))} dBm.`, "is-ok");
        }
        renderLive();
        renderSteps();
      } catch {
        /* ignore a bad frame */
      }
    };
    socket.onclose = () => {
      clearTimeout(state.wsTimer);
      state.wsTimer = setTimeout(connectSocket, 4000);
    };
    socket.onerror = () => {
      try {
        socket.close();
      } catch {
        /* ignore */
      }
    };
  } catch {
    state.wsTimer = setTimeout(connectSocket, 4000);
  }
}

// --------------------------------------------------------------------------
// Demo mode
// --------------------------------------------------------------------------

function setDemo(on) {
  state.demo = on;
  const button = $("demo-toggle");
  button.setAttribute("aria-pressed", String(on));
  button.innerHTML = `<span class="r-demo-dot"></span> Demo Mode: ${on ? "On" : "Off"}`;
  state.live.rssi = null;
  state.live.raw = null;
  state.live.lastFreshAt = 0;
  state.live.misses = 0;
  state.live.band = null;
  state.liveHistory = [];
  state.live.channel = state.network?.channel ?? null;

  clearInterval(state.demoLiveTimer);
  state.demoLiveTimer = null;

  if (on) {
    state.network = state.network || null;
    state.sourceKind = "demo";
    setStatus("busy", "Demo Mode is on", "All readings are simulated and labelled.");
    setMsg("connect-msg", "Demo Mode is on. The ESP32 is simulated, not connected.", "is-ok");
    $("connect-btn").disabled = true;
    $("rescan-btn").disabled = true;
    renderSelection();
    state.demoLiveTimer = setInterval(() => {
      const spot = state.selected || { x: state.room.length / 2, y: state.room.width / 2 };
      pushLiveSample(simulatedRssi(spot.x, spot.y));
      renderLive();
    }, 600);
    toast("Demo Mode is on. Everything is simulated.", "ok");
  } else {
    state.sourceKind = state.network ? "board" : null;
    $("connect-btn").disabled = false;
    $("rescan-btn").disabled = false;
    state.live.rssi = null;
    setStatus("idle", "Demo Mode is off", "Real data only.");
    refreshDevices();
    toast("Demo Mode is off. Real data only.", "ok");
  }
  renderLive();
  renderSteps();
}

// --------------------------------------------------------------------------
// Session save and load
// --------------------------------------------------------------------------

function sessionPayload() {
  return {
    format: "airtrace-review-session",
    version: 1,
    savedAt: new Date().toISOString(),
    project: "Wi-Fi signal strength heatmap",
    demo: state.demo,
    network: state.network,
    room: state.room,
    unit: state.unit,
    router: state.router,
    walls: state.walls,
    preset: state.preset,
    settings: state.settings,
    points: state.points.map((point) => ({
      x: point.x,
      y: point.y,
      distance_m: point.distance_m ?? null,
      dbm: point.dbm,
      spread: point.spread ?? 0,
      samples: point.samples,
      bssid: point.bssid || null,
      channel: point.channel ?? null,
      sourceMode: point.sourceMode || "wifi",
      source: point.source,
      time: point.time,
    })),
  };
}

function saveSession() {
  download(new Blob([JSON.stringify(sessionPayload(), null, 2)], { type: "application/json" }), `airtrace-session-${stampForFile()}.json`);
  setMsg("session-msg", "Session saved as a JSON file.", "is-ok");
  toast("Session saved.", "ok");
}

async function loadSessionFile(file) {
  try {
    const text = await file.text();
    const data = JSON.parse(text);
    if (data.format !== "airtrace-review-session" || !data.room) throw new Error("This is not an AirTrace session file.");
    state.room = {
      length: clamp(Number(data.room.length) || 8, 1, 100),
      width: clamp(Number(data.room.width) || 6, 1, 100),
    };
    state.unit = data.unit === "ft" ? "ft" : "m";
    if (data.router) state.router = { ...state.router, ...data.router };
    state.walls = Array.isArray(data.walls) ? data.walls : [];
    state.preset = [0.5, 1, 2, 5].includes(Number(data.preset)) ? Number(data.preset) : 1;
    state.settings = { ...DEFAULTS, ...(data.settings || {}) };
    state.network = data.network || null;
    state.points = (data.points || [])
      .filter((point) => Number.isFinite(Number(point.x)) && Number.isFinite(Number(point.y)) && Number.isFinite(Number(point.dbm)))
      .map((point) => ({
        x: Number(point.x),
        y: Number(point.y),
        dbm: Number(point.dbm),
        samples: Number(point.samples) || 0,
        source: point.source === "simulated" ? "simulated" : point.source === "laptop" ? "laptop" : "board",
        time: point.time || null,
      }));
    state.selected = null;

    $("room-length").value = state.room.length;
    $("room-width").value = state.room.width;
    setPreset(state.preset);
    applySettingsToInputs();
    renderNetworks([]);
    renderSelection();
    setMsg("session-msg", `Opened ${state.points.length} points from ${data.savedAt ? formatDate(new Date(data.savedAt)) : "the file"}.`, "is-ok");
    setStep(4, { force: true });
    afterPoint();
    if (!state.demo && state.connected) await ensureRoomInBackend();
    toast("Session opened.", "ok");
  } catch (error) {
    setMsg("session-msg", `Could not open the file: ${error.message}`, "is-error");
    toast(`Could not open the session: ${error.message}`, "error");
  }
}

// --------------------------------------------------------------------------
// Exports and summary
// --------------------------------------------------------------------------

function updateExportButtons() {
  const ready = state.points.length >= 3;
  $("export-btn").disabled = !ready;
  $("export-png").disabled = !ready;
  $("export-csv").disabled = !state.points.length;
  $("summary-png").disabled = !ready;
}

function signalStats() {
  const valid = state.points.filter((p) => !p.missing && !p.noReliableSignal && Number.isFinite(p.dbm));
  if (!valid.length) return null;
  const values = valid.map((point) => point.dbm);
  const min = Math.min(...values);
  const max = Math.max(...values);
  const avg = values.reduce((sum, value) => sum + value, 0) / values.length;
  const sorted = values.slice().sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  const median = sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
  const tied = max - min < 1.0 && valid.length >= 2;
  const constantData = (max - min < 0.5 && valid.length >= 3) || valid.some((p) => p.sigma === 0 && !state.demo);
  const strongest = valid.find((point) => point.dbm === max);
  const weakest = valid.find((point) => point !== strongest && point.dbm === min)
    || (valid.length >= 2 ? valid.slice().sort((a, b) => a.dbm - b.dbm).find((p) => p !== strongest) : strongest);
  const dists = valid.map((p) => p.distance_m ?? distanceToRouter(p.x, p.y));
  const minD = Math.min(...dists);
  const maxD = Math.max(...dists);
  return { min, max, avg, median, tied, constantData, minD, maxD, strongest, weakest };
}

function zoneName(point) {
  if (!point) return "—";
  const horizontal = point.x < state.room.length / 2 ? "left" : "right";
  const vertical = point.y < state.room.width / 2 ? "front" : "back";
  return `${vertical}-${horizontal} (x ${point.x.toFixed(1)} m, y ${point.y.toFixed(1)} m)`;
}

function routerLocationText() {
  const tx = state.estimator?.txPos;
  if (state.router.mode === "click" || state.router.mode === "coords" || state.router.mode === "inside") {
    return `In area (x ${Number(state.router.x).toFixed(1)} m, y ${Number(state.router.y).toFixed(1)} m)`;
  }
  if (state.router.mode === "outside") {
    return `Outside (${state.router.outsideSide}, ~${state.router.outsideDist} m)`;
  }
  return tx?.estimated
    ? `Auto-estimated (x ${tx.x.toFixed(1)} m, y ${tx.y.toFixed(1)} m)`
    : "Auto-estimate (need 4+ points)";
}

function dataSourceLabel() {
  if (state.mixedSources) return "Mixed (Real ESP32 + Demo Mode)";
  const hasSim = state.points.some((p) => p.source === "simulated");
  const hasReal = state.points.some((p) => p.source !== "simulated");
  if (hasSim && hasReal) return "Mixed (Real ESP32 + Demo Mode)";
  if (state.demo || hasSim) return "Simulated (Demo Mode)";
  return "Real ESP32";
}

function summaryRows() {
  const stats = signalStats();
  if (!state.estimator) rebuildEstimator();
  const est = state.estimator;
  const method =
    est?.activeMethod === "kriging"
      ? "Trend + Simple Kriging"
      : est?.activeMethod === "rbf"
        ? "RBF interpolation"
        : "Physical Trend";
  const loocvTxt = est?.loocv !== null && est?.loocv !== undefined
    ? `${est.loocv.toFixed(1)} dB (${est.rating}) · RMSE ${est.rmse.toFixed(1)} dB`
    : "Need 3+ points";
  const zoneTxt = !stats
    ? "—"
    : stats.tied
      ? "No clear difference (tied)"
      : `${zoneName(stats.strongest)} / ${zoneName(stats.weakest)}`;
  return [
    ["Source & Network", `${dataSourceLabel()} · ${state.network ? `${state.network.ssid || "(hidden)"} ch ${state.network.channel ?? "—"}` : "—"}`],
    ["Router location", `${routerLocationText()} · Dist ${stats ? `${stats.minD.toFixed(1)}–${stats.maxD.toFixed(1)} m` : "—"}`],
    ["Area & Points", `${state.room.length.toFixed(1)} × ${state.room.width.toFixed(1)} m · ${state.points.length} pts (${est?.coverageConfidence ?? 0}% conf.)`],
    ["Min / Median / Max", stats ? `${stats.min.toFixed(1)} / ${stats.median.toFixed(1)} / ${stats.max.toFixed(1)} dBm` : "—"],
    ["Strongest / Weakest", zoneTxt],
    ["Model & Params", `${method} · P0=${est?.trend.p0.toFixed(1) ?? "-32.0"}, n=${est?.trend.n.toFixed(2) ?? "3.50"}, W=${est?.trend.wLoss ?? 0} dB`],
    ["Fit error", loocvTxt],
    ["Date / Legend", `${formatDate()} · ● Measured  ░ Predicted`],
  ];
}

function snapshotDataUrl(mode) {
  const canvas = document.createElement("canvas");
  canvas.width = 640;
  canvas.height = 420;
  const ctx = canvas.getContext("2d");
  if (mode === "3d") {
    surface3d.draw(ctx, canvas.width, canvas.height, sceneContext(), { chrome: false });
  } else {
    drawScene(ctx, canvas.width, canvas.height, { chrome: false });
  }
  return canvas.toDataURL("image/png");
}

function openSummary() {
  if (state.points.length < 3) {
    toast("Record at least 3 points first.", "error");
    return;
  }
  if (!state.estimator) rebuildEstimator();
  const est = state.estimator;
  const stats = signalStats();
  if (!stats) {
    toast("No valid signal readings to summarize.", "error");
    return;
  }
  const img2d = snapshotDataUrl("2d");
  const img3d = snapshotDataUrl("3d");
  const methodLabel =
    est?.activeMethod === "kriging"
      ? "Auto (Physical Trend + Ordinary Kriging)"
      : est?.activeMethod === "rbf"
        ? "RBF interpolation"
        : "IDW (power 2)";
  const fitText =
    est?.loocv !== null && est?.loocv !== undefined
      ? `LOOCV ${est.loocv.toFixed(1)} dB (${est.rating}) · RMSE ${est.rmse.toFixed(1)} dB`
      : "—";
  $("summary-body").innerHTML = `
    <div class="r-summary-grid">
      <div class="r-summary-cell"><dt>Points / Conf.</dt><dd>${state.points.length} · ${est?.coverageConfidence ?? 0}%</dd></div>
      <div class="r-summary-cell"><dt>Median</dt><dd>${stats.median.toFixed(1)} dBm</dd></div>
      <div class="r-summary-cell"><dt>Min / Max</dt><dd>${stats.min.toFixed(1)} / ${stats.max.toFixed(1)} dBm</dd></div>
    </div>
    ${stats.constantData ? '<p class="r-msg is-error"><b>Warning:</b> Readings look constant. Check the raw data log.</p>' : ""}
    ${state.settings.stretchScale && stats.max - stats.min < 3 ? '<p class="r-msg">Signal is nearly uniform in this area.</p>' : ""}
    <p class="r-summary-line"><b>Source:</b> ${dataSourceLabel()} · ${state.sourceMode === "tx" ? "ESP32 transmitter" : state.sourceMode === "both" ? "Both (calibrated)" : "Existing Wi-Fi"}</p>
    <p class="r-summary-line"><b>Network:</b> ${escapeHtml(state.network?.ssid || "(hidden network)")} · channel ${state.network?.channel ?? "—"}</p>
    <p class="r-summary-line"><b>Router & Distance:</b> ${routerLocationText()} (${stats.minD.toFixed(1)}–${stats.maxD.toFixed(1)} m)</p>
    <p class="r-summary-line"><b>Method & Params:</b> ${methodLabel} · P0=${est?.trend.p0.toFixed(1) ?? "-32.0"} dBm, n=${est?.trend.n.toFixed(2)}, W=${est?.trend.wLoss} dB</p>
    <p class="r-summary-line"><b>Goodness of fit:</b> ${fitText}</p>
    <p class="r-summary-line"><b>Strongest / Weakest:</b> ${stats.tied ? "No clear difference (tied)" : `${zoneName(stats.strongest)} / ${zoneName(stats.weakest)}`}</p>
    <p class="r-summary-line"><b>Date:</b> ${formatDate()}</p>
    <div class="r-summary-snapshots">
      <div class="r-summary-snap"><span>2D Heatmap</span><img src="${img2d}" alt="2D heatmap snapshot"></div>
      <div class="r-summary-snap"><span>3D Surface</span><img src="${img3d}" alt="3D surface snapshot"></div>
    </div>
    <p class="r-muted r-small">${state.settings.stretchScale ? "<b>Relative colours.</b> " : ""}● Measured points are exact; ░ shaded surface between points is predicted.</p>`;
  $("summary-modal").hidden = false;
}

function closeSummary() {
  $("summary-modal").hidden = true;
}

function wrapText(ctx, text, x, y, maxWidth, lineHeight) {
  const words = String(text).split(" ");
  let line = "";
  let cy = y;
  for (let i = 0; i < words.length; i += 1) {
    const test = line ? `${line} ${words[i]}` : words[i];
    if (ctx.measureText(test).width > maxWidth && line) {
      ctx.fillText(line, x, cy);
      line = words[i];
      cy += lineHeight;
    } else {
      line = test;
    }
  }
  if (line) ctx.fillText(line, x, cy);
  return cy;
}

function drawSummaryPng() {
  const canvas = document.createElement("canvas");
  canvas.width = 1600;
  canvas.height = 1100;
  const ctx = canvas.getContext("2d");
  const card = cssVar("--card");
  const ink = cssVar("--ink");
  const muted = cssVar("--muted");
  const line = cssVar("--line");
  const accent = cssVar("--accent");

  ctx.fillStyle = card;
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.fillStyle = accent;
  ctx.fillRect(0, 0, canvas.width, 10);
  ctx.fillStyle = ink;
  ctx.font = "800 44px Segoe UI, system-ui, sans-serif";
  ctx.fillText("AirTrace v8 — Wi-Fi Signal Heatmap Summary", 64, 86);
  ctx.fillStyle = muted;
  ctx.font = "400 21px Segoe UI, system-ui, sans-serif";
  ctx.fillText("BCS586 Mini Project · Measured vs Predicted", 64, 122);

  const rows = summaryRows();
  let y = 180;
  for (const [label, value] of rows) {
    ctx.fillStyle = muted;
    ctx.font = "700 17px Segoe UI, system-ui, sans-serif";
    ctx.fillText(label.toUpperCase(), 64, y);
    ctx.fillStyle = ink;
    ctx.font = "700 23px Segoe UI, system-ui, sans-serif";
    const endY = wrapText(ctx, String(value), 64, y + 28, 660, 28);
    ctx.strokeStyle = line;
    ctx.beginPath();
    ctx.moveTo(64, endY + 14);
    ctx.lineTo(724, endY + 14);
    ctx.stroke();
    y = endY + 42;
  }

  const stats = signalStats();
  if (stats) {
    ctx.fillStyle = muted;
    ctx.font = "700 17px Segoe UI, system-ui, sans-serif";
    ctx.fillText("TL;DR", 64, y + 10);
    ctx.fillStyle = stats.constantData ? "#dc2626" : ink;
    ctx.font = "700 22px Segoe UI, system-ui, sans-serif";
    const tldr = stats.constantData
      ? "Readings look constant. Check the raw data log before trusting this map."
      : `Median ${stats.median.toFixed(1)} dBm (${stats.min.toFixed(1)} to ${stats.max.toFixed(1)} dBm) over ${state.points.length} points.`;
    wrapText(ctx, tldr, 64, y + 40, 660, 28);
  }

  const map2d = document.createElement("canvas");
  map2d.width = 780;
  map2d.height = 440;
  drawScene(map2d.getContext("2d"), map2d.width, map2d.height, { chrome: true });
  ctx.drawImage(map2d, 760, 150);
  ctx.strokeStyle = line;
  ctx.strokeRect(760, 150, 780, 440);

  const map3d = document.createElement("canvas");
  map3d.width = 780;
  map3d.height = 440;
  surface3d.draw(map3d.getContext("2d"), map3d.width, map3d.height, sceneContext(), { chrome: false });
  ctx.drawImage(map3d, 760, 610);
  ctx.strokeStyle = line;
  ctx.strokeRect(760, 610, 780, 440);

  downloadBlob(canvas, `airtrace-summary-${stampForFile()}.png`);
}

function downloadBlob(canvas, filename) {
  canvas.toBlob((blob) => {
    if (!blob) {
      toast("Could not make the PNG.", "error");
      return;
    }
    download(blob, filename);
    toast("Image saved.", "ok");
  }, "image/png");
}

function exportHeatmapPng() {
  if (state.points.length < 3) {
    toast("Record at least 3 points first.", "error");
    return;
  }
  const canvas = document.createElement("canvas");
  canvas.width = 1600;
  canvas.height = 1000;
  if (state.viewMode === "3d") {
    surface3d.draw(canvas.getContext("2d"), 1600, 1000, sceneContext(), { chrome: true });
    downloadBlob(canvas, `airtrace-heatmap-3d-${stampForFile()}.png`);
  } else {
    drawScene(canvas.getContext("2d"), 1600, 1000, { chrome: true });
    downloadBlob(canvas, `airtrace-heatmap-${stampForFile()}.png`);
  }
}

function exportCsv() {
  if (!state.points.length) {
    toast("There are no points to export.", "error");
    return;
  }
  const tx = state.estimator?.txPos || resolveRouterPosition(state.router, state.room, state.points, state.settings);
  const lines = ["x_m,y_m,distance_m,rssi_median_dbm,mean_dbm,sigma_db,spread_db,samples,missed,bssid,channel,source_mode,router_x_m,router_y_m,time"];
  for (const point of state.points.slice().sort((a, b) => b.y - a.y || a.x - b.x)) {
    const dM = point.distance_m ?? Math.hypot(point.x - tx.x, point.y - tx.y);
    lines.push(
      [
        point.x.toFixed(2),
        point.y.toFixed(2),
        Number(dM).toFixed(2),
        point.missing || point.noReliableSignal ? "No reliable signal" : Number(point.dbm).toFixed(1),
        point.mean !== undefined ? Number(point.mean).toFixed(1) : Number(point.dbm).toFixed(1),
        point.sigma !== undefined ? Number(point.sigma).toFixed(2) : "0.00",
        point.spread !== undefined ? Number(point.spread).toFixed(1) : "0.0",
        point.samples ?? "",
        point.missed ?? 0,
        point.bssid || state.network?.bssid || "",
        point.channel ?? state.network?.channel ?? "",
        point.sourceMode || state.sourceMode || "wifi",
        tx.x.toFixed(2),
        tx.y.toFixed(2),
        point.time || "",
      ].join(","),
    );
  }
  download(new Blob([lines.join("\r\n")], { type: "text/csv" }), `airtrace-points-${stampForFile()}.csv`);
  toast("CSV saved.", "ok");
}

async function pollRawLog() {
  if (!$("rawlog-toggle")?.checked) return;
  try {
    const data = await api("/api/rawlog");
    state.lastRawLog = data;
    $("rawlog-stats").textContent = `Malformed: ${data.malformed ?? 0} · Total: ${data.total_lines ?? 0}`;
    const lines = (data.lines || []).map((l) => {
      const t = new Date(l.ts * 1000).toLocaleTimeString();
      return `[${t}] ${l.raw}`;
    });
    $("rawlog-pre").textContent = lines.length ? lines.join("\n") : "No serial lines yet.";
  } catch {
    /* ignore */
  }
}

function exportRawLog() {
  const data = state.lastRawLog || { lines: [], malformed: 0, total_lines: 0 };
  download(new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }), `airtrace-rawlog-${stampForFile()}.json`);
  toast("Raw log exported.", "ok");
}

async function refreshPipeline() {
  const bssid = normBssid(state.network?.bssid);
  try {
    const p = await api(`/api/pipeline${bssid ? `?bssid=${encodeURIComponent(bssid)}` : ""}`);
    if (p.selected_record && bssid) {
      const rec = p.selected_record;
      const prev = state.bssidStore?.[bssid];
      if (!prev || rec.seq !== prev.seq) {
        state.bssidStore = state.bssidStore || {};
        state.bssidStore[bssid] = rec;
        pushLiveSample(rec.rssi);
        pipeLog("STORE_UPDATE", { bssid, rssi: rec.rssi, seq: rec.seq, source: rec.source });
        renderLive({ force: true });
      }
    }
    if ($("pipe-toggle")?.checked && $("pipe-body")) {
      const rec = p.selected_record;
      const lp = p.last_parsed;
      const st = p.stats || {};
      const liveTxt = state.live.rssi !== null ? `${Number(state.live.rssi).toFixed(1)} dBm` : "Waiting";
      const recTxt = rec ? `${rec.rssi} dBm (seq ${rec.seq}, ${fmtAge(rec.rx_ts)})` : "None";
      $("pipe-body").textContent = [
        `1. Last CMD sent:   ${p.last_cmd || "—"} | ${fmtAge(p.last_cmd_at)}`,
        `2. Last RAW line:   ${p.last_raw_line || "—"} (${p.last_raw_bytes || 0} B) | ${fmtAge(p.last_raw_at)}`,
        `3. Last PARSED:     ${lp ? `${lp.ssid || "?"} | ${lp.bssid} | ${lp.rssi} dBm | ch ${lp.channel}` : "—"}`,
        `4. LIVE CARD bound: ${liveTxt} (raw: ${state.live.raw ?? "—"})`,
        `5. RECORD next:     ${recTxt}`,
        `6. Parser stats:    rx=${st.lines_rx || 0}, ok=${st.parsed_ok || 0}, bad=${st.malformed || 0}, ign=${st.ignored || 0}, dup=${st.duplicates || 0}, match=${st.matched_selected || 0}`,
        `7. Selected BSSID:  ${p.selected_bssid || "—"} -> ${p.matched ? "MATCHED" : "NO MATCH"}`,
      ].join("\n");
    }
  } catch {
    /* ignore */
  }
}

function startMeasurePoller() {
  stopMeasurePoller();
  if (state.demo || !state.connected || state.sourceKind !== "board" || !state.network?.bssid) return;
  const poll = async () => {
    if (state.step !== 4 || state.demo || state.recording || !state.network?.bssid) return;
    const bssid = normBssid(state.network.bssid);
    const ch = state.network.channel || 6;
    pipeLog("POLL_CMD", { bssid, ch });
    await api("/api/probe/poll", { method: "POST", body: JSON.stringify({ bssid, channel: ch }) }).catch(() => null);
    await refreshPipeline();
  };
  poll();
  state.measurePoller = setInterval(poll, 1600);
}

function stopMeasurePoller() {
  clearInterval(state.measurePoller);
  state.measurePoller = null;
}

function openSerialProbe() {
  $("probe-modal").hidden = false;
  const bssid = normBssid(state.network?.bssid);
  $("probe-target").textContent = `Target BSSID: ${bssid || "All networks"}`;
  clearInterval(state.probeTimer);
  const tick = async () => {
    try {
      const data = await api(`/api/serial_probe${bssid ? `?bssid=${encodeURIComponent(bssid)}` : ""}`);
      const rec = data.selected_record;
      $("probe-rssi").innerHTML = `${rec ? Number(rec.rssi).toFixed(1) : "—"}<small>dBm</small>`;
      $("probe-lines").textContent = (data.lines || []).map((l) => `[${new Date(l.ts * 1000).toLocaleTimeString()}] ${l.raw}`).join("\n") || "Waiting for matching lines…";
    } catch {
      /* ignore */
    }
  };
  tick();
  state.probeTimer = setInterval(tick, 900);
}

function closeSerialProbe() {
  $("probe-modal").hidden = true;
  clearInterval(state.probeTimer);
  state.probeTimer = null;
}

function calibrateP0() {
  const val = state.live.rssi;
  if (val === null || val === undefined) {
    toast("No live RSSI available to calibrate P0.", "error");
    return;
  }
  state.settings.p0Dbm = clamp(Math.round(val), -60, -20);
  $("set-p0").value = state.settings.p0Dbm;
  rebuildEstimator();
  paint();
  toast(`Calibrated P0 = ${state.settings.p0Dbm} dBm (at 1 m).`, "ok");
}

function calibrateN() {
  const val = state.live.rssi;
  if (val === null || val === undefined) {
    toast("No live RSSI available to calibrate n.", "error");
    return;
  }
  const nEst = clamp((state.settings.p0Dbm - val) / 10, 2.0, 5.0);
  state.settings.pathLossN = Math.round(nEst * 10) / 10;
  $("set-n").value = state.settings.pathLossN;
  rebuildEstimator();
  paint();
  toast(`Calibrated n = ${state.settings.pathLossN} (at ~10 m).`, "ok");
}

// --------------------------------------------------------------------------
// Advanced settings
// --------------------------------------------------------------------------

function readSettingsInputs() {
  state.settings.samples = clamp(Number($("set-samples").value) || 15, 8, 30);
  state.settings.smoothing = clamp(Number($("set-smoothing").value) || 0, 0, 100);
  const m = $("set-method").value;
  state.settings.method = m === "idw" || m === "rbf" ? m : "auto";
  state.settings.variogram = $("set-variogram").value === "gaussian" ? "gaussian" : "exponential";
  state.settings.wallCount = clamp(Number($("set-wall-count").value) || 0, 0, 6);
  state.settings.wallType = $("set-wall-type").value || "drywall";
  state.settings.pathLossN = clamp(Number($("set-n").value) || 3.5, 2.0, 5.0);
  state.settings.p0Dbm = clamp(Number($("set-p0").value) || -32, -60, -20);
  state.settings.autoFitN = $("set-autofit-n").checked;
  state.settings.autoFitP0 = $("set-autofit-p0").checked;
  state.settings.shadowSigma = clamp(Number($("set-sigma").value) || 4, 1, 12);
  state.settings.stretchScale = $("set-stretch").checked;
  state.settings.bothMode = $("set-both-mode").checked;
  state.settings.min = clamp(Number($("set-min").value) || -90, -100, -60);
  state.settings.max = clamp(Number($("set-max").value) || -40, -70, -20);
  if (state.settings.max <= state.settings.min + 4) state.settings.max = state.settings.min + 4;
  state.settings.mask = $("set-mask").checked;
  state.settings.free = $("set-free").checked;
  state.settings.sketchOpacity = clamp(Number($("set-opacity").value) || 35, 0, 100);
  state.settings.baud = Number($("set-baud").value) || 115200;
  state.settings.heightScale3d = $("set-3d-height").value || "auto";
  state.settings.smoothness3d = $("set-3d-smooth").value || "medium";
  state.settings.pins3d = $("set-3d-pins").checked;
  state.settings.wireframe3d = $("set-3d-wire").checked;

  const bothBtn = $("src-both-btn");
  const srcGroup = $("source-mode-group");
  if (bothBtn && srcGroup) {
    bothBtn.hidden = !state.settings.bothMode;
    srcGroup.classList.toggle("has-both", state.settings.bothMode);
    if (!state.settings.bothMode && state.sourceMode === "both") setSourceMode("wifi");
  }

  rebuildEstimator();
  updateLegendScale();
  paint();
}

function applySettingsToInputs() {
  $("set-samples").value = state.settings.samples;
  $("set-smoothing").value = state.settings.smoothing;
  $("set-method").value = state.settings.method;
  $("set-variogram").value = state.settings.variogram;
  $("set-wall-count").value = state.settings.wallCount;
  $("set-wall-type").value = state.settings.wallType;
  $("set-n").value = state.settings.pathLossN;
  $("set-p0").value = state.settings.p0Dbm;
  $("set-autofit-n").checked = state.settings.autoFitN;
  $("set-autofit-p0").checked = state.settings.autoFitP0;
  $("set-sigma").value = state.settings.shadowSigma;
  $("set-stretch").checked = state.settings.stretchScale;
  $("set-both-mode").checked = state.settings.bothMode;
  $("set-min").value = state.settings.min;
  $("set-max").value = state.settings.max;
  $("set-mask").checked = state.settings.mask;
  $("set-free").checked = state.settings.free;
  $("set-opacity").value = state.settings.sketchOpacity;
  $("set-baud").value = state.settings.baud;
  $("set-3d-height").value = state.settings.heightScale3d;
  $("set-3d-smooth").value = state.settings.smoothness3d;
  $("set-3d-pins").checked = state.settings.pins3d;
  $("set-3d-wire").checked = state.settings.wireframe3d;
  const bothBtn = $("src-both-btn");
  const srcGroup = $("source-mode-group");
  if (bothBtn && srcGroup) {
    bothBtn.hidden = !state.settings.bothMode;
    srcGroup.classList.toggle("has-both", state.settings.bothMode);
  }
  updateLegendScale();
}

function resetSettings() {
  state.settings = { ...DEFAULTS };
  applySettingsToInputs();
  state.sketch = null;
  $("set-sketch").value = "";
  rebuildEstimator();
  paint();
  toast("Advanced settings are back to their defaults.", "ok");
}

function updateLegendScale() {
  const stops = rampStops();
  const gradient = stops.map((stop, index) => `rgb(${stop.color.join(",")}) ${(index / (stops.length - 1)) * 100}%`).join(", ");
  $("legend-scale").style.background = `linear-gradient(90deg, ${gradient})`;
  const lo = stops[0].value;
  const hi = stops[stops.length - 1].value;
  const labels = $("legend-scale").parentElement.querySelectorAll(".r-scale-labels span");
  const values = [lo, lo + (hi - lo) * 0.2, lo + (hi - lo) * 0.4, lo + (hi - lo) * 0.6, lo + (hi - lo) * 0.8, hi];
  labels.forEach((label, index) => {
    label.textContent = `${values[index].toFixed(0)}${index === labels.length - 1 ? " dBm" : ""}`;
  });
  const badge = $("legend-mode-badge");
  if (badge) badge.hidden = !state.settings.stretchScale;
}

function loadSketch(file) {
  const reader = new FileReader();
  reader.onload = () => {
    const image = new Image();
    image.onload = () => {
      state.sketch = image;
      setMsg("room-msg", "Sketch loaded under the grid.", "is-ok");
      paint();
    };
    image.onerror = () => toast("That image could not be read.", "error");
    image.src = String(reader.result);
  };
  reader.readAsDataURL(file);
}

// --------------------------------------------------------------------------
// Wiring
// --------------------------------------------------------------------------

function wire() {
  $("theme-toggle").addEventListener("click", () => {
    applyTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
  });
  $("demo-toggle").addEventListener("click", () => setDemo(!state.demo));

  $("connect-btn").addEventListener("click", connectBoard);
  $("rescan-btn").addEventListener("click", scanPorts);
  $("recover-btn").addEventListener("click", recoverSession);
  $("cal-p0-btn").addEventListener("click", calibrateP0);
  $("cal-n-btn").addEventListener("click", calibrateN);
  $("rawlog-toggle").addEventListener("change", (event) => {
    $("rawlog-panel").hidden = !event.target.checked;
    clearInterval(state.rawLogTimer);
    if (event.target.checked) {
      pollRawLog();
      state.rawLogTimer = setInterval(pollRawLog, 1500);
    }
  });
  $("rawlog-export").addEventListener("click", exportRawLog);
  $("pipe-toggle").addEventListener("change", (event) => {
    $("pipe-panel").hidden = !event.target.checked;
    clearInterval(state.pipeTimer);
    if (event.target.checked) {
      refreshPipeline();
      state.pipeTimer = setInterval(refreshPipeline, 1000);
    }
  });
  $("serial-probe-btn").addEventListener("click", openSerialProbe);
  $("probe-close").addEventListener("click", closeSerialProbe);
  $("source-mode-group").addEventListener("click", (event) => {
    const btn = event.target.closest("[data-src]");
    if (btn) setSourceMode(btn.dataset.src);
  });
  $("ap-match-mode").addEventListener("change", (event) => {
    state.apMatchMode = event.target.value === "bssid" ? "bssid" : "strongest";
  });
  $("tx-apply-btn").addEventListener("click", activateTxSource);
  $("wifi-scan-btn").addEventListener("click", scanWifi);
  $("wifi-tab-scan-btn")?.addEventListener("click", scanWifi);
  $("centre-tabs")?.addEventListener("click", (event) => {
    const btn = event.target.closest("[data-main-tab]");
    if (btn) switchCentreTab(btn.dataset.mainTab);
  });
  $("wifi-tab-rows")?.addEventListener("change", async (event) => {
    const box = event.target.closest("input[data-mine-toggle]");
    if (!box) return;
    const tr = box.closest("tr");
    if (!tr) return;
    try {
      await setNetworkMine(tr.dataset.ssid, tr.dataset.bssid, box.checked);
    } catch (error) {
      box.checked = !box.checked;
      toast(error.message, "error");
    }
  });
  $("wifi-tab-rows")?.addEventListener("click", (event) => {
    if (event.target.closest("input")) return;
    const tr = event.target.closest("tr[data-bssid]");
    if (!tr) return;
    const target = normBssid(tr.dataset.bssid);
    const net = state.wifiRows.find((r) => normBssid(r.bssid) === target);
    if (net) chooseNetwork(net);
  });
  $("router-devices-chip")?.addEventListener("click", () => switchCentreTab("devices"));
  $("cd-find-btn")?.addEventListener("click", () => scanConnectedDevices());
  $("cd-full-mac")?.addEventListener("change", () => refreshConnectedDevices());
  $("cd-export-btn")?.addEventListener("click", () => exportConnectedDevicesCsv());
  $("cd-autorefresh")?.addEventListener("change", (event) => {
    clearInterval(state.connectedDevices.autoRefreshTimer);
    state.connectedDevices.autoRefreshTimer = null;
    if (event.target.checked) {
      state.connectedDevices.autoRefreshTimer = setInterval(() => {
        if (state.centreTab === "devices" && !state.connectedDevices.scanning) {
          scanConnectedDevices({ quiet: true });
        }
      }, 30000);
    }
  });
  $("check-reading-btn")?.addEventListener("click", checkReading);
  $("wifi-list").addEventListener("click", async (event) => {
    const net = networkFromEvent(event);
    if (net) await chooseNetwork(net);
  });

  $("room-unit").addEventListener("change", readRoomInputs);
  $("router-mode-select").addEventListener("change", (event) => setRouterMode(event.target.value));
  $("router-x").addEventListener("input", () => {
    state.router.x = Number($("router-x").value) || 0;
    rebuildEstimator();
    renderLive();
    paint();
  });
  $("router-y").addEventListener("input", () => {
    state.router.y = Number($("router-y").value) || 0;
    rebuildEstimator();
    renderLive();
    paint();
  });
  $("multiroom-toggle").addEventListener("change", (event) => {
    $("multiroom-tools").hidden = !event.target.checked;
    if (!event.target.checked) state.wallDraw.active = false;
  });
  $("wall-draw-btn").addEventListener("click", () => {
    state.wallDraw.active = true;
    state.wallDraw.start = null;
    setMsg("wall-draw-msg", "Click the first endpoint of the wall on the map.");
  });
  $("wall-clear-btn").addEventListener("click", () => {
    state.walls = [];
    state.wallDraw.active = false;
    state.wallDraw.start = null;
    setMsg("wall-draw-msg", "Walls cleared.");
    rebuildEstimator();
    paint();
  });
  $("router-side").addEventListener("change", (event) => {
    state.router.outsideSide = event.target.value;
    rebuildEstimator();
    paint();
  });
  $("router-dist").addEventListener("input", (event) => {
    state.router.outsideDist = Math.max(0.5, Number(event.target.value) || 3);
    rebuildEstimator();
    paint();
  });
  $("suggest-btn").addEventListener("click", onSuggestPoint);
  $("show-confidence").addEventListener("change", (event) => {
    state.showConfidence = event.target.checked;
    paint();
  });

  $("room-length").addEventListener("input", onRoomInput);
  $("room-width").addEventListener("input", onRoomInput);
  $("grid-preset").addEventListener("click", (event) => {
    const button = event.target.closest("[data-preset]");
    if (button) setPreset(Number(button.dataset.preset));
  });
  $("plain-room").addEventListener("click", () => {
    $("room-length").value = "6";
    $("room-width").value = "4";
    readRoomInputs();
    setMsg("room-msg", "Plain 6 × 4 m room.", "is-ok");
  });

  $("record-btn").addEventListener("click", recordPoint);
  $("undo-btn").addEventListener("click", undoLast);
  $("clear-btn").addEventListener("click", clearAll);

  $("save-session").addEventListener("click", saveSession);
  $("load-session").addEventListener("click", () => $("load-file").click());
  $("load-file").addEventListener("change", (event) => {
    const file = event.target.files?.[0];
    if (file) loadSessionFile(file);
    event.target.value = "";
  });

  $("summary-btn").addEventListener("click", openSummary);
  $("summary-close").addEventListener("click", closeSummary);
  $("summary-modal").addEventListener("click", (event) => {
    if (event.target.id === "summary-modal") closeSummary();
  });
  $("summary-png").addEventListener("click", drawSummaryPng);
  $("summary-heatmap").addEventListener("click", exportHeatmapPng);
  $("summary-csv").addEventListener("click", exportCsv);
  $("summary-print").addEventListener("click", () => window.print());
  $("export-png").addEventListener("click", exportHeatmapPng);
  $("export-csv").addEventListener("click", exportCsv);
  $("export-btn").addEventListener("click", openSummary);

  $("advanced").addEventListener("input", readSettingsInputs);
  $("advanced").addEventListener("change", readSettingsInputs);
  $("advanced-reset").addEventListener("click", resetSettings);
  $("set-sketch").addEventListener("change", (event) => {
    const file = event.target.files?.[0];
    if (file) loadSketch(file);
  });

  for (const button of document.querySelectorAll("[data-next]")) {
    button.addEventListener("click", () => goNext(Number(button.dataset.next)));
  }
  for (const button of document.querySelectorAll("[data-back]")) {
    button.addEventListener("click", () => setStep(Number(button.dataset.back) - 1, { force: true }));
  }
  for (const button of document.querySelectorAll("[data-go]")) {
    button.addEventListener("click", () => {
      const step = Number(button.dataset.go);
      if (step > maxReachableStep()) {
        toast(missingReason(step), "error");
        return;
      }
      setStep(step, { force: true });
    });
  }

  $("status-fix").addEventListener("click", () => {
    if (state.statusFix?.run) state.statusFix.run();
  });

  document.addEventListener("click", (event) => {
    const help = event.target.closest(".r-help");
    if (help) toast(help.dataset.tip || "");
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      closeSummary();
      closeSerialProbe();
    }
    if (event.key === "i" && !event.ctrlKey && !event.metaKey && document.activeElement?.tagName !== "INPUT") {
      const adv = $("advanced");
      const tog = $("pipe-toggle");
      if (adv && tog) {
        adv.open = true;
        tog.checked = !tog.checked;
        tog.dispatchEvent(new Event("change"));
      }
    }
    if (event.key === "r" && !event.ctrlKey && !event.metaKey && document.activeElement?.tagName !== "INPUT") recordPoint();
  });

  $("view-2d").addEventListener("click", () => setViewMode("2d"));
  $("view-3d").addEventListener("click", () => setViewMode("3d"));
  $("reset-3d-btn").addEventListener("click", () => {
    surface3d.resetCamera();
    paint();
  });

  const canvas = $("map-canvas");
  canvas.addEventListener("click", onMapClick);
  canvas.addEventListener("mousemove", onMapMove);
  canvas.addEventListener("mouseleave", () => {
    $("map-tooltip").hidden = true;
  });
  canvas.addEventListener("pointerdown", (event) => {
    if (state.viewMode === "2d" && state.router.mode === "click" && roomValid()) {
      const spot = canvasToRoom(event.clientX, event.clientY);
      if (spot && Math.hypot(spot.x - state.router.x, spot.y - state.router.y) < Math.max(0.7, state.preset * 0.75)) {
        dragRouter2d = true;
        canvas.setPointerCapture?.(event.pointerId);
        canvas.style.cursor = "grabbing";
        return;
      }
    }
    if (state.viewMode !== "3d") return;
    drag3d = { x: event.clientX, y: event.clientY };
    canvas.setPointerCapture?.(event.pointerId);
    canvas.style.cursor = "grabbing";
  });
  canvas.addEventListener("pointermove", (event) => {
    if (dragRouter2d) {
      const spot = canvasToRoom(event.clientX, event.clientY);
      if (spot) {
        state.router.x = Math.round(spot.x * 10) / 10;
        state.router.y = Math.round(spot.y * 10) / 10;
        const lbl = $("router-xy-label");
        if (lbl) lbl.textContent = `${state.router.x.toFixed(1)}, ${state.router.y.toFixed(1)} m`;
        rebuildEstimator();
        renderLive();
        paint();
      }
      return;
    }
    if (state.viewMode !== "3d" || !drag3d) return;
    const dx = event.clientX - drag3d.x;
    const dy = event.clientY - drag3d.y;
    drag3d = { x: event.clientX, y: event.clientY };
    surface3d.orbit(dx, dy);
    $("map-tooltip").hidden = true;
    paint();
  });
  canvas.addEventListener("pointerup", () => {
    if (dragRouter2d) {
      dragRouter2d = false;
      canvas.style.cursor = "crosshair";
      return;
    }
    if (!drag3d) return;
    drag3d = null;
    canvas.style.cursor = state.viewMode === "3d" ? "grab" : "crosshair";
  });
  canvas.addEventListener("pointercancel", () => {
    drag3d = null;
    canvas.style.cursor = state.viewMode === "3d" ? "grab" : "crosshair";
  });
  canvas.addEventListener(
    "wheel",
    (event) => {
      if (state.viewMode !== "3d") return;
      event.preventDefault();
      surface3d.zoomBy(event.deltaY < 0 ? 1.09 : 0.92);
      paint();
    },
    { passive: false },
  );
  canvas.addEventListener("dblclick", () => {
    if (state.viewMode !== "3d") return;
    surface3d.resetCamera();
    paint();
  });
  new ResizeObserver(() => paint()).observe($("canvas-wrap"));
}

// --------------------------------------------------------------------------
// Centre workspace tabs & Connected devices
// --------------------------------------------------------------------------

function switchCentreTab(tab) {
  state.centreTab = tab;
  for (const btn of document.querySelectorAll("#centre-tabs [data-main-tab]")) {
    const active = btn.dataset.mainTab === tab;
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
  }
  const mapPane = $("map-tab-pane");
  const wifiPane = $("wifi-tab-pane");
  const devPane = $("devices-tab-pane");
  if (mapPane) mapPane.hidden = tab !== "map";
  if (wifiPane) wifiPane.hidden = tab !== "wifi";
  if (devPane) devPane.hidden = tab !== "devices";
  if (tab === "map") {
    paint();
  } else if (tab === "wifi") {
    loadMineKeys();
  } else if (tab === "devices") {
    refreshConnectedDevices();
  }
}

function updateRouterChip(pos, width, height) {
  const chip = $("router-devices-chip");
  if (!chip) return;
  const count = state.connectedDevices.onlineCount;
  if (!pos || !state.network || count === null || state.viewMode !== "2d" || state.centreTab !== "map") {
    chip.hidden = true;
    return;
  }
  const x = clamp(pos[0], 72, Math.max(72, width - 72));
  const y = clamp(pos[1], 36, Math.max(36, height - 16));
  chip.style.left = `${x}px`;
  chip.style.top = `${y}px`;
  chip.textContent = `${count} ${count === 1 ? "device" : "devices"} connected`;
  chip.hidden = false;
}

function connectedQueryParams() {
  const params = new URLSearchParams();
  if (state.network?.ssid) params.set("ssid", state.network.ssid);
  if (state.network?.bssid) params.set("bssid", state.network.bssid);
  if ($("cd-full-mac")?.checked) params.set("full_mac", "true");
  return params.toString();
}

function renderConnectedDevices(data) {
  const header = $("cd-header");
  const msgEl = $("cd-status-msg");
  const rowsEl = $("cd-rows");
  const routerLink = $("cd-router-link");
  const findBtn = $("cd-find-btn");
  const exportBtn = $("cd-export-btn");
  if (!header || !rowsEl) return;

  const ssidLabel = data.ssid || state.network?.ssid || "No router selected";
  const bssidLabel = data.bssid || state.network?.bssid || "";
  const onlineCount = data.online_count ?? 0;

  if (!state.network) {
    header.textContent = "Connected devices";
  } else {
    const idText = bssidLabel ? `${ssidLabel} (${bssidLabel})` : ssidLabel;
    header.textContent = `Router: ${idText} - ${onlineCount} ${onlineCount === 1 ? "device" : "devices"} online`;
  }

  state.connectedDevices.onlineCount = data.allowed && (data.state === "ok" || data.state === "empty" || data.state === "ready")
    ? onlineCount
    : null;
  state.connectedDevices.gateway = data.gateway || null;
  state.connectedDevices.devices = data.devices || [];

  if (routerLink) {
    if (data.gateway) {
      routerLink.href = `http://${data.gateway}`;
      routerLink.hidden = false;
    } else {
      routerLink.hidden = true;
    }
  }

  if (findBtn) findBtn.disabled = !data.allowed || state.connectedDevices.scanning;
  if (exportBtn) exportBtn.disabled = !data.allowed || !(data.devices && data.devices.length);

  if (msgEl) {
    if (data.message) {
      msgEl.textContent = data.message;
      msgEl.hidden = false;
      msgEl.className = `r-msg ${data.allowed && (data.state === "ok" || data.state === "empty") ? "" : "is-warn"}`;
    } else {
      msgEl.hidden = true;
    }
  }

  const devices = data.devices || [];
  if (!devices.length) {
    const fallback = !state.network
      ? "Select a Wi-Fi network in Step 2 or the Wi-Fi networks tab."
      : !data.allowed
        ? "Mark this network as Mine to list its devices."
        : "Press Find devices to check who is on this network.";
    rowsEl.innerHTML = `<tr><td colspan="5" class="r-muted">${escapeHtml(fallback)}</td></tr>`;
  } else {
    rowsEl.innerHTML = devices
      .map((dev) => {
        const pills = [];
        if (dev.is_router) pills.push('<span class="r-pill is-role">Router</span>');
        if (dev.is_this_laptop) pills.push('<span class="r-pill is-role">This laptop</span>');
        if (dev.private_address) pills.push('<span class="r-pill">Private address</span>');
        const statusCls = dev.status === "Online" ? "is-online" : "is-offline";
        const lastSeen = dev.last_seen ? new Date(dev.last_seen).toLocaleTimeString() : "—";
        return `<tr>
          <td><strong>${escapeHtml(dev.device)}</strong>${pills.length ? " " + pills.join(" ") : ""}</td>
          <td><code>${escapeHtml(dev.ip)}</code></td>
          <td><code>${escapeHtml(dev.mac)}</code></td>
          <td><span class="r-pill ${statusCls}">${escapeHtml(dev.status)}</span></td>
          <td class="r-muted r-small">${escapeHtml(lastSeen)}</td>
        </tr>`;
      })
      .join("");
  }

  if (state.centreTab === "map") paint();
}

async function refreshConnectedDevices() {
  if (!state.network) {
    renderConnectedDevices({
      allowed: false,
      state: "no_network",
      message: "Select a Wi-Fi network first.",
      online_count: 0,
      devices: [],
    });
    return;
  }
  try {
    const data = await api(`/api/connected-devices?${connectedQueryParams()}`);
    renderConnectedDevices(data);
  } catch (error) {
    setMsg("cd-status-msg", error.message, "is-error");
  }
}

async function scanConnectedDevices({ quiet = false } = {}) {
  if (!state.network || state.connectedDevices.scanning) return;
  state.connectedDevices.scanning = true;
  const progWrap = $("cd-progress-wrap");
  const progBar = $("cd-progress-bar");
  const progText = $("cd-progress-text");
  if ($("cd-find-btn")) $("cd-find-btn").disabled = true;
  if (progWrap) progWrap.hidden = false;
  if (progBar) progBar.style.width = "10%";
  if (progText) progText.textContent = "Scanning your network…";

  clearInterval(state.connectedDevices.progressTimer);
  state.connectedDevices.progressTimer = setInterval(async () => {
    try {
      const p = await api("/api/connected-devices/progress");
      if (p.total > 0 && progBar) {
        const pct = Math.min(100, Math.max(8, Math.round((p.done / p.total) * 100)));
        progBar.style.width = `${pct}%`;
      }
    } catch {
      /* ignore */
    }
  }, 350);

  try {
    const data = await api("/api/connected-devices/scan", {
      method: "POST",
      body: JSON.stringify({
        ssid: state.network.ssid || null,
        bssid: state.network.bssid || null,
        full_mac: Boolean($("cd-full-mac")?.checked),
      }),
    });
    if (progBar) progBar.style.width = "100%";
    renderConnectedDevices(data);
    if (!quiet && data.allowed && (data.state === "ok" || data.state === "empty")) {
      toast(`Found ${data.online_count} online device(s).`, "ok");
    }
  } catch (error) {
    if (!quiet) toast(error.message, "error");
  } finally {
    clearInterval(state.connectedDevices.progressTimer);
    state.connectedDevices.progressTimer = null;
    state.connectedDevices.scanning = false;
    if (progWrap) progWrap.hidden = true;
    if ($("cd-find-btn")) $("cd-find-btn").disabled = false;
  }
}

function exportConnectedDevicesCsv() {
  if (!state.network) return;
  window.location.href = `/api/connected-devices/export?${connectedQueryParams()}`;
}

async function init() {
  wire();
  applySettingsToInputs();
  $("footer-time").textContent = formatDate();
  setInterval(() => {
    $("footer-time").textContent = formatDate();
  }, 30000);
  renderSteps();
  renderLive();
  updateViewToggle();
  paint();
  connectSocket();
  setStatus("busy", "Looking for the ESP32…", "You can also turn on Demo Mode.");
  const payload = await refreshDevices({ quiet: false });
  if (payload && !state.demo) {
    setStatus(
      payload.rx?.found ? "ok" : "idle",
      payload.rx?.found ? "ESP32 connected" : "No board yet",
      payload.rx?.found ? `${payload.rx.port}` : "Plug in the board, or turn on Demo Mode.",
      payload.rx?.found ? null : { label: "Scan ports", run: scanPorts },
    );
  }
  updateExportButtons();
  loadMineKeys();
  try {
    if (localStorage.getItem(AUTOSAVE_KEY)) $("recover-btn").hidden = false;
  } catch {
    /* ignore */
  }
  setInterval(() => {
    if (!state.demo && state.live.lastFreshAt > 0 && Date.now() - state.live.lastFreshAt > 3000) {
      renderLive({ force: true });
    }
  }, 1000);
  const splash = $("splash");
  if (splash) {
    setTimeout(() => splash.classList.add("is-done"), 420);
  }
}

init();
