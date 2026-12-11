// AirTrace — Review Edition (v7).
// Four steps, one room, one Wi-Fi network. Real hardware goes through the
// existing Python backend. Demo Mode is generated in this page and is always
// labelled "Simulated". No value is ever invented for a real point.

const $ = (id) => document.getElementById(id);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

const REAL_SOURCE = "ESP32";
const DEMO_SOURCE = "Simulated";

const DEFAULTS = {
  samples: 5,
  smoothing: 60,
  method: "idw",
  min: -90,
  max: -40,
  mask: true,
  free: false,
  sketchOpacity: 35,
  baud: 115200,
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
  network: null,
  sourceKind: null, // board | laptop | demo
  room: { length: 8, width: 6 },
  preset: 1,
  points: [],
  selected: null,
  live: { rssi: null, channel: null },
  recording: false,
  settings: { ...DEFAULTS },
  sketch: null,
  ws: null,
  wsTimer: null,
  demoLiveTimer: null,
  statusFix: null,
};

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

function qualityFor(dbm) {
  if (dbm === null || dbm === undefined) return null;
  return BANDS.find((band) => dbm > band.min && dbm <= band.max) || BANDS[0];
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
  if (step === 2) return Boolean(state.network);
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

  $("record-btn").disabled = state.recording || !state.selected;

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
  state.connected = Boolean(rx.found && rx.streaming);
  state.port = rx.port || rx.configured_port || "";

  if (state.demo) {
    setMsg("connect-msg", "Demo Mode is on. The ESP32 is simulated, not connected.", "is-ok");
  } else if (state.connected) {
    setMsg("connect-msg", `ESP32 connected on ${rx.port}.${rx.firmware ? ` Firmware ${rx.firmware}.` : ""}`, "is-ok");
    setStatus("ok", "ESP32 connected", `${rx.port} · ${rx.streaming ? "sending data" : "no data yet"}`);
  } else if (rx.found) {
    setMsg("connect-msg", `Board found on ${rx.port}, but it sends no data. Check the firmware.`, "is-error");
  } else if (rx.configured_port) {
    setMsg("connect-msg", `Saved port ${rx.configured_port}. Press Connect.`);
  } else {
    setMsg("connect-msg", rx.port_error || "No ESP32 found. Check the USB cable, then press Scan ports.", "is-error");
  }
  renderSteps();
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
  const port = $("port-select").value || state.port;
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

function renderNetworks(networks) {
  const list = $("wifi-list");
  if (!networks.length) {
    list.innerHTML = "";
    return;
  }
  const sorted = networks.slice().sort((a, b) => (b.rssi ?? -999) - (a.rssi ?? -999));
  list.innerHTML = sorted
    .map(
      (net) => `<button class="r-net${state.network?.bssid === net.bssid ? " is-active" : ""}" type="button" data-bssid="${escapeHtml(net.bssid)}">
        <span class="r-net-name">${escapeHtml(net.ssid || "(hidden network)")}</span>
        <span class="r-net-signal">
          <span class="r-bars">${barsFor(net.rssi ?? -100)}</span>
          <span class="r-net-dbm">${net.rssi ?? "—"} dBm</span>
        </span>
        <span class="r-net-meta">Channel ${net.channel ?? "—"}${net.band ? ` · ${escapeHtml(net.band)}` : ""}${net.approximate ? " · laptop estimate" : ""}</span>
      </button>`,
    )
    .join("");
  list.dataset.rows = JSON.stringify(sorted);
}

function networkFromEvent(event) {
  const button = event.target.closest("[data-bssid]");
  if (!button) return null;
  const rows = JSON.parse($("wifi-list").dataset.rows || "[]");
  return rows.find((row) => row.bssid === button.dataset.bssid) || null;
}

async function chooseNetwork(net) {
  state.network = net;
  state.live.channel = net.channel ?? null;
  renderNetworks(JSON.parse($("wifi-list").dataset.rows || "[]"));
  renderLive();
  renderSteps();

  if (state.demo) {
    state.sourceKind = "demo";
    setMsg("wifi-msg", `${net.ssid || "(hidden)"} selected. Simulated readings will use this name.`, "is-ok");
    return;
  }
  if (net.fromBoard) {
    setStatus("busy", "Sending the router to the ESP32…", `${net.bssid} · channel ${net.channel}`);
    try {
      await api("/api/source/v2", {
        method: "POST",
        body: JSON.stringify({ mode: "AP", bssid: net.bssid, channel: net.channel }),
      });
      state.sourceKind = "board";
      setMsg("wifi-msg", `${net.ssid || "(hidden)"} ready. The ESP32 now counts this router's beacons.`, "is-ok");
      setStatus("ok", "Network ready", `${net.ssid || net.bssid} · channel ${net.channel}`);
    } catch (error) {
      state.sourceKind = null;
      setMsg("wifi-msg", `The ESP32 did not accept this router: ${error.message}`, "is-error");
      setStatus("error", "Network not set", error.message, { label: "Try again", run: () => chooseNetwork(net) });
    }
    return;
  }
  state.sourceKind = "laptop";
  setMsg("wifi-msg", `${net.ssid || "(hidden)"} selected. Readings will come from this laptop's Wi-Fi adapter.`, "is-ok");
  setStatus("ok", "Network ready", `${net.ssid || net.bssid} · laptop scan`);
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
  let rows = [];
  let boardError = null;

  try {
    const source = await api("/api/source/v2");
    if (!source.available) throw new Error("No serial port in this mode.");
    await api("/api/source/v2/scan", { method: "POST" });
    for (let attempt = 0; attempt < 40; attempt += 1) {
      await sleep(500);
      const scan = await api("/api/source/v2/scan");
      if (!scan.scanning) {
        rows = (scan.rows || []).map((row) => ({
          ssid: row.ssid,
          bssid: row.bssid,
          channel: row.channels?.[0] ?? row.channel ?? null,
          rssi: row.rssi ?? null,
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

  if (!rows.length) {
    try {
      const laptop = await api("/api/wifi/scan");
      rows = (laptop.networks || [])
        .filter((row) => row.channel >= 1 && row.channel <= 14)
        .map((row) => ({
          ssid: row.ssid,
          bssid: row.bssid,
          channel: row.channel,
          rssi: row.signal_dbm ?? null,
          band: row.band,
          approximate: laptop.approximate,
          fromBoard: false,
        }));
      if (!rows.length) throw new Error(laptop.error || "No 2.4 GHz network was found.");
      setMsg("wifi-msg", "The ESP32 scan gave nothing. These networks come from this laptop's Wi-Fi adapter.", "is-ok");
    } catch (error) {
      setMsg("wifi-msg", boardError || error.message, "is-error");
      setStatus("error", "Scan failed", boardError || error.message, { label: "Try again", run: scanWifi });
      renderNetworks([]);
      $("wifi-scan-btn").disabled = false;
      return;
    }
  } else {
    setMsg("wifi-msg", `${rows.length} 2.4 GHz networks from the ESP32. Click one.`, "is-ok");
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
  const length = Number($("room-length").value);
  const width = Number($("room-width").value);
  state.room = {
    length: Number.isFinite(length) && length >= 1 ? Math.min(length, 60) : 0,
    width: Number.isFinite(width) && width >= 1 ? Math.min(width, 60) : 0,
  };
  if (state.selected) state.selected = null;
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
  $("record-btn").disabled = active || !state.selected;
  $("record-progress").hidden = !active;
  $("record-bar").style.width = `${clamp(ratio, 0, 1) * 100}%`;
  if (text) setMsg("record-msg", text);
  renderSteps();
}

function simulatedRssi(x, y) {
  const router = { x: state.room.length * 0.12, y: state.room.width * 0.12 };
  const distance = Math.max(0.6, Math.hypot(x - router.x, y - router.y));
  const base = -40 - 30 * Math.log10(distance);
  // A soft shadow near the far wall makes the demo show all five colours.
  const far = clamp((x / Math.max(1, state.room.length) - 0.62) / 0.38, 0, 1);
  const shadow = 14 * far * far;
  const ripple = 4.2 * Math.sin(x * 1.7 + y * 2.3) + 2.8 * Math.cos(x * 3.1 - y * 1.1);
  const jitter = (Math.random() - 0.5) * 5;
  return Math.round(clamp(base - shadow + ripple + jitter, -94, -29));
}

async function recordDemo() {
  const { x, y } = state.selected;
  const count = state.settings.samples;
  const values = [];
  for (let index = 0; index < count; index += 1) {
    await sleep(180);
    values.push(simulatedRssi(x, y));
    state.live.rssi = values[values.length - 1];
    renderLive();
    setRecordingUi(true, (index + 1) / count, `Simulated reading ${index + 1} of ${count}…`);
  }
  const dbm = Math.round(values.reduce((sum, value) => sum + value, 0) / values.length);
  state.points.push({
    x,
    y,
    dbm,
    samples: count,
    source: "simulated",
    time: new Date().toISOString(),
  });
  state.live.rssi = dbm;
  setRecordingUi(false, 1, `Saved ${dbm} dBm (simulated) at x ${x.toFixed(2)} m, y ${y.toFixed(2)} m.`);
  setMsg("record-msg", `Saved ${dbm} dBm (simulated) at x ${x.toFixed(2)} m, y ${y.toFixed(2)} m.`, "is-ok");
  afterPoint();
}

async function recordLaptop() {
  const { x, y } = state.selected;
  const net = state.network;
  const count = state.settings.samples;
  const values = [];
  for (let index = 0; index < count; index += 1) {
    setRecordingUi(true, (index + 0.3) / count, `Laptop Wi-Fi scan ${index + 1} of ${count}…`);
    setStatus("busy", `Recording point ${index + 1} of ${count}`, "Each laptop scan takes 2–4 seconds.");
    const payload = await api("/api/wifi/scan");
    const row = (payload.networks || []).find((item) => String(item.bssid).toLowerCase() === String(net.bssid).toLowerCase());
    if (!row || row.signal_dbm === null || row.signal_dbm === undefined) {
      throw new Error(`The laptop no longer sees ${net.ssid || net.bssid}. Move closer or scan again.`);
    }
    values.push(Number(row.signal_dbm));
    state.live.rssi = Number(row.signal_dbm);
    state.live.channel = row.channel ?? net.channel ?? null;
    renderLive();
    if (index < count - 1) await sleep(300);
  }
  const dbm = Math.round(values.reduce((sum, value) => sum + value, 0) / values.length);
  state.points.push({
    x,
    y,
    dbm,
    samples: count,
    source: "laptop",
    time: new Date().toISOString(),
  });
  state.live.rssi = dbm;
  setRecordingUi(false, 1, `Saved ${dbm} dBm (laptop scan).`);
  setMsg("record-msg", `Saved ${dbm} dBm from the laptop scan.`, "is-ok");
  setStatus("ok", "Point saved", `${dbm} dBm · laptop scan`);
  afterPoint();
}

async function recordBoard() {
  const { x, y } = state.selected;
  const samples = state.settings.samples;
  if (!(await ensureRoomInBackend())) return;

  setStatus("busy", "Recording…", "Stand still. AirTrace averages the readings.");
  const started = await api("/api/points/record", {
    method: "POST",
    body: JSON.stringify({
      x,
      y,
      samples,
      timeout_s: Math.max(8, samples * 2 + 6),
    }),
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
        state.live.rssi = payload.recording.median_dbm;
        state.live.channel = state.network?.channel ?? null;
        renderLive();
      }
      continue;
    }
    const result = payload.last_result || {};
    if (result.accepted) {
      state.points = (payload.points || []).map((row) => ({
        id: row.id,
        x: Number(row.x),
        y: Number(row.y),
        dbm: Number(row.median_dbm),
        samples: row.samples,
        source: "board",
        time: row.timestamp || new Date().toISOString(),
      }));
      state.live.rssi = Number(result.median_dbm);
      setRecordingUi(false, 1, `Saved ${result.median_dbm} dBm at this spot.`);
      setMsg("record-msg", `Saved ${Number(result.median_dbm).toFixed(0)} dBm${result.warnings?.length ? ` — ${result.warnings[0]}` : ""}.`, "is-ok");
      setStatus("ok", "Point saved", `${Number(result.median_dbm).toFixed(0)} dBm · ESP32`);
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
  if (!state.network) {
    toast("Pick a Wi-Fi network in step 2 first.", "error");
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
  if (state.sourceKind !== "board" && state.sourceKind !== "laptop") {
    toast("Choose the network again in step 2, then record.", "error");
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

function afterPoint() {
  renderSteps();
  renderLive();
  paint();
  updateExportButtons();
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

function interpolateAt(x, y) {
  if (!state.points.length) return null;
  const radius = smoothingRadius();
  let nearest = Infinity;
  let nearestValue = null;
  let weightSum = 0;
  let valueSum = 0;
  for (const point of state.points) {
    const distance = Math.hypot(point.x - x, point.y - y);
    if (distance < nearest) {
      nearest = distance;
      nearestValue = point.dbm;
    }
    if (distance < 0.08) return point.dbm;
    const weight = 1 / Math.pow(Math.max(distance, 0.12), 2);
    weightSum += weight;
    valueSum += weight * point.dbm;
  }
  if (state.settings.method === "nearest") return nearestValue;
  if (nearest > radius) return null;
  return valueSum / Math.max(weightSum, 1e-9);
}

function rampStops() {
  const { min, max } = state.settings;
  const span = Math.max(1, max - min);
  return [
    { value: min, color: [220, 38, 38] },
    { value: min + span * 0.25, color: [249, 115, 22] },
    { value: min + span * 0.5, color: [234, 179, 8] },
    { value: min + span * 0.75, color: [101, 163, 13] },
    { value: max, color: [21, 128, 61] },
  ];
}

function colorFor(dbm) {
  const stops = rampStops();
  if (dbm <= stops[0].value) return stops[0].color;
  if (dbm >= stops[stops.length - 1].value) return stops[stops.length - 1].color;
  for (let index = 1; index < stops.length; index += 1) {
    if (dbm <= stops[index].value) {
      const a = stops[index - 1];
      const b = stops[index];
      const t = (dbm - a.value) / Math.max(1e-6, b.value - a.value);
      return a.color.map((channel, i) => Math.round(channel + (b.color[i] - channel) * t));
    }
  }
  return stops[stops.length - 1].color;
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
      const value = interpolateAt(x, y);
      if (value === null) continue;
      const color = colorFor(value);
      let nearest = Infinity;
      for (const point of state.points) {
        const distance = Math.hypot(point.x - x, point.y - y);
        if (distance < nearest) nearest = distance;
      }
      let alpha = 235;
      if (state.settings.mask) {
        const edge = clamp((radius - nearest) / (radius * 0.25), 0, 1);
        alpha = Math.round(235 * edge);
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

  // points
  for (const point of state.points) {
    const [px, py] = toPx(point.x, point.y);
    ctx.beginPath();
    ctx.arc(px, py, chrome ? 10 : 5.5, 0, Math.PI * 2);
    ctx.fillStyle = ink;
    ctx.fill();
    ctx.lineWidth = chrome ? 3 : 2;
    ctx.strokeStyle = card;
    ctx.stroke();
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
    const gradient = ctx.createLinearGradient(left, 0, left + 520, 0);
    stops.forEach((stop, index) => {
      gradient.addColorStop(index / (stops.length - 1), `rgb(${stop.color.join(",")})`);
    });
    ctx.fillStyle = gradient;
    ctx.fillRect(left, height - 78, 520, 16);
    ctx.fillStyle = muted;
    ctx.font = "500 18px Segoe UI, system-ui, sans-serif";
    ctx.fillText(`${state.settings.min} dBm`, left, height - 44);
    ctx.textAlign = "right";
    ctx.fillText(`${state.settings.max} dBm`, left + 520, height - 44);
    ctx.textAlign = "left";
    ctx.fillText("Poor · Weak · Fair · Good · Excellent", left + 560, height - 44);
    ctx.textAlign = "right";
    ctx.fillText(`${state.points.length} points · ${formatDate()}`, width - right, height - 44);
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
  drawScene(ctx, rect.width, rect.height, { chrome: false });
  $("map-empty").hidden = roomValid();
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
  if (!roomValid()) {
    toast("Set the room size in step 3 first.", "error");
    return;
  }
  const spot = canvasToRoom(event.clientX, event.clientY);
  if (!spot) return;
  if (state.step < 4 && !stepValid(1)) {
    toast("Connect the ESP32, or turn on Demo Mode, first.", "error");
    return;
  }
  if (!state.points.length && state.step < 4 && stepValid(1) && stepValid(2)) {
    setStep(4, { force: true });
  }
  selectCell(spot.x, spot.y);
}

function onMapMove(event) {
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

function renderLive() {
  const rssi = state.live.rssi;
  $("live-rssi").innerHTML = `${rssi === null || rssi === undefined ? "—" : Math.round(rssi)}<small>dBm</small>`;
  $("live-network").textContent = state.network?.ssid || "—";
  $("live-channel").textContent = state.network?.channel ?? state.live.channel ?? "—";
  $("live-points").textContent = String(state.points.length);

  const source = state.demo
    ? DEMO_SOURCE
    : state.sourceKind === "laptop"
      ? "Laptop scan"
      : state.connected
        ? `ESP32 · ${state.port || "connected"}`
        : "—";
  $("live-source").textContent = source;

  const band = qualityFor(rssi);
  const quality = $("live-quality");
  quality.textContent = band ? `${band.word} signal` : "No signal yet";
  quality.className = `r-quality${band ? ` q-${band.key}` : ""}`;

  $("sim-badge").hidden = !state.demo;
  $("source-note").innerHTML = state.demo
    ? "<b>Simulated.</b> Every point and every live number is generated. Do not present it as a measurement."
    : "<b>Real data.</b> Demo Mode is off. Every point comes from the ESP32.";

  $("live-note").textContent = state.demo
    ? "Demo readings are generated in the browser. They are labelled Simulated."
    : "The number is the signal of the network at the spot you select.";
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
        const rssi = snapshot.link?.rssi;
        state.live.rssi = rssi === undefined || rssi === null ? null : Number(rssi);
        state.live.channel = snapshot.link?.channel ?? state.network?.channel ?? null;
        renderLive();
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
      state.live.rssi = simulatedRssi(spot.x, spot.y);
      renderLive();
    }, 1100);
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
    preset: state.preset,
    settings: state.settings,
    points: state.points.map((point) => ({
      x: point.x,
      y: point.y,
      dbm: point.dbm,
      samples: point.samples,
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
      length: clamp(Number(data.room.length) || 8, 1, 60),
      width: clamp(Number(data.room.width) || 6, 1, 60),
    };
    state.preset = [0.5, 1, 2].includes(Number(data.preset)) ? Number(data.preset) : 1;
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
  if (!state.points.length) return null;
  const values = state.points.map((point) => point.dbm);
  const min = Math.min(...values);
  const max = Math.max(...values);
  const avg = values.reduce((sum, value) => sum + value, 0) / values.length;
  const strongest = state.points.find((point) => point.dbm === max);
  const weakest = state.points.find((point) => point.dbm === min);
  return { min, max, avg, strongest, weakest };
}

function zoneName(point) {
  if (!point) return "—";
  const horizontal = point.x < state.room.length / 2 ? "left" : "right";
  const vertical = point.y < state.room.width / 2 ? "front" : "back";
  return `${vertical}-${horizontal} (x ${point.x.toFixed(1)} m, y ${point.y.toFixed(1)} m)`;
}

function summaryRows() {
  const stats = signalStats();
  const method = state.settings.method === "nearest" ? "Nearest point" : "Smooth (blend nearby points)";
  return [
    ["Project", "Wi-Fi signal strength heatmap"],
    ["Network", state.network ? `${state.network.ssid || "(hidden network)"} · ${state.network.bssid || "—"}` : "—"],
    ["Channel", state.network?.channel ?? "—"],
    ["Room", `${state.room.length.toFixed(1)} × ${state.room.width.toFixed(1)} m`],
    ["Points", String(state.points.length)],
    ["Signal min / avg / max", stats ? `${stats.min.toFixed(0)} / ${stats.avg.toFixed(0)} / ${stats.max.toFixed(0)} dBm` : "—"],
    ["Strongest zone", stats ? zoneName(stats.strongest) : "—"],
    ["Weakest zone", stats ? zoneName(stats.weakest) : "—"],
    ["Interpolation", method],
    ["Data source", state.demo ? "Simulated (Demo Mode)" : "Real ESP32 measurement"],
    ["Date / time", formatDate()],
  ];
}

function openSummary() {
  if (state.points.length < 3) {
    toast("Record at least 3 points first.", "error");
    return;
  }
  const stats = signalStats();
  $("summary-body").innerHTML = `
    <div class="r-summary-grid">
      <div class="r-summary-cell"><dt>Points</dt><dd>${state.points.length}</dd></div>
      <div class="r-summary-cell"><dt>Average</dt><dd>${stats.avg.toFixed(0)} dBm</dd></div>
      <div class="r-summary-cell"><dt>Best / worst</dt><dd>${stats.max.toFixed(0)} / ${stats.min.toFixed(0)} dBm</dd></div>
    </div>
    <p class="r-summary-line"><b>Project:</b> Wi-Fi signal strength heatmap (BCS586)</p>
    <p class="r-summary-line"><b>Network:</b> ${escapeHtml(state.network?.ssid || "(hidden network)")} · channel ${state.network?.channel ?? "—"}</p>
    <p class="r-summary-line"><b>Room:</b> ${state.room.length.toFixed(1)} × ${state.room.width.toFixed(1)} m</p>
    <p class="r-summary-line"><b>Strongest zone:</b> ${zoneName(stats.strongest)}</p>
    <p class="r-summary-line"><b>Weakest zone:</b> ${zoneName(stats.weakest)}</p>
    <p class="r-summary-line"><b>Data:</b> ${state.demo ? "Simulated (Demo Mode)" : "Real ESP32 measurement"}</p>
    <p class="r-summary-line"><b>Date:</b> ${formatDate()}</p>
    <p class="r-muted r-small">The colour between measured points is an estimate. The values at the points are measured.</p>`;
  $("summary-modal").hidden = false;
}

function closeSummary() {
  $("summary-modal").hidden = true;
}

function drawSummaryPng() {
  const canvas = document.createElement("canvas");
  canvas.width = 1400;
  canvas.height = 1000;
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
  ctx.font = "800 48px Segoe UI, system-ui, sans-serif";
  ctx.fillText("Wi-Fi signal heatmap — review summary", 70, 100);
  ctx.fillStyle = muted;
  ctx.font = "400 22px Segoe UI, system-ui, sans-serif";
  ctx.fillText("AirTrace · BCS586 mini project", 70, 138);

  const rows = summaryRows();
  let y = 210;
  for (const [label, value] of rows) {
    ctx.fillStyle = muted;
    ctx.font = "600 20px Segoe UI, system-ui, sans-serif";
    ctx.fillText(label.toUpperCase(), 70, y);
    ctx.fillStyle = ink;
    ctx.font = "700 28px Segoe UI, system-ui, sans-serif";
    ctx.fillText(String(value), 70, y + 34);
    ctx.strokeStyle = line;
    ctx.beginPath();
    ctx.moveTo(70, y + 54);
    ctx.lineTo(640, y + 54);
    ctx.stroke();
    y += 82;
  }

  const stats = signalStats();
  if (stats) {
    ctx.fillStyle = muted;
    ctx.font = "600 20px Segoe UI, system-ui, sans-serif";
    ctx.fillText("TL;DR", 70, y + 22);
    ctx.fillStyle = ink;
    ctx.font = "700 24px Segoe UI, system-ui, sans-serif";
    ctx.fillText(
      `Average ${stats.avg.toFixed(0)} dBm over ${state.points.length} points.`,
      70,
      y + 56,
    );
  }

  const map = document.createElement("canvas");
  map.width = 660;
  map.height = 760;
  drawScene(map.getContext("2d"), map.width, map.height, { chrome: true });
  ctx.drawImage(map, 700, 150);
  ctx.strokeStyle = line;
  ctx.strokeRect(700, 150, 660, 760);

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
  drawScene(canvas.getContext("2d"), 1600, 1000, { chrome: true });
  downloadBlob(canvas, `airtrace-heatmap-${stampForFile()}.png`);
}

function exportCsv() {
  if (!state.points.length) {
    toast("There are no points to export.", "error");
    return;
  }
  const lines = ["x_m,y_m,signal_dbm,samples,source,time"];
  for (const point of state.points.slice().sort((a, b) => b.y - a.y || a.x - b.x)) {
    lines.push(
      [
        point.x.toFixed(2),
        point.y.toFixed(2),
        Number(point.dbm).toFixed(1),
        point.samples ?? "",
        point.source === "simulated" ? "simulated" : point.source === "laptop" ? "laptop_scan" : "esp32",
        point.time || "",
      ].join(","),
    );
  }
  download(new Blob([lines.join("\r\n")], { type: "text/csv" }), `airtrace-points-${stampForFile()}.csv`);
  toast("CSV saved.", "ok");
}

// --------------------------------------------------------------------------
// Advanced settings
// --------------------------------------------------------------------------

function readSettingsInputs() {
  state.settings.samples = clamp(Number($("set-samples").value) || 5, 1, 30);
  state.settings.smoothing = clamp(Number($("set-smoothing").value) || 0, 0, 100);
  state.settings.method = $("set-method").value === "nearest" ? "nearest" : "idw";
  state.settings.min = clamp(Number($("set-min").value) || -90, -100, -60);
  state.settings.max = clamp(Number($("set-max").value) || -40, -70, -20);
  if (state.settings.max <= state.settings.min + 4) state.settings.max = state.settings.min + 4;
  state.settings.mask = $("set-mask").checked;
  state.settings.free = $("set-free").checked;
  state.settings.sketchOpacity = clamp(Number($("set-opacity").value) || 35, 0, 100);
  state.settings.baud = Number($("set-baud").value) || 115200;
  updateLegendScale();
  paint();
}

function applySettingsToInputs() {
  $("set-samples").value = state.settings.samples;
  $("set-smoothing").value = state.settings.smoothing;
  $("set-method").value = state.settings.method;
  $("set-min").value = state.settings.min;
  $("set-max").value = state.settings.max;
  $("set-mask").checked = state.settings.mask;
  $("set-free").checked = state.settings.free;
  $("set-opacity").value = state.settings.sketchOpacity;
  $("set-baud").value = state.settings.baud;
  updateLegendScale();
}

function resetSettings() {
  state.settings = { ...DEFAULTS };
  applySettingsToInputs();
  state.sketch = null;
  $("set-sketch").value = "";
  paint();
  toast("Advanced settings are back to their defaults.", "ok");
}

function updateLegendScale() {
  const stops = rampStops();
  const gradient = stops.map((stop, index) => `rgb(${stop.color.join(",")}) ${(index / (stops.length - 1)) * 100}%`).join(", ");
  $("legend-scale").style.background = `linear-gradient(90deg, ${gradient})`;
  const labels = $("legend-scale").parentElement.querySelectorAll(".r-scale-labels span");
  const values = [state.settings.min, state.settings.min + (state.settings.max - state.settings.min) * 0.2, state.settings.min + (state.settings.max - state.settings.min) * 0.4, state.settings.min + (state.settings.max - state.settings.min) * 0.6, state.settings.min + (state.settings.max - state.settings.min) * 0.8, state.settings.max];
  labels.forEach((label, index) => {
    label.textContent = `${values[index].toFixed(0)}${index === labels.length - 1 ? " dBm" : ""}`;
  });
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
  $("wifi-scan-btn").addEventListener("click", scanWifi);
  $("wifi-list").addEventListener("click", async (event) => {
    const net = networkFromEvent(event);
    if (net) await chooseNetwork(net);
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
    if (event.key === "Escape") closeSummary();
    if (event.key === "r" && !event.ctrlKey && !event.metaKey && document.activeElement?.tagName !== "INPUT") recordPoint();
  });

  $("map-canvas").addEventListener("click", onMapClick);
  $("map-canvas").addEventListener("mousemove", onMapMove);
  $("map-canvas").addEventListener("mouseleave", () => {
    $("map-tooltip").hidden = true;
  });
  new ResizeObserver(() => paint()).observe($("canvas-wrap"));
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
  paint();
  connectSocket();
  setStatus("busy", "Looking for the ESP32…", "You can also turn on Demo Mode.");
  const payload = await refreshDevices({ quiet: false });
  if (payload) {
    setStatus(
      payload.rx?.found ? "ok" : "idle",
      payload.rx?.found ? "ESP32 connected" : "No board yet",
      payload.rx?.found ? `${payload.rx.port}` : "Plug in the board, or turn on Demo Mode.",
      payload.rx?.found ? null : { label: "Scan ports", run: scanPorts },
    );
  }
  updateExportButtons();
}

init();
