// AirTrace dashboard: five steps, free points, one heatmap.

import { createMap } from "./map.js";
import { createMap3D } from "./map3d.js";
import { initWifi, refreshWifi, showWifi } from "./wifi.js";
import { initSource, sourceMeasureMode } from "./source.js";
import * as C from "./contracts.js";

const $ = (id) => document.getElementById(id);

const STEP_META = {
  1: { title: "Connect", sub: "Find the receiver, then confirm the transmitter is heard." },
  2: { title: "Room", sub: "Draw the room outline. Everything is measured against it." },
  3: { title: "Transmitter", sub: "Place the fixed transmitter on the plan." },
  4: { title: "Survey", sub: "Click each measuring spot, then record it." },
  5: { title: "Results", sub: "Coverage by area, weak zones and the model comparison." },
};

const state = {
  config: null,
  snap: null,
  room: null,
  tx: null,
  points: [],
  survey: null,
  surveys: [],
  distance: null,
  grid: null,
  method: "auto",
  methodParams: {},
  heat: null,
  analysis: null,
  settings: null,
  pin: null,
  step: 1,
  view: "map",
  sketch: null,
  sketchUrl: null,
  mPerPx: null,
  scaleRef: null,
  rerecordId: null,
  lastResultToken: null,
  pointsKey: "",
  roomKey: "",
  token: 0,
  heatToken: 0,
  recordingTimer: null,
};

/* ------------------------------------------------------------------ */
/* helpers                                                             */
/* ------------------------------------------------------------------ */

function fmt(value, digits = 0, unit = "") {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "—";
  return `${Number(value).toFixed(digits)}${unit}`;
}

function dbm(value, digits = 0) {
  if (value === null || value === undefined) return "—";
  return `${Number(value).toFixed(digits)}`;
}

// The one percentage shown everywhere: clamp(2 x (dBm + 100), 0, 100).
function signalPct(value) {
  if (value === null || value === undefined) return "—";
  return Math.max(0, Math.min(100, Math.round(2 * (Number(value) + 100))));
}

function setStatus(el, text, kind = "") {
  if (!el) return;
  el.textContent = text;
  el.classList.toggle("is-error", kind === "error");
  el.classList.toggle("is-ok", kind === "ok");
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: options.body instanceof FormData ? undefined : { "Content-Type": "application/json" },
    ...options,
  });
  if (!response.ok) {
    let detail = response.statusText;
    try {
      detail = (await response.json()).detail ?? detail;
    } catch {
      /* keep status text */
    }
    throw new Error(detail);
  }
  if (response.status === 204) return null;
  return response.json();
}

let toastTimer = null;
function toast(message, kind = "") {
  const el = $("toast");
  el.textContent = message;
  el.className = `toast${kind ? ` is-${kind}` : ""}`;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    el.hidden = true;
  }, 4200);
}

function download(path) {
  const link = document.createElement("a");
  link.href = path;
  link.download = "";
  document.body.appendChild(link);
  link.click();
  link.remove();
}

function roomKeyOf(room) {
  return room ? `${room.created_at}|${room.outline.length}|${room.custom}` : "";
}

function pointsKeyOf(points) {
  return points.map((point) => `${point.id}:${point.median_dbm}`).join(",");
}

// 2D / 3D view toggle
let view3D = false;
let map3d = null;
document.addEventListener('DOMContentLoaded', () => {
  const v2d = document.getElementById('view-2d');
  const v3d = document.getElementById('view-3d');
  if (v2d) v2d.addEventListener('click', () => {
    view3D = false;
    v2d.classList.add('is-active');
    v3d?.classList.remove('is-active');
    const mc = document.getElementById('map-canvas');
    const m3 = document.getElementById('map-3d-canvas');
    if (mc) mc.hidden = false;
    if (m3) m3.hidden = true;
    map.resize();
    map.draw();
  });
  if (v3d) v3d.addEventListener('click', () => {
    view3D = true;
    v3d.classList.add('is-active');
    v2d?.classList.remove('is-active');
    const mc = document.getElementById('map-canvas');
    const m3 = document.getElementById('map-3d-canvas');
    if (mc) mc.hidden = true;
    if (m3) m3.hidden = false;
    if (map3d) {
      map3d.resize();
      map3d.draw();
    }
  });
});

/* ------------------------------------------------------------------ */
/* tabs, stepper, map                                                  */
/* ------------------------------------------------------------------ */

map3d = createMap3D($("map-3d-canvas"));
const rawMap = createMap($("map-canvas"), {
  onPin({ x, y }) {
    state.pin = { x, y };
    $("pin-position").textContent = `${x.toFixed(2)} m, ${y.toFixed(2)} m`;
    map.setData({ pin: state.pin });
    updateRecordButton();
    api("/api/simulate/position", { method: "POST", body: JSON.stringify({ x, y }) }).catch(() => {});
    // The clicked spot is where the receiver stands, so the TX-RX distance follows it.
    api("/api/rx", { method: "PUT", body: JSON.stringify({ x, y }) })
      .then((distance) => {
        state.distance = distance;
        map.setData({ rx: distance.rx });
        renderStats();
      })
      .catch(() => {});
  },
  onTx({ x, y }) {
    $("tx-x").value = x.toFixed(2);
    $("tx-y").value = y.toFixed(2);
    placeTx();
  },
  onVertex() {
    const trace = map.getTrace();
    $("trace-count").textContent = `${trace.points.length} corner${trace.points.length === 1 ? "" : "s"} · click Finish outline when the perimeter is closed.`;
  },
  onObstacle() {
    const trace = map.getTrace();
    $("trace-count").textContent = `${trace.points.length} corners · ${trace.obstacles.length} obstacle(s). Click Finish outline when done.`;
  },
  onScale({ p1, p2 }) {
    if (!state.sketch) return;
    state.scaleRef = { p1, p2 };
    $("sketch-status").textContent =
      "Now type the real distance between those two points. The scale is set as soon as you type it.";
    $("sketch-distance").focus();
  },
  onTraceFinish() {
    finishTrace();
  },
  onInvalid(message) {
    toast(message, "error");
  },
  onEmpty(empty) {
    $("map-empty").hidden = !empty;
  },
});

const map = {
  ...rawMap,
  setData(patch) {
    rawMap.setData(patch);
    map3d.setData(patch);
  },
  setOptions(patch) {
    rawMap.setOptions(patch);
  },
};

function setView(view) {
  state.view = view;
  $("tab-map").classList.toggle("is-active", view === "map");
  $("tab-wifi").classList.toggle("is-active", view === "wifi");
  $("tab-map").setAttribute("aria-selected", view === "map");
  $("tab-wifi").setAttribute("aria-selected", view === "wifi");
  $("view-map").hidden = view !== "map";
  $("view-wifi").hidden = view !== "wifi";
  updateStatusHint();
  if (view === "wifi") {
    showWifi();
    refreshWifi();
  }
}

function currentStepDone(step) {
  const snap = state.snap;
  const roomDone = Boolean(state.room?.custom);
  const txDone = Boolean(state.tx?.placed);
  const points = state.points.length;
  const rxFound = Boolean(snap?.devices?.rx?.found) || snap?.source === "simulated";
  const txHeard = Boolean(snap?.devices?.selected_tx);
  const router = sourceMeasureMode() === "router";
  switch (step) {
    case 1:
      return rxFound && (router || txHeard);
    case 2:
      return roomDone;
    case 3:
      return txDone;
    case 4:
      return points >= 1;
    case 5:
      return Boolean(state.analysis?.ready);
    default:
      return false;
  }
}

function renderStepper() {
  document.querySelectorAll("#stepper li").forEach((li, index) => {
    const step = index + 1;
    li.classList.toggle("is-done", currentStepDone(step));
    li.classList.toggle("is-current", state.step === step);
    li.querySelector("button").setAttribute("aria-current", state.step === step ? "step" : "false");
  });
}

// Router mode needs one board, so every label must stop asking for a TX.
function applyModeLabels() {
  const router = sourceMeasureMode() === "router";
  STEP_META[3].title = router ? "Router position" : "Transmitter";
  STEP_META[3].sub = router
    ? "Click where the router sits. It stays fixed for the whole survey."
    : "Place the fixed transmitter on the plan.";
  STEP_META[4].sub = router
    ? "Carry the RX board to each spot, click it on the map, then Record."
    : "Click each measuring spot, then record it.";
  const instruction = document.querySelector('[data-step="4"] .instruction');
  if (instruction) {
    instruction.textContent = router
      ? "Stand where you will measure with the RX board, click that spot, then Record."
      : "Stand where you will measure, click that spot on the map, then Record.";
  }
  const helper = document.querySelector("#placement-helper .muted.small");
  if (helper) helper.textContent = router ? "Fixed router placement" : "Fixed board placement";
}

function showStep(step) {
  state.step = step;
  document.querySelectorAll(".step").forEach((section) => {
    section.hidden = Number(section.dataset.step) !== step;
  });
  applyModeLabels();
  $("panel-kicker").textContent = `Step ${step}`;
  $("panel-title").textContent = STEP_META[step].title;
  $("panel-sub").textContent = STEP_META[step].sub;
  window.dispatchEvent(new CustomEvent("airtrace:step", { detail: step }));
  renderStepper();
  renderPanelFoot();

  updateStatusHint();

  if (step === 3) map.setMode("tx");
  else if (step === 4) {
    map.setMode("pin");
    refreshTargetWifiList(false);
  } else map.setMode("idle");
  if (step !== 2 && map.isTracing()) {
    map.exitTrace();
    state.sketch = null;
    $("sketch-tools").hidden = true;
    $("sketch-scale-row").hidden = true;
  }
  if (step === 3 && state.tx) {
    $("tx-x").value = $("tx-x").value || state.tx.x.toFixed(2);
    $("tx-y").value = $("tx-y").value || state.tx.y.toFixed(2);
  }
  updateRecordButton();
}

function exportPng() {
  const withSketch = $("export-sketch").checked ? "?sketch=true" : "";
  setStatus($("export-status"), "Rendering PNG…");
  download(`/api/export/png${withSketch}`);
  setTimeout(() => setStatus($("export-status"), "PNG render requested.", "ok"), 600);
}

function exportCsv() {
  download("/api/export/csv");
  setStatus($("export-status"), "CSV downloaded.", "ok");
}

function renderPanelFoot() {
  const foot = $("panel-foot");
  const next = state.step + 1;
  if (state.step >= 5) {
    // The export buttons live in the footer so they stay visible without scrolling.
    foot.innerHTML = '<div class="button-row"><button class="btn btn-primary" id="export-png">Heatmap PNG</button><button class="btn btn-ghost" id="export-csv">Points CSV</button></div>';
    $("export-png").addEventListener("click", exportPng);
    $("export-csv").addEventListener("click", exportCsv);
    return;
  }
  const label = STEP_META[next]?.title ?? "";
  foot.innerHTML = `<button class="btn btn-ghost btn-block" id="next-step">Next: ${label} →</button>`;
  $("next-step").addEventListener("click", () => showStep(next));
}

/* ------------------------------------------------------------------ */
/* websocket + snapshot                                                */
/* ------------------------------------------------------------------ */

let socket = null;
let reconnectTimer = null;

function connect() {
  const protocol = location.protocol === "https:" ? "wss" : "ws";
  socket = new WebSocket(`${protocol}://${location.host}/ws`);
  socket.addEventListener("open", () => {
    clearTimeout(reconnectTimer);
  });
  socket.addEventListener("message", (event) => {
    try {
      handleSnapshot(JSON.parse(event.data));
    } catch (error) {
      console.error("snapshot", error);
    }
  });
  socket.addEventListener("close", () => {
    clearTimeout(reconnectTimer);
    reconnectTimer = setTimeout(connect, 1500);
  });
}

function handleSnapshot(snap) {
  state.snap = snap;
  if (snap.source) updateModeUi(snap.source);
  updateChrome(snap);
  updateConnectPanel(snap);
  updateRecording(snap);
  updateDerived(snap);

  if (snap.distance) state.distance = snap.distance;
  if (snap.survey) {
    state.survey = snap.survey;
    if (snap.survey.grid) state.grid = snap.survey.grid;
  }
  renderStats();

  updateRecordButton();

  const roomKey = `${roomKeyOf(snap.room)}|${snap.tx?.x},${snap.tx?.y},${snap.tx?.placed}`;
  const key = pointsKeyOf(snap.points || []);
  if (roomKey !== state.roomKey || key !== state.pointsKey) {
    state.roomKey = roomKey;
    state.pointsKey = key;
    state.room = snap.room;
    state.tx = snap.tx;
    state.points = snap.points || [];
    map.setData({
      room: state.room,
      tx: state.tx,
      points: state.points,
      suggestion: snap.suggest,
      liveRssi: snap.link?.rssi ?? null,
    });
    map.setSketch(state.room?.sketch?.url || null);
    syncSketchRow();
    renderPoints();
    renderStepper();
    refreshHeat();
  } else {
    map.setData({ suggestion: snap.suggest, liveRssi: snap.link?.rssi ?? null, pin: state.pin });
  }

  if (snap.analysis) {
    const key = `${snap.analysis.ready}|${snap.analysis.points}|${snap.analysis.strong?.pct}|${snap.analysis.weak?.pct}`;
    if (key !== state.analysisKey) {
      state.analysisKey = key;
      state.analysis = snap.analysis;
      renderResults();
    }
  }
  renderStepper();
}

function updateChrome(snap) {
  const chip = $("status-chip");
  const status = snap.status || {};
  chip.dataset.state = status.state || "no_data";
  $("status-label").textContent = status.label || "No data";
  $("sd-port").textContent = status.port || (snap.source === "simulated" ? "Simulated" : "—");
  $("sd-channel").textContent = status.channel ?? "—";
  $("sd-pps").textContent = status.pps === null || status.pps === undefined ? "—" : `${Number(status.pps).toFixed(1)} pkt/s`;
  $("sd-loss").textContent = status.loss_pct === null || status.loss_pct === undefined ? "—" : `${Number(status.loss_pct).toFixed(1)} %`;
  $("sd-rssi").textContent = status.rssi === null || status.rssi === undefined ? "—" : `${status.rssi} dBm`;
  $("sd-tx").textContent = snap.devices?.selected_tx || "—";
  $("sd-note").textContent = status.reason || "";

  $("sim-badge").hidden = snap.source !== "simulated";
  // WiFi signal strength from passive scan
  const wifiSNR = snap.devices?.wifi?.signal_dbm ?? null;
  $("live-rssi").textContent = (snap.link?.rssi ?? wifiSNR) === null || (snap.link?.rssi ?? wifiSNR) === undefined ? "—" : `${snap.link?.rssi ?? wifiSNR} dBm`;
  $("live-pps").textContent = snap.link?.pps === null || snap.link?.pps === undefined ? "—" : Number(snap.link.pps).toFixed(1);
  const present = $("present-live");
  if (present) {
    const live = snap.link?.rssi;
    present.textContent =
      live === null || live === undefined
        ? "No live reading"
        : `${live} dBm · about ${signalPct(live)} %`;
  }

  // Show "no wifi signal found" if neither ESP-NOW nor WiFi data available
  const noWifiEl = $("no-wifi-signal");
  if (noWifiEl) {
    const hasWifi = !!(snap?.devices?.wifi?.networks?.length || snap?.devices?.wifi?.signal_dbm);
    const hasEspNow = !!(snap?.link?.rssi || snap?.devices?.rx?.found);
    noWifiEl.hidden = hasWifi || hasEspNow;
  }

  // TX-RX distance and packet accuracy
  const txRxEl = $("tx-rx-distance");
  const pktAccEl = $("packet-accuracy");
  const distance = snap.distance || state.distance;
  if (txRxEl) {
    if (distance?.available) {
      txRxEl.textContent = `${Number(distance.distance_m).toFixed(2)} m`;
      txRxEl.title = `Mapped positions: TX (${distance.tx.x.toFixed(2)}, ${distance.tx.y.toFixed(2)}) m, RX (${distance.rx.x.toFixed(2)}, ${distance.rx.y.toFixed(2)}) m`;
    } else {
      // Say what is missing, not just that the number is unavailable.
      txRxEl.textContent = distance?.tx?.placed ? "mark RX" : "place TX";
      txRxEl.title = distance?.reason || "Distance unavailable: place the TX and mark the RX.";
    }
  }
  if (pktAccEl) {
    const loss = snap?.devices?.sources?.[0]?.loss_pct ?? null;
    const pps = snap?.devices?.sources?.[0]?.pps ?? null;
    if (loss !== null && pps !== null) {
      const accuracy = Math.max(0, 100 - loss);
      pktAccEl.textContent = `${accuracy.toFixed(1)}% (${Number(pps).toFixed(1)} pkt/s)`;
    } else {
      pktAccEl.textContent = "—";
    }
  }

  $("diag-serial").textContent = snap.source === "simulated" ? "simulator" : snap.health?.serial || "—";
  $("diag-rate").textContent = snap.debug?.rate_hz === undefined ? "—" : `${snap.debug.rate_hz}/s`;
  $("diag-malformed").textContent = snap.debug?.malformed ?? "—";
  $("diag-dropped").textContent = snap.devices?.rx?.dropped ?? "—";
  $("diag-foreign").textContent = snap.devices?.foreign_packets ?? "—";
  $("diag-ports").textContent = (snap.devices?.scan?.ports || []).length || "—";

  const lines = snap.debug?.lines || [];
  $("diag-lines").innerHTML = lines
    .map((line) => `<li class="${line.kind === "malformed" ? "is-bad" : ""}">${escapeHtml(line.text)}</li>`)
    .join("") || "<li>No serial lines yet.</li>";

  const sources = snap.devices?.sources || [];
  $("diag-sources").innerHTML = sources.length
    ? sources
        .map(
          (source) =>
            `<li><span>${escapeHtml(source.mac)}${source.selected ? " · selected" : ""}</span><span>${dbm(source.rssi_median, 0)} dBm · ${fmt(source.pps, 1)} pkt/s</span></li>`
        )
        .join("")
    : '<li><span>None heard yet</span><span>—</span></li>';

  updateStatusHint();
}

function updateStatusHint() {
  if (state.view === "wifi") {
    $("statusbar-hint").textContent = "Wi-Fi networks · passive scan of this computer";
    return;
  }
  $("statusbar-hint").textContent =
    state.step === 1
      ? "Step 1 · click Scan devices and confirm the receiver is heard"
      : state.step === 2
        ? "Step 2 · draw the room outline"
        : state.step === 3
          ? "Step 3 · click the transmitter position on the map"
          : state.step === 4
            ? "Step 4 · click a measuring spot, then Record"
            : "Step 5 · review coverage and export";
}

function escapeHtml(text) {
  return String(text ?? "").replace(/[&<>"]/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[char]);
}

function updateConnectPanel(snap) {
  const devices = snap.devices || {};
  const rx = devices.rx || {};
  const hw = devices.hardware || {};
  const hwCode = hw.code || "";
  // 7-step hardware diagnostic flow
  const hwSteps = [
    { code: "power", label: "1. Power", desc: "Both boards powered (TX can use powerbank)." },
    { code: "usb", label: "2. USB link", desc: "RX board connected to laptop via USB data cable." },
    { code: "ports", label: "3. Port found", desc: "Serial port listed by OS." },
    { code: "hello", label: "4. RX identified", desc: "HELLO,RX line received." },
    { code: "packets", label: "5. TX heard", desc: "Transmitter packets arriving at RX." },
    { code: "selected", label: "6. TX selected", desc: "One TX source chosen from those heard." },
    { code: "ok", label: "7. Ready", desc: "Stable RSSI data flowing." },
  ];
  // Determine which step we are on based on hardware code
  let currentStep = 0;
  if (snap.source === "simulated") currentStep = 7;
  else if (hwCode === "ok") currentStep = 7;
  else if (hwCode === "tx_stale") currentStep = 6;
  else if (hwCode === "select_tx") currentStep = 5;
  else if (hwCode === "foreign_only") currentStep = 4;
  else if (hwCode === "no_packets") currentStep = 4;
  else if (hwCode === "no_hello") currentStep = 3;
  else if (hwCode === "no_ports") currentStep = 2;
  else currentStep = 1;

  if (snap.source === "simulated") {
    $("receiver-line").textContent = "Simulated source — the built-in generator feeds the same parser as the hardware.";
    $("receiver-extra").textContent = "No USB port is opened in this mode.";
  } else if (rx.found) {
    $("receiver-line").textContent = `Receiver found on ${rx.port || "?"} · channel ${rx.channel ?? "?"} · fw ${rx.firmware || "?"}`;
    $("receiver-extra").textContent = rx.streaming ? "Streaming now." : "Receiver heard, but no lines in the last 2 s.";
  } else {
    $("receiver-line").textContent = "No receiver found — check the USB cable and close Arduino Serial Monitor.";
    $("receiver-extra").textContent = rx.port_error || "";
  }

  // Render 7-step hardware diagnostic
  const hwEl = $("hw-step-list");
  if (hwEl) {
    hwEl.innerHTML = hwSteps.map((step, idx) => {
      const done = idx < currentStep;
      const active = idx === currentStep - 1;
      return `<li class="${done ? "is-done" : ""} ${active ? "is-active" : ""}">
        <span class="hw-step-num">${idx + 1}</span>
        <span class="hw-step-label">${step.label}</span>
        <span class="hw-step-desc">${step.desc}</span>
      </li>`;
    }).join("");
  }

  // Show hardware status message and reading rate
  const hwMsg = $("hw-status-message");
  if (hwMsg) {
    const msg = hw.message || hw.title || "";
    hwMsg.textContent = msg;
    hwMsg.className = `hw-status-message ${hwCode === "ok" ? "is-ok" : hwCode === "no_ports" || hwCode === "no_hello" ? "is-error" : ""}`;
  }

  // Show reading rate from hardware state
  const hwRate = $("hw-reading-rate");
  if (hwRate) {
    const pps = devices.sources?.[0]?.pps;
    const rssi = devices.sources?.[0]?.rssi_median;
    const loss = devices.sources?.[0]?.loss_pct;
    hwRate.textContent = hwCode === "ok"
      ? `${Number(pps || 0).toFixed(1)} pkt/s · ${Number(rssi || 0).toFixed(0)} dBm · ${Number(loss || 0).toFixed(1)}% loss`
      : "Waiting for data…";
  }

  const scan = devices.scan;
  if (scan?.message) setStatus($("scan-result"), scan.message, rx.found || snap.source === "simulated" ? "ok" : "");

  const heard = (devices.sources || []).filter((source) => source.packets > 0);
  const picker = $("tx-picker");
  const wrap = $("tx-picker-wrap");
  if (heard.length > 1) {
    wrap.hidden = false;
    const current = devices.selected_tx;
    if (picker.dataset.count !== String(heard.length)) {
      picker.dataset.count = String(heard.length);
      picker.innerHTML = heard
        .map(
          (source) =>
            `<option value="${source.mac}">${source.mac} · ${dbm(source.rssi_median, 0)} dBm</option>`
        )
        .join("");
    }
    if (current) picker.value = current;
  } else {
    wrap.hidden = true;
  }
}

function updateRecording(snap) {
  const recording = snap.recording || {};
  const active = Boolean(recording.active);
  $("record-progress").hidden = !active;
  $("record-live").hidden = !active;
  $("record-cancel").hidden = !active;
  if (active) {
    $("record-bar").style.width = `${Math.round((recording.progress || 0) * 100)}%`;
    $("record-samples").textContent = recording.target_samples
      ? `${recording.samples || 0}/${recording.target_samples} samples`
      : `${recording.samples || 0} samples`;
    $("record-median").textContent = recording.median_dbm === null ? "— dBm" : `${recording.median_dbm} dBm`;
    $("record-btn").disabled = true;
    $("record-btn").textContent = `${Math.round((recording.progress || 0) * 100)}%`;
  } else {
    $("record-btn").textContent = state.rerecordId
      ? `Re-record ${state.settings?.record_seconds ?? 30} s`
      : `Record ${state.settings?.record_seconds ?? 30} s`;
    updateRecordButton();
  }

  const result = snap.last_result;
  const resultToken = result
    ? `${result.accepted}|${result.cancelled}|${result.x}|${result.y}|${result.ts || ""}|${result.message}`
    : null;
  if (result && resultToken !== state.lastResultToken) {
    state.lastResultToken = resultToken;
    if (result.cancelled) {
      toast(result.message || "Recording cancelled.");
    } else if (result.accepted) {
      toast(result.message, "ok");
      if (result.warnings?.length) toast(`${result.message} ${result.warnings[0]}`, "ok");
      state.rerecordId = null;
      syncPointsFromSnapshot();
    } else {
      toast(result.message || "Recording not saved.", "error");
    }
  }
  if (snap.settings && !state.settingsLoaded) {
    state.settingsLoaded = true;
    state.settings = snap.settings;
    applySettingsToUi();
  }
}

function syncPointsFromSnapshot() {
  if (!state.snap) return;
  state.points = state.snap.points || [];
  state.pointsKey = pointsKeyOf(state.points);
  map.setData({ points: state.points });
  renderPoints();
  renderStepper();
  refreshHeat();
}

function updateDerived(snap) {
  if (snap.heatmap && snap.heatmap.ready !== undefined) {
    $("legend-note").textContent = snap.heatmap.ready
      ? `${snap.heatmap.method_label}${snap.heatmap.typical_error_db ? ` · ±${snap.heatmap.typical_error_db.toFixed(1)} dB` : ""}`
      : "fixed scale";
  }
}

/* ------------------------------------------------------------------ */
/* heatmap + analysis                                                  */
/* ------------------------------------------------------------------ */

async function refreshHeat() {
  const token = ++state.heatToken;
  try {
    const heat = await api("/api/heatmap");
    if (token !== state.heatToken) return;
    state.heat = heat;
    if (heat.room) state.room = heat.room;
    if (heat.tx) state.tx = heat.tx;
    if (heat.rx) map.setData({ rx: heat.rx });
    if (heat.distance) state.distance = heat.distance;
    if (heat.survey) {
      state.survey = heat.survey;
      state.grid = heat.survey.grid;
      state.method = heat.survey.method || state.method;
      state.methodParams = heat.survey.method_params || state.methodParams;
    }
    if (Array.isArray(heat.point_list)) state.points = heat.point_list;
    state.pointsKey = pointsKeyOf(state.points);
    renderStats();
    renderGrid();
    const payload = await api("/api/analysis");
    if (token !== state.heatToken) return;
    state.analysis = payload.analysis;
    map.setData({
      room: state.room,
      tx: state.tx,
      points: state.points,
      heat,
      suggestion: state.snap?.suggest || null,
      pin: state.pin,
      thresholds: {
        strong_dbm: state.analysis?.thresholds?.strong_dbm ?? state.settings?.strong_dbm ?? -60,
        weak_below_dbm: state.analysis?.thresholds?.weak_below_dbm ?? state.settings?.weak_below_dbm ?? -70,
      },
    });
    map.setSketch(state.room?.sketch?.url || null);
    renderPoints();
    renderResults();
    renderRoomSummary();
    renderSurveyList();
    renderStepper();
  } catch (error) {
    console.warn("heatmap", error.message);
  }
}

/* ------------------------------------------------------------------ */
/* survey status, method and dense grid                                */
/* ------------------------------------------------------------------ */

function renderStats() {
  if (!$("map-stats")) return;
  const survey = state.survey || {};
  const distance = state.distance || {};
  const grid = survey.grid || state.grid || null;
  const heat = state.heat || {};
  const room = state.room || {};
  $("map-stats").hidden = !state.room;
  $("stat-survey-name").textContent = survey.label || "No survey";
  $("stat-survey-status").textContent = survey.status === "in_progress"
    ? "in progress"
    : survey.status || "—";
  $("stat-room").textContent = room.width_m
    ? `${Number(room.width_m).toFixed(1)} × ${Number(room.depth_m).toFixed(1)} m`
    : "—";
  $("stat-points").textContent = String(survey.points ?? state.points.length);
  $("stat-grid").textContent = grid?.exists
    ? `${grid.completed}/${grid.total} done`
    : "not set";
  $("stat-method").textContent = survey.method_label || heat.method_label || "—";
  const measured = heat.measured_range_dbm || survey.measured_range_dbm;
  $("stat-measured").textContent = measured
    ? `${measured[0]} … ${measured[1]} dBm`
    : "—";
  $("stat-estimated").textContent = heat.estimated_range_dbm
    ? `${heat.estimated_range_dbm[0]} … ${heat.estimated_range_dbm[1]} dBm`
    : "not estimated";
  $("stat-tx").textContent = distance.tx?.placed
    ? `${Number(distance.tx.x).toFixed(2)}, ${Number(distance.tx.y).toFixed(2)} m`
    : "not set";
  $("stat-rx").textContent = distance.rx?.available
    ? `${Number(distance.rx.x).toFixed(2)}, ${Number(distance.rx.y).toFixed(2)} m`
    : "not set";
  $("stat-distance").textContent = distance.available
    ? `${Number(distance.distance_m).toFixed(2)} m`
    : distance.tx?.placed
      ? "mark RX on map"
      : "place TX first";
  $("stat-source").textContent =
    `${survey.source_type || "—"}${heat.method === "direct" ? " · measured only" : " · interpolated"}`;
}

function renderGrid() {
  const grid = state.survey?.grid || state.grid || null;
  const label = $("grid-progress-label");
  const status = $("grid-status");
  if (!label || !status) return;
  if (!grid?.exists) {
    label.textContent = "not set";
    status.textContent = "Optional: build a grid to visit every position in the room once.";
    return;
  }
  label.textContent = `${grid.completed}/${grid.total} done`;
  const failed = grid.failed ? ` ${grid.failed} failed spot${grid.failed === 1 ? "" : "s"} can be retried.` : "";
  if (grid.pending === 0) {
    status.textContent = "All grid positions measured.";
  } else if (grid.completed > 0) {
    status.textContent = `${grid.pending} positions left — resume the survey where you stopped (${grid.spacing_m} m spacing).${failed}`;
  } else {
    status.textContent = `${grid.total} positions at ${grid.spacing_m} m spacing. Press “Next pending spot”.${failed}`;
  }
}

function renderSurveyList() {
  const survey = state.survey || {};
  const line = $("survey-line");
  if (line) {
    line.textContent = survey.id
      ? `${survey.label || `Survey ${survey.id}`} · ${survey.points} points · ${survey.method_label || survey.method}`
      : "No survey yet.";
  }
  const list = $("survey-list");
  if (!list) return;
  list.innerHTML = (state.surveys || [])
    .map(
      (row) => `
      <li class="${row.active ? "is-active" : ""}" data-id="${row.id}">
        <span>${escapeHtml(row.label || `Survey ${row.id}`)} <span class="survey-meta">· ${row.points} pt</span></span>
        ${
          row.active
            ? '<span class="survey-meta">active</span>'
            : `<span class="survey-meta"><button class="link-btn" data-survey="${row.id}" data-action="open">Open</button> · <button class="link-btn" data-survey="${row.id}" data-action="delete">Delete</button></span>`
        }
      </li>`
    )
    .join("");
}

async function refreshSurvey() {
  try {
    const payload = await api("/api/survey");
    state.survey = payload.survey;
    state.surveys = payload.surveys || [];
    state.grid = payload.grid;
    state.distance = payload.distance || state.distance;
    state.method = payload.survey.method || "auto";
    state.methodParams = payload.survey.method_params || {};
    if (payload.distance?.rx) map.setData({ rx: payload.distance.rx });
    applyMethodUi();
    renderSurveyList();
    renderGrid();
    renderStats();
  } catch (error) {
    console.warn("survey", error.message);
  }
}

const METHOD_NOTES = {
  auto: "Automatic: AirTrace picks the method with the lowest leave-one-out error.",
  direct: "Direct: only measured cells are coloured. Nothing is invented between points.",
  idw: "IDW: estimates fall off with distance from the measured points.",
  rbf: "RBF: a smooth thin-plate spline through the measured points. Raise the smoothing if it over-fits.",
  gaussian_process: "Gaussian process: predicted values are estimates. Uncertainty is reported separately.",
};

function applyMethodUi() {
  const select = $("method-select");
  if (!select) return;
  select.value = state.method || "auto";
  const params = state.methodParams || {};
  if (document.activeElement !== $("idw-power")) {
    $("idw-power").value = params.idw_power ?? 2;
  }
  if (document.activeElement !== $("rbf-smoothing")) {
    $("rbf-smoothing").value = params.rbf_smoothing ?? 1;
  }
  if (document.activeElement !== $("rbf-neighbours")) {
    $("rbf-neighbours").value = params.rbf_neighbours ?? "";
  }
  $("method-param-idw").hidden = select.value !== "idw";
  $("method-param-rbf").hidden = select.value !== "rbf";
  $("method-note").textContent = METHOD_NOTES[select.value] || METHOD_NOTES.auto;
}

async function saveMethod() {
  const select = $("method-select");
  if (!select) return;
  const body = { method: select.value };
  if (select.value === "idw") body.idw_power = Number($("idw-power").value);
  if (select.value === "rbf") {
    body.rbf_smoothing = Number($("rbf-smoothing").value);
    const neighbours = $("rbf-neighbours").value;
    if (neighbours !== "") body.rbf_neighbours = Number(neighbours);
  }
  try {
    const saved = await api("/api/method", { method: "POST", body: JSON.stringify(body) });
    state.method = saved.method;
    state.methodParams = saved.method_params || {};
    applyMethodUi();
    await refreshHeat();
    toast(`Method: ${saved.method_label}`, "ok");
  } catch (error) {
    toast(error.message, "error");
  }
}

function resetPointsUi() {
  state.rerecordId = null;
  state.pin = null;
  map.setData({ pin: null });
  $("pin-position").textContent = "Click the map";
}

$("method-select")?.addEventListener("change", saveMethod);
["idw-power", "rbf-smoothing", "rbf-neighbours"].forEach((id) => {
  $(id)?.addEventListener("change", saveMethod);
});

$("grid-build")?.addEventListener("click", async () => {
  try {
    const grid = await api("/api/grid", {
      method: "POST",
      body: JSON.stringify({
        spacing_m: Number($("grid-spacing").value),
        samples_per_point: Number($("grid-repeats").value),
      }),
    });
    state.grid = grid;
    if (state.survey) state.survey.grid = grid;
    renderGrid();
    renderStats();
    toast(`${grid.total} grid positions built.`, "ok");
  } catch (error) {
    setStatus($("grid-status"), error.message, "error");
  }
});

$("grid-next")?.addEventListener("click", () => {
  const grid = state.survey?.grid || state.grid;
  if (!grid?.exists) {
    toast("Build a grid first.", "error");
    return;
  }
  if (!grid.next) {
    toast("Every grid position is measured.", "ok");
    return;
  }
  state.pin = { x: grid.next.x, y: grid.next.y };
  $("pin-position").textContent = `${grid.next.x.toFixed(2)} m, ${grid.next.y.toFixed(2)} m`;
  map.setData({ pin: state.pin });
  map.centerOn(grid.next.x, grid.next.y);
  updateRecordButton();
  toast(`Next grid spot: ${grid.next.x.toFixed(2)} m, ${grid.next.y.toFixed(2)} m.`);
});

$("grid-clear")?.addEventListener("click", async () => {
  try {
    state.grid = await api("/api/grid", { method: "DELETE" });
    if (state.survey) state.survey.grid = state.grid;
    renderGrid();
    renderStats();
  } catch (error) {
    setStatus($("grid-status"), error.message, "error");
  }
});

/* ------------------------------------------------------------------ */
/* points                                                              */
/* ------------------------------------------------------------------ */

function pointMetaTitle(point) {
  const parts = [];
  if (point.mean_dbm !== null && point.mean_dbm !== undefined) {
    parts.push(`mean ${fmt(point.mean_dbm, 1)} dBm`);
  }
  if (point.min_dbm !== null && point.min_dbm !== undefined) {
    parts.push(`min ${fmt(point.min_dbm, 0)} dBm`);
  }
  if (point.max_dbm !== null && point.max_dbm !== undefined) {
    parts.push(`max ${fmt(point.max_dbm, 0)} dBm`);
  }
  if (point.bssid) parts.push(`BSSID ${point.bssid}`);
  if (point.loss_estimated) {
    parts.push(`loss ${point.loss_basis || "estimated"}`);
  }
  if (point.tx_alive === false) parts.push("TX not heard in the last 2 s");
  if (point.rx_alive === false) parts.push("RX not heard in the last 2 s");
  return parts.join(" · ") || "Measured point";
}

function renderPoints() {
  const list = $("points-list");
  const points = state.points || [];
  $("points-count").textContent = String(points.length);
  $("points-empty").hidden = points.length > 0;
  list.innerHTML = points
    .map(
      (point) => `
      <li class="point-row${state.rerecordId === point.id ? " is-selected" : ""}" data-id="${point.id}">
        <div class="point-main">
          <span class="point-id">#${point.id}</span>
          <span class="point-pos">${point.x.toFixed(1)}, ${point.y.toFixed(1)} m</span>
          <span class="point-dbm">${dbm(point.median_dbm, 0)} dBm · about ${signalPct(point.median_dbm)} %</span>
          <span class="quality quality-${point.quality}">${point.quality}</span>
        </div>
        <div class="point-meta muted small" title="${escapeHtml(pointMetaTitle(point))}">
          ${point.samples} samples${point.loss_estimated ? " (estimated loss)" : ""} · ${fmt(point.loss_pct, 1)}% loss${point.loss_estimated ? " (est.)" : ""} · ${escapeHtml(point.source_type || "esp_now_link")}${point.channel ? ` · ch ${point.channel}` : ""}
        </div>
        <div class="point-actions">
          <button type="button" data-action="rerecord" title="Re-record this spot">Re-record</button>
          <button type="button" data-action="delete" title="Delete this point">Delete</button>
        </div>
      </li>`
    )
    .join("");
}

$("points-list").addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-action]");
  if (!button) return;
  const row = button.closest(".point-row");
  const id = Number(row.dataset.id);
  const point = state.points.find((item) => item.id === id);
  if (!point) return;
  if (button.dataset.action === "delete") {
    try {
      await api(`/api/points/${id}`, { method: "DELETE" });
      if (state.rerecordId === id) state.rerecordId = null;
      toast(`Point #${id} deleted.`, "ok");
      await refreshAfterPointsChange();
    } catch (error) {
      toast(error.message, "error");
    }
    return;
  }
  state.rerecordId = id;
  state.pin = { x: point.x, y: point.y };
  $("pin-position").textContent = `${point.x.toFixed(2)} m, ${point.y.toFixed(2)} m`;
  map.setData({ pin: state.pin });
  map.centerOn(point.x, point.y);
  updateRecordButton();
  renderPoints();
  toast(`Point #${id} selected. Press Re-record to replace it.`);
});

async function refreshAfterPointsChange() {
  const payload = await api("/api/points");
  state.points = payload.points;
  state.pointsKey = pointsKeyOf(state.points);
  map.setData({ points: state.points });
  renderPoints();
  renderStepper();
  await refreshHeat();
}

/* ------------------------------------------------------------------ */
/* recording                                                           */
/* ------------------------------------------------------------------ */

function recordBlocker() {
  const snap = state.snap;
  if (!snap) return "Waiting for the backend.";
  if (!state.room?.custom) return "Draw the room first (step 2).";
  if (snap.source !== "simulated") {
    if (!snap.devices?.rx?.found) return "Connect the receiver first (step 1).";
    if (snap.status?.state === "no_data") return "No data from the transmitter — check that it is powered.";
  }
  if (!state.tx?.placed) return "Place the transmitter first (step 3).";
  if (!state.pin) return "Click a spot inside the room on the map.";
  if (state.snap?.recording?.active) return "A recording is already running.";
  return "";
}

function updateRecordButton() {
  const blocker = recordBlocker();
  const button = $("record-btn");
  if (state.snap?.recording?.active) {
    button.disabled = true;
    setStatus($("record-reason"), "Recording… keep the receiver still.", "");
    return;
  }
  button.disabled = Boolean(blocker);
  setStatus($("record-reason"), blocker || "Ready. Stand at the selected spot.", "");
  $("record-btn").textContent = state.rerecordId
    ? `Re-record ${state.settings?.record_seconds ?? 30} s`
    : `Record ${state.settings?.record_seconds ?? 30} s`;
}

let countdownTimer = null;

function showCountdown(seconds, onComplete) {
  const overlay = $("map-countdown");
  const numEl = $("map-countdown-number");
  const labelEl = $("map-countdown-label");
  overlay.hidden = false;
  let remaining = seconds;
  numEl.textContent = String(remaining);

  function beep() {
    try {
      const ctx = new (window.AudioContext || window.webkitAudioContext)();
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.connect(gain); gain.connect(ctx.destination);
      osc.frequency.value = 880;
      gain.gain.value = 0.15;
      osc.start();
      osc.stop(ctx.currentTime + 0.12);
    } catch {
      /* no audio */
    }
  }

  const tick = () => {
    if (remaining <= 0) {
      clearInterval(countdownTimer);
      countdownTimer = null;
      overlay.hidden = true;
      // Optional spoken prompt
      if (window.speechSynthesis && state.settings?.spoken_prompts) {
        try { window.speechSynthesis.speak(new SpeechSynthesisUtterance("Recording")); } catch { /* ignore */ }
      }
      try { navigator.vibrate?.(200); } catch { /* ignore */ }
      onComplete();
      return;
    }
    numEl.textContent = String(remaining);
    if (remaining <= 3 && state.settings?.sound_beeps !== false) beep();
    remaining -= 1;
  };
  tick();
  countdownTimer = setInterval(tick, 1000);
}

function cancelCountdown() {
  if (countdownTimer) {
    clearInterval(countdownTimer);
    countdownTimer = null;
    $("map-countdown").hidden = true;
    toast("Countdown cancelled.");
  }
}

$("record-btn").addEventListener("click", async () => {
  const blocker = recordBlocker();
  if (blocker) {
    toast(blocker, "error");
    return;
  }
  const countdown = Math.max(0, Math.min(30, Number(state.settings?.countdown_seconds ?? 5)));
  const height = Number($("rx-height").value);
  const targetSsid = $("target-wifi-select")?.value || "";
  const targetNetwork = targetSsid
    ? cachedWifiNetworks
        .filter((network) => (network.ssid || "") === targetSsid)
        .sort((a, b) => (b.signal_dbm ?? -999) - (a.signal_dbm ?? -999))[0]
    : null;
  const startRecording = async () => {
    try {
      await api("/api/points/record", {
        method: "POST",
        body: JSON.stringify({
          x: state.pin.x,
          y: state.pin.y,
          seconds: Number(state.settings?.record_seconds ?? 30),
          rx_height_m: Number.isFinite(height) && height >= 0 ? height : null,
          point_id: state.rerecordId || null,
          bssid: targetNetwork?.bssid || null,
          samples: state.survey?.grid?.exists
            ? Number(state.survey.grid.samples_per_point || 1)
            : null,
        }),
      });
      $("record-btn").disabled = true;
      // Wake lock
      try {
        if (state.settings?.wake_lock && "wakeLock" in navigator) {
          await navigator.wakeLock.request("screen");
        }
      } catch { /* ignore */ }
    } catch (error) {
      toast(error.message, "error");
    }
  };
  if (countdown === 0) {
    startRecording();
  } else {
    showCountdown(countdown, startRecording);
  }
});

$("record-cancel").addEventListener("click", () => {
  if (countdownTimer) { cancelCountdown(); return; }
  (async () => {
    try {
      await api("/api/points/cancel", { method: "POST", body: "{}" });
    } catch (error) {
      toast(error.message, "error");
    }
  })();
});

$("record-cancel").addEventListener("click", async () => {
  try {
    await api("/api/points/cancel", { method: "POST", body: "{}" });
  } catch (error) {
    toast(error.message, "error");
  }
});

$("suggest-btn").addEventListener("click", () => {
  const suggestion = state.snap?.suggest || state.heat?.suggestion;
  if (!suggestion) {
    toast("Record a first point, then AirTrace can suggest where to go next.", "error");
    return;
  }
  state.pin = { x: suggestion.x, y: suggestion.y };
  $("pin-position").textContent = `${suggestion.x.toFixed(2)} m, ${suggestion.y.toFixed(2)} m`;
  map.setData({ pin: state.pin });
  map.centerOn(suggestion.x, suggestion.y);
  updateRecordButton();
  toast(`Next spot: ${suggestion.x.toFixed(2)} m, ${suggestion.y.toFixed(2)} m (${suggestion.distance_m.toFixed(1)} m from the nearest point).`);
});

/* ------------------------------------------------------------------ */
/* step 1                                                              */
/* ------------------------------------------------------------------ */

$("scan-devices").addEventListener("click", async () => {
  setStatus($("scan-result"), "Scanning serial ports…");
  try {
    const result = await api("/api/devices/scan", { method: "POST", body: "{}" });
    setStatus($("scan-result"), result.message || "Scan finished.", "ok");
    if (result.selected_port) toast(`Receiver found on ${result.selected_port}.`, "ok");
    else toast("No receiver found. Check the USB cable and close Arduino Serial Monitor.", "error");
  } catch (error) {
    setStatus($("scan-result"), error.message, "error");
  }
});

$("tx-picker").addEventListener("change", async (event) => {
  try {
    await api("/api/devices/select", {
      method: "POST",
      body: JSON.stringify({ mac: event.target.value }),
    });
  } catch (error) {
    toast(error.message, "error");
  }
});

/* ------------------------------------------------------------------ */
/* step 2 — room                                                       */
/* ------------------------------------------------------------------ */

document.querySelectorAll("[data-room-mode]").forEach((button) => {
  button.addEventListener("click", () => {
    const mode = button.dataset.roomMode;
    document.querySelectorAll("[data-room-mode]").forEach((other) => other.classList.toggle("is-active", other === button));
    $("room-pane-rectangle").hidden = mode !== "rectangle";
    $("room-pane-sketch").hidden = mode !== "sketch";
    $("room-pane-more").hidden = mode !== "more";
    if (mode === "rectangle" && state.room) {
      $("room-width").value = state.room.width_m.toFixed(2);
      $("room-depth").value = state.room.depth_m.toFixed(2);
    }
  });
});

$("create-room").addEventListener("click", async () => {
  const width = Number($("room-width").value);
  const depth = Number($("room-depth").value);
  if (!(width > 0) || !(depth > 0)) {
    setStatus($("room-status"), "Width and depth must be positive numbers.", "error");
    return;
  }
  setStatus($("room-status"), "Creating…");
  try {
    const quality = $("room-quality").value.trim();
    const payload = await api("/api/room", {
      method: "PUT",
      body: JSON.stringify({ width_m: width, depth_m: depth, quality: quality || undefined }),
    });
    state.room = payload.room;
    state.tx = payload.tx;
    state.roomKey = "";
    map.setSketch(null);
    map.setData({ room: payload.room, tx: payload.tx });
    map.fit();
    syncSketchRow();
    renderRoomSummary();
    renderStepper();
    setStatus($("room-status"), `Room created: ${payload.room.width_m} × ${payload.room.depth_m} m.`, "ok");
    await refreshHeat();
  } catch (error) {
    setStatus($("room-status"), error.message, "error");
  }
});

$("sketch-file").addEventListener("change", async (event) => {
  const file = event.target.files?.[0];
  if (!file) return;
  setStatus($("sketch-status"), "Uploading sketch…");
  const body = new FormData();
  body.append("file", file);
  try {
    const info = await api("/api/room/sketch", { method: "POST", body });
    state.sketch = info;
    state.mPerPx = null;
    state.scaleRef = null;
    $("sketch-scale-row").hidden = false;
    $("sketch-tools").hidden = true;
    $("sketch-distance").value = "";
    map.setMode("scale");
    map.setTraceImage({ url: info.url, width: info.width, height: info.height });
    setStatus($("sketch-status"), "Click two points on the sketch along a wall you measured, then type the real distance.");
  } catch (error) {
    setStatus($("sketch-status"), error.message, "error");
  }
});

$("sketch-pick-scale").addEventListener("click", () => {
  if (!state.sketch) {
    setStatus($("sketch-status"), "Upload a sketch first.", "error");
    return;
  }
  state.scaleRef = null;
  state.mPerPx = null;
  map.setTraceImage({ url: state.sketch.url, width: state.sketch.width, height: state.sketch.height });
  map.setMode("scale");
  setStatus($("sketch-status"), "Click two points along a known distance on the sketch.");
});

$("sketch-distance").addEventListener("input", () => {
  const ref = state.scaleRef;
  const distance = Number($("sketch-distance").value);
  if (!ref || !(distance > 0)) return;
  const pixels = Math.hypot(ref.p2.x - ref.p1.x, ref.p2.y - ref.p1.y);
  if (pixels < 4) {
    setStatus($("sketch-status"), "Those two points are too close — pick points farther apart.", "error");
    return;
  }
  state.mPerPx = distance / pixels;
  $("sketch-tools").hidden = false;
  map.setMode("trace");
  setStatus(
    $("sketch-status"),
    `Scale set: ${state.mPerPx.toFixed(4)} m per pixel. Now click the room corners, then Finish outline.`,
    "ok"
  );
  $("trace-count").textContent = "0 corners · click the perimeter corners in order.";
});

$("trace-undo").addEventListener("click", () => {
  map.undoTracePoint();
});

$("trace-obstacle").addEventListener("click", () => {
  if (!map.isTracing()) return;
  map.setMode("obstacle");
  toast("Drag a rectangle over the obstacle on the sketch. Press Add obstacle again to stop.");
});

$("trace-finish").addEventListener("click", finishTrace);

async function finishTrace() {
  const trace = map.getTrace();
  if (!state.mPerPx) {
    setStatus($("sketch-status"), "Set the scale first: two points and their real distance.", "error");
    return;
  }
  if (trace.points.length < 3) {
    setStatus($("sketch-status"), "Trace at least 3 corners around the room.", "error");
    return;
  }
  const outline = trace.points.map((point) => [point.x * state.mPerPx, point.y * state.mPerPx]);
  const obstacles = trace.obstacles.map((rect) => ({
    outline: [
      [rect.x * state.mPerPx, rect.y * state.mPerPx],
      [(rect.x + rect.w) * state.mPerPx, rect.y * state.mPerPx],
      [(rect.x + rect.w) * state.mPerPx, (rect.y + rect.h) * state.mPerPx],
      [rect.x * state.mPerPx, (rect.y + rect.h) * state.mPerPx],
    ],
  }));
  try {
    const payload = await api("/api/room", {
      method: "PUT",
      body: JSON.stringify({
        outline,
        obstacles,
        source: "sketch",
        quality: `Traced from a sketch · scale ${state.mPerPx.toFixed(4)} m/px`,
        sketch: {
          id: state.sketch.id,
          url: state.sketch.url,
          m_per_px: state.mPerPx,
          width: state.sketch.width,
          height: state.sketch.height,
        },
      }),
    });
    state.room = payload.room;
    state.tx = payload.tx;
    state.roomKey = "";
    map.exitTrace();
    map.setData({ room: payload.room, tx: payload.tx });
    map.setSketch(payload.room.sketch?.url || null);
    map.fit();
    syncSketchRow();
    renderRoomSummary();
    renderStepper();
    setStatus($("sketch-status"), `Room created: ${payload.room.width_m} × ${payload.room.depth_m} m.`, "ok");
    await refreshHeat();
  } catch (error) {
    setStatus($("sketch-status"), error.message, "error");
  }
}

$("sketch-opacity").addEventListener("input", (event) => {
  map.setData({ sketchOpacity: Number(event.target.value) / 100 });
});

function syncSketchRow() {
  const hasSketch = Boolean(state.room?.sketch?.id);
  const row = $("sketch-opacity-row");
  if (row) row.hidden = !hasSketch;
  const input = $("sketch-opacity");
  if (input && hasSketch) {
    const opacity = Number(input.value) / 100;
    map.setData({ sketchOpacity: opacity });
  }
}

$("create-preset").addEventListener("click", async () => {
  const kind = $("preset-kind").value;
  const width = Number($("preset-width").value);
  const depth = Number($("preset-depth").value);
  const cutWidth = Number($("preset-cut-width").value);
  const cutDepth = Number($("preset-cut-depth").value);
  if (!(width > 0) || !(depth > 0)) {
    setStatus($("preset-status"), "Width and depth must be positive.", "error");
    return;
  }
  const params =
    kind === "l_shape"
      ? { width_m: width, depth_m: depth, cut_width_m: cutWidth, cut_depth_m: cutDepth }
      : kind === "u_shape"
        ? { width_m: width, depth_m: depth, notch_width_m: cutWidth, notch_depth_m: cutDepth }
        : { width_m: width, depth_m: depth, leg_width_m: cutWidth, leg_depth_m: cutDepth };
  try {
    const payload = await api("/api/room/preset", {
      method: "POST",
      body: JSON.stringify({ kind, params }),
    });
    state.room = payload.room;
    state.tx = payload.tx;
    state.roomKey = "";
    map.setSketch(null);
    map.setData({ room: payload.room, tx: payload.tx });
    map.fit();
    renderRoomSummary();
    renderStepper();
    setStatus($("preset-status"), `${kind.replace("_", " ")} created.`, "ok");
    await refreshHeat();
  } catch (error) {
    setStatus($("preset-status"), error.message, "error");
  }
});

$("preset-kind").addEventListener("change", () => {
  const kind = $("preset-kind").value;
  const labels = document.querySelectorAll("#preset-cut-row .field-label");
  if (labels.length === 2) {
    if (kind === "l_shape") {
      labels[0].textContent = "Cut-out width (m)";
      labels[1].textContent = "Cut-out depth (m)";
    } else if (kind === "u_shape") {
      labels[0].textContent = "Notch width (m)";
      labels[1].textContent = "Notch depth (m)";
    } else {
      labels[0].textContent = "Leg width (m)";
      labels[1].textContent = "Leg depth (m)";
    }
  }
});

$("clear-points").addEventListener("click", async () => {
  const count = state.points.length;
  if (!count) {
    setStatus($("clear-points-status"), "No measured points to clear.");
    return;
  }
  const noun = count === 1 ? "point" : "points";
  if (!window.confirm(`Delete all ${count} measured ${noun} and start a new survey? The room outline and transmitter stay. This cannot be undone.`)) {
    return;
  }
  setStatus($("clear-points-status"), "Clearing…");
  try {
    await api("/api/points/clear", { method: "POST", body: "{}" });
    resetPointsUi();
    await refreshAfterPointsChange();
    await refreshSurvey();
    setStatus($("clear-points-status"), `Cleared ${count} measured ${noun} from this survey.`, "ok");
    toast("Current survey cleared. Historical surveys are untouched.", "ok");
  } catch (error) {
    setStatus($("clear-points-status"), error.message, "error");
  }
});

$("reset-survey")?.addEventListener("click", async () => {
  const count = state.points.length;
  if (
    !window.confirm(
      `Reset the active survey? This deletes its ${count} measured point(s) and starts a new survey. Other surveys, the room and the transmitter stay. This cannot be undone.`
    )
  ) {
    return;
  }
  setStatus($("clear-points-status"), "Resetting…");
  try {
    const payload = await api("/api/survey/reset", {
      method: "POST",
      body: JSON.stringify({}),
    });
    state.survey = payload.survey;
    state.surveys = payload.surveys || [];
    resetPointsUi();
    await refreshAfterPointsChange();
    await refreshSurvey();
    setStatus($("clear-points-status"), `New survey started. ${payload.survey.removed_points} point(s) removed.`, "ok");
    toast("Reset done. The active survey is empty and ready to measure.", "ok");
  } catch (error) {
    setStatus($("clear-points-status"), error.message, "error");
  }
});

$("new-survey")?.addEventListener("click", async () => {
  if (
    !window.confirm(
      "Start a new survey? The current survey keeps all its points and stays in the database."
    )
  ) {
    return;
  }
  try {
    const payload = await api("/api/survey/new", {
      method: "POST",
      body: JSON.stringify({}),
    });
    state.survey = payload.survey;
    state.surveys = payload.surveys || [];
    resetPointsUi();
    await refreshAfterPointsChange();
    await refreshSurvey();
    toast(`Started ${payload.survey.label}.`, "ok");
  } catch (error) {
    toast(error.message, "error");
  }
});

$("survey-list")?.addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-survey]");
  if (!button) return;
  const surveyId = Number(button.dataset.survey);
  const row = (state.surveys || []).find((item) => item.id === surveyId);
  if (button.dataset.action === "delete") {
    if (!window.confirm(`Delete ${row?.label || `survey ${surveyId}`} and its ${row?.points ?? 0} points? This cannot be undone.`)) {
      return;
    }
    try {
      const result = await api(`/api/surveys/${surveyId}`, { method: "DELETE" });
      state.surveys = result.surveys || [];
      renderSurveyList();
      toast(`Survey ${surveyId} deleted.`, "ok");
    } catch (error) {
      toast(error.message, "error");
    }
    return;
  }
  try {
    const payload = await api("/api/survey/active", {
      method: "POST",
      body: JSON.stringify({ survey_id: surveyId }),
    });
    state.survey = payload.survey;
    state.surveys = payload.surveys || [];
    resetPointsUi();
    await refreshAfterPointsChange();
    await refreshSurvey();
    toast(`Opened ${payload.survey.label}.`, "ok");
  } catch (error) {
    toast(error.message, "error");
  }
});

function renderRoomSummary() {
  if (!state.room) return;
  $("room-summary-line").textContent = state.room.custom
    ? `${state.room.width_m.toFixed(2)} × ${state.room.depth_m.toFixed(2)} m · ${state.room.area_m2.toFixed(1)} m²${state.room.obstacles?.length ? ` · ${state.room.obstacles.length} obstacle(s)` : ""}`
    : "Default room from the configuration file — draw the real room above.";
  $("room-summary-quality").textContent = state.room.quality || "";
}

/* ------------------------------------------------------------------ */
/* step 3 — transmitter                                                */
/* ------------------------------------------------------------------ */

async function placeTx() {
  const x = Number($("tx-x").value);
  const y = Number($("tx-y").value);
  const estimated = $("tx-est").value === "" ? null : Number($("tx-est").value);
  if (!Number.isFinite(x) || !Number.isFinite(y)) {
    setStatus($("tx-status"), "Enter both x and y in metres.", "error");
    return;
  }
  try {
    const tx = await api("/api/tx", {
      method: "PUT",
      body: JSON.stringify({ x, y, estimated_m: Number.isFinite(estimated) ? estimated : null }),
    });
    state.tx = tx;
    map.setData({ tx });
    state.roomKey = "";
    renderStepper();
    setStatus($("tx-status"), `Transmitter at ${tx.x.toFixed(2)} m, ${tx.y.toFixed(2)} m.`, "ok");
    await refreshHeat();
  } catch (error) {
    setStatus($("tx-status"), error.message, "error");
  }
}

$("place-tx").addEventListener("click", placeTx);

// --- B3: Fixed-board placement helper ---
const placementHelper = {
  centre: null,
  wallMidpoints: [],
  init() {
    const room = state.room;
    if (room && room.outline) {
      const points = room.outline;
      const centre = points.reduce((sum, p) => [sum[0] + p[0], sum[1] + p[1]], [0, 0]);
      this.centre = [centre[0] / points.length, centre[1] / points.length];
      this.wallMidpoints = [];
      for (let i = 0; i < points.length; i++) {
        const p1 = points[i];
        const p2 = points[(i + 1) % points.length];
        this.wallMidpoints.push([(p1[0] + p2[0]) / 2, (p1[1] + p2[1]) / 2]);
      }
    }
  },
  show(option) {
    const helper = document.querySelector("#placement-helper");
    if (helper) helper.hidden = false;
    document.querySelectorAll(".placement-btn").forEach(b => b.classList.remove("active"));
    const sel = document.querySelector(`[data-place="${option}"]`);
    if (sel) sel.classList.add("active");
  },
  hide() {
    const helper = document.querySelector("#placement-helper");
    if (helper) helper.hidden = true;
  },
  updateDistances(distancesM, sentenceText) {
    const distEl = document.querySelector("#placement-distances");
    if (distEl) {
      distEl.hidden = false;
      distEl.textContent = `min: ${distancesM.min.toFixed(1)} m, typical: ${distancesM.typical.toFixed(1)} m, max: ${distancesM.max.toFixed(1)} m`;
    }
    const sentEl = document.querySelector("#placement-sentence");
    if (sentEl) {
      sentEl.hidden = false;
      sentEl.textContent = sentenceText;
    }
  },
  async placeAt(x, y) {
    $("tx-x").value = x;
    $("tx-y").value = y;
    $("tx-est").value = "";
    await placeTx();
  },
  async placeCentre() {
    this.init();
    if (!this.centre) return;
    const [cx, cy] = this.centre;
    await this.placeAt(cx, cy);
    this.updateDistances(
      { min: 0.5, typical: Math.hypot(cx, cy), max: Math.hypot(cx, cy) * 1.5 },
      `Placed at room centre (${cx.toFixed(1)}, ${cy.toFixed(1)} m). Measure from here to the moving board.`
    );
  },
  async placeNearestCorner() {
    this.init();
    const room = state.room;
    if (room && room.outline) {
      const corners = room.outline;
      const centre = this.centre || [0, 0];
      let best = 0;
      let bestDist = Infinity;
      for (let i = 0; i < corners.length; i++) {
        const d = Math.hypot(corners[i][0] - centre[0], corners[i][1] - centre[1]);
        if (d < bestDist) { bestDist = d; best = i; }
      }
      const [cx, cy] = corners[best];
      await this.placeAt(cx, cy);
      this.updateDistances(
        { min: 0.3, typical: bestDist, max: bestDist * 1.5 },
        `Placed at nearest corner (${cx.toFixed(1)}, ${cy.toFixed(1)} m). Measure from here to the moving board.`
      );
    }
  },
  async placeMiddleOfWall() {
    this.init();
    const room = state.room;
    if (room && room.outline && this.wallMidpoints.length > 0) {
      let bestIdx = 0;
      let bestLen = 0;
      for (let i = 0; i < this.wallMidpoints.length; i++) {
        const p1 = room.outline[i];
        const p2 = room.outline[(i + 1) % room.outline.length];
        const len = Math.hypot(p2[0] - p1[0], p2[1] - p1[1]);
        if (len > bestLen) { bestLen = len; bestIdx = i; }
      }
      const [mx, my] = this.wallMidpoints[bestIdx];
      await this.placeAt(mx, my);
      this.updateDistances(
        { min: 0.3, typical: bestLen * 0.3, max: bestLen * 0.7 },
        `Placed at middle of longest wall (${mx.toFixed(1)}, ${my.toFixed(1)} m). Measure from here to the moving board.`
      );
    }
  },
  async placeCustom() {
    this.hide();
    setStatus($("tx-status"), "Custom position: enter x,y manually or click the map.", "ok");
  }
};

// Wire up placement buttons
document.querySelectorAll(".placement-btn").forEach(b => {
  b.addEventListener("click", () => {
    const option = b.dataset.place;
    placementHelper.show(option);
    switch (option) {
      case "centre":
        placementHelper.placeCentre();
        break;
      case "corner":
        placementHelper.placeNearestCorner();
        break;
      case "wall":
        placementHelper.placeMiddleOfWall();
        break;
      case "custom":
        placementHelper.placeCustom();
        break;
    }
  });
});

/* ------------------------------------------------------------------ */
/* step 5 — results                                                    */
/* ------------------------------------------------------------------ */

function renderResults() {
  const analysis = state.analysis;
  const ready = Boolean(analysis?.ready);
  $("results-empty").hidden = ready;
  $("results-body").hidden = !ready;
  if (!ready) {
    const settingsMin = state.settings?.min_points_analysis ?? 8;
    const have = state.points.length;
    $("results-empty").querySelector("h3").textContent = `Need at least ${settingsMin} points`;
    $("results-empty-text").textContent =
      have === 0
        ? "Record points first. Coverage starts at 8 points so the numbers mean something."
        : `${have} of ${settingsMin} points recorded. Keep going — the heatmap already shows the shape of the signal.`;
    return;
  }

  const strong = analysis.strong;
  const fair = analysis.fair;
  const weak = analysis.weak;
  $("cov-strong").textContent = `${strong.pct.toFixed(1)} % · ${strong.area_m2.toFixed(1)} m²`;
  $("cov-fair").textContent = `${fair.pct.toFixed(1)} % · ${fair.area_m2.toFixed(1)} m²`;
  $("cov-weak").textContent = `${weak.pct.toFixed(1)} % · ${weak.area_m2.toFixed(1)} m²`;
  $("bar-strong").style.width = `${strong.pct}%`;
  $("bar-fair").style.width = `${fair.pct}%`;
  $("bar-weak").style.width = `${weak.pct}%`;
  $("thr-strong").textContent = analysis.thresholds.strong_dbm.toFixed(0);
  $("thr-weak").textContent = analysis.thresholds.weak_below_dbm.toFixed(0);
  $("thr-fair").textContent = `${analysis.thresholds.weak_below_dbm.toFixed(0)}…${analysis.thresholds.strong_dbm.toFixed(0)}`;
  $("unknown-area").textContent = `${analysis.unknown_area_m2.toFixed(1)} m² of the ${analysis.room_area_m2.toFixed(1)} m² room has no estimate (${analysis.unknown_pct.toFixed(1)} %).`;

  $("weak-zones").innerHTML = analysis.weak_zones
    .map(
      (zone) =>
        `<li><span>${zone.label} · worst ${zone.worst_dbm.toFixed(0)} dBm</span><strong>${zone.area_m2.toFixed(1)} m²</strong></li>`
    )
    .join("");
  $("weak-none").hidden = analysis.weak_zones.length > 0;

  $("model-rows").innerHTML = (analysis.models || [])
    .map(
      (row) =>
        `<tr class="${row.chosen ? "is-chosen" : ""}"><td>${row.label}${row.chosen ? " ✓" : ""}</td><td>${row.mae_db === null ? "—" : row.mae_db.toFixed(2)}</td><td>${row.rmse_db === null ? "—" : row.rmse_db.toFixed(2)}</td></tr>`
    )
    .join("");
  $("model-note").textContent = analysis.typical_error_db
    ? `Selected method: ${analysis.method_label} · leave-one-out RMSE ±${analysis.typical_error_db.toFixed(1)} dB. Hover the map to see whether a value is measured or estimated.`
    : "Not enough points for a model comparison yet.";
  const uncertainty = $("model-uncertainty");
  if (uncertainty) {
    uncertainty.textContent =
      analysis.method === "gaussian_process"
        ? "The Gaussian process also reports a predictive uncertainty grid. Predicted values are never labelled as measurements."
        : analysis.method === "direct"
          ? "Direct mode: only measured values are shown, so there is nothing to cross-validate."
          : "All methods use the same measured points, so their scores are directly comparable.";
  }
}

$("results-go-survey").addEventListener("click", () => showStep(4));

$("contours-toggle").addEventListener("change", (event) => {
  map.setOptions({ showContours: event.target.checked });
});


/* ------------------------------------------------------------------ */
/* settings drawer                                                     */
/* ------------------------------------------------------------------ */

function applySettingsToUi() {
  const settings = state.settings;
  if (!settings) return;
  $("set-record").value = String(Math.round(settings.record_seconds));
  $("set-gap").value = settings.max_gap_m;
  $("set-strong").value = settings.strong_dbm;
  $("set-weak").value = settings.weak_below_dbm;
  $("set-std").value = settings.unstable_std_db;
  $("set-rerecord").value = settings.rerecord_warn_db;
  $("set-rx-height").value = settings.rx_height_m ?? "";
  if (!$("rx-height").value) $("rx-height").value = settings.rx_height_m ?? "";
  $("record-btn").textContent = `Record ${Math.round(settings.record_seconds)} s`;
}

// Theme handling
function applyTheme() {
  const theme = localStorage.getItem("airtrace-theme") || "dark";
  document.documentElement.dataset.theme = theme;
  $("theme-toggle").textContent = theme === "dark" ? "☀" : "◐";
  $("theme-toggle").title = theme === "dark" ? "Switch to light theme" : "Switch to dark theme";
  map.draw();
  if (map3d) map3d.draw();
}

function toggleTheme() {
  const current = document.documentElement.dataset.theme || "dark";
  const next = current === "dark" ? "light" : "dark";
  localStorage.setItem("airtrace-theme", next);
  applyTheme();
}

$("settings-save").addEventListener("click", async () => {
  try {
    const payload = await api("/api/settings", {
      method: "POST",
      body: JSON.stringify({
        record_seconds: Number($("set-record").value),
        max_gap_m: Number($("set-gap").value),
        strong_dbm: Number($("set-strong").value),
        weak_below_dbm: Number($("set-weak").value),
        unstable_std_db: Number($("set-std").value),
        rerecord_warn_db: Number($("set-rerecord").value),
        rx_height_m: $("set-rx-height").value === "" ? null : Number($("set-rx-height").value),
        survey_role: $("set-role").value,
      }),
    });
    state.settings = payload;
    applySettingsToUi();
    setStatus($("settings-status"), "Settings saved.", "ok");
    await refreshHeat();
  } catch (error) {
    setStatus($("settings-status"), error.message, "error");
  }
});

// Persist appearance & role from settings drawer
$("set-appearance").addEventListener("change", () => {
  const theme = $("set-appearance").value;
  localStorage.setItem("airtrace-theme", theme);
  applyTheme();
});

$("set-role").addEventListener("change", () => {
  renderRole();
});

$("settings-reset").addEventListener("click", async () => {
  try {
    state.settings = await api("/api/settings/thresholds/reset", { method: "POST", body: "{}" });
    applySettingsToUi();
    setStatus($("settings-status"), "Thresholds reset to −60 / −70 dBm.", "ok");
    await refreshHeat();
  } catch (error) {
    setStatus($("settings-status"), error.message, "error");
  }
});

/* ------------------------------------------------------------------ */
/* drawers, tabs, chrome                                               */
/* ------------------------------------------------------------------ */

function toggleDrawer(id, force) {
  const drawer = $(id);
  const open = force ?? drawer.hidden;
  drawer.hidden = !open;
  document.querySelectorAll(".drawer").forEach((other) => {
    if (other !== drawer) other.hidden = true;
  });
  $("diag-toggle").setAttribute("aria-expanded", String(!$("diag-drawer").hidden));
  $("settings-toggle").setAttribute("aria-expanded", String(!$("settings-drawer").hidden));
}

document.querySelectorAll("[data-close]").forEach((button) => {
  button.addEventListener("click", () => toggleDrawer(button.dataset.close, false));
});
$("diag-toggle").addEventListener("click", () => toggleDrawer("diag-drawer"));
$("settings-toggle").addEventListener("click", () => toggleDrawer("settings-drawer"));

async function showAbout() {
  toggleDrawer("about-drawer");
  $("about-toggle").setAttribute("aria-expanded", String(!$("about-drawer").hidden));
  if ($("about-drawer").hidden) return;
  try {
    const info = await api("/api/version");
    $("about-version").textContent = info.app_version || "—";
    $("about-commit").textContent = info.git_commit || "not a git checkout";
    $("about-schema").textContent = info.schema_version ?? "—";
    $("about-rx-fw").textContent = info.firmware?.rx ?? "not heard yet";
    $("about-tx-fw").textContent = info.firmware?.tx ?? "not heard yet";
    $("about-source").textContent = info.source === "simulated" ? "Demo (simulated)" : "Real hardware";
  } catch (error) {
    $("about-commit").textContent = error.message;
  }
}
$("about-toggle").addEventListener("click", showAbout);

// Backup is one zip; restore shows the summary first and asks before writing.
$("backup-export").addEventListener("click", () => download("/api/backup/export"));
$("backup-pick").addEventListener("click", () => $("backup-file").click());
$("backup-file").addEventListener("change", async (event) => {
  const file = event.target.files?.[0];
  event.target.value = "";
  if (!file) return;
  const status = $("backup-status");
  setStatus(status, "Checking the backup…");
  try {
    const raw = await file.arrayBuffer();
    const preview = await fetch("/api/backup/restore", { method: "POST", body: raw }).then(
      async (response) => {
        if (!response.ok) throw new Error((await response.json()).detail);
        return response.json();
      },
    );
    const points = preview.incoming?.survey_points ?? 0;
    const ok = confirm(
      `Restore ${file.name}?\n\nThe backup holds ${points} points. The current project will be replaced.`,
    );
    if (!ok) {
      setStatus(status, "Restore cancelled. Nothing was changed.");
      return;
    }
    const done = await fetch("/api/backup/restore?confirm=true", { method: "POST", body: raw }).then(
      async (response) => {
        if (!response.ok) throw new Error((await response.json()).detail);
        return response.json();
      },
    );
    setStatus(status, done.message || "Project restored.", "ok");
    setTimeout(() => location.reload(), 1200);
  } catch (error) {
    setStatus(status, error.message, "error");
  }
});

// Presentation mode: full-screen map with the legend and the live value.
function setPresentation(on) {
  document.body.classList.toggle("presenting", on);
  $("present-toggle").setAttribute("aria-pressed", String(on));
  $("present-live").hidden = !on;
  if (on) {
    map.resize();
    map.draw();
  }
}
$("present-toggle").addEventListener("click", () => {
  setPresentation(!document.body.classList.contains("presenting"));
});
document.addEventListener("keydown", (event) => {
  const typing = event.target.closest?.("input, textarea, select");
  if (!typing && (event.key === "p" || event.key === "P")) {
    setPresentation(!document.body.classList.contains("presenting"));
  }
  if (event.key === "Escape") setPresentation(false);
});

$("tab-map").addEventListener("click", () => setView("map"));
$("tab-wifi").addEventListener("click", () => setView("wifi"));

document.querySelectorAll("#stepper li button").forEach((button) => {
  button.addEventListener("click", () => showStep(Number(button.dataset.step)));
});

$("status-chip").addEventListener("click", (event) => {
  event.stopPropagation();
  const detail = $("status-detail");
  const open = detail.hidden;
  detail.hidden = !open;
  $("status-chip").setAttribute("aria-expanded", String(open));
});
document.addEventListener("click", (event) => {
  if (!event.target.closest(".status-wrap")) {
    $("status-detail").hidden = true;
    $("status-chip").setAttribute("aria-expanded", "false");
  }
});

$("map-fit").addEventListener("click", () => (view3D ? map3d.fit() : map.fit()));
$("map-reset").addEventListener("click", () => (view3D ? map3d.reset() : map.reset()));
$("map-zoom-in").addEventListener("click", () => (view3D ? map3d.zoom(1.25) : map.zoom(1.25)));
$("map-zoom-out").addEventListener("click", () => (view3D ? map3d.zoom(0.8) : map.zoom(0.8)));

/* ------------------------------------------------------------------ */
/* mode switcher (Simulated vs Hardware Detect)                        */
/* ------------------------------------------------------------------ */

function updateModeUi(source) {
  const isSim = source === "simulated";
  $("mode-simulated")?.classList.toggle("is-active", isSim);
  $("mode-hardware")?.classList.toggle("is-active", !isSim);
  $("sim-badge").hidden = !isSim;
  if (state.config) state.config.source = source;
}

async function setSourceMode(mode) {
  try {
    const res = await api("/api/mode", {
      method: "POST",
      body: JSON.stringify({ mode }),
    });
    updateModeUi(res.source);
    toast(
      res.source === "simulated"
        ? "Switched to Simulated mode"
        : "Switched to Hardware Detect mode — scanning serial ports…",
      "ok"
    );
  } catch (error) {
    toast(`Could not switch mode: ${error.message}`, "error");
  }
}

$("mode-simulated")?.addEventListener("click", () => setSourceMode("simulated"));
$("mode-hardware")?.addEventListener("click", () => setSourceMode("hardware"));

/* ------------------------------------------------------------------ */
/* Target Wi-Fi SSID selector & low-strength indicator                 */
/* ------------------------------------------------------------------ */

let cachedWifiNetworks = [];

// The ESP32 radio measures 2.4 GHz only (channels 1-13).
function isFiveGhz(network) {
  return network?.band === "5 GHz" || Number(network?.channel || 0) > 13;
}

function updateTargetWifiStatus() {
  const select = $("target-wifi-select");
  const statusEl = $("target-wifi-status");
  if (!select || !statusEl) return;
  const ssid = select.value;
  statusEl.className = "wifi-target-status";
  if (!ssid) {
    statusEl.textContent = "Using ESP32 receiver link.";
    return;
  }
  const matches = cachedWifiNetworks.filter(
    (n) => (n.ssid || "") === ssid && !isFiveGhz(n)
  );
  if (!matches.length) {
    statusEl.textContent = `"${ssid}" not detected — Low strength (out of range or far).`;
    statusEl.classList.add("is-low");
    return;
  }
  // Pick strongest BSSID for that SSID
  const best = matches.reduce((a, b) => ((b.signal_dbm ?? -999) > (a.signal_dbm ?? -999) ? b : a), matches[0]);
  const rssi = best.signal_dbm;
  const strongThr = state.settings?.strong_dbm ?? -60;
  const weakThr = state.settings?.weak_below_dbm ?? -75;
  if (rssi === null || rssi === undefined || rssi < weakThr) {
    statusEl.textContent = `Low strength (far) · ${rssi ?? "—"} dBm · Ch ${best.channel}`;
    statusEl.classList.add("is-low");
  } else if (rssi >= strongThr) {
    statusEl.textContent = `Strong signal · ${rssi} dBm · Ch ${best.channel}`;
    statusEl.classList.add("is-strong");
  } else {
    statusEl.textContent = `Fair signal · ${rssi} dBm · Ch ${best.channel}`;
    statusEl.classList.add("is-fair");
  }
}

async function refreshTargetWifiList(rescan = false) {
  const select = $("target-wifi-select");
  if (!select) return;
  try {
    const data = await api(rescan ? "/api/wifi/scan" : "/api/wifi/networks");
    cachedWifiNetworks = data.networks || [];
    const current = select.value;
    const measurable = cachedWifiNetworks.filter((n) => !isFiveGhz(n));
    const ssids = [...new Set(measurable.map((n) => n.ssid).filter(Boolean))].sort((a, b) =>
      a.localeCompare(b)
    );
    select.innerHTML = `<option value="">ESP-NOW Link (default)</option>` +
      ssids.map((s) => `<option value="${escapeHtml(s)}">${escapeHtml(s)}</option>`).join("");
    const note = $("target-wifi-band-note");
    if (note) {
      const hidden = cachedWifiNetworks.filter((n) => isFiveGhz(n)).length;
      note.textContent = hidden
        ? `${hidden} 5 GHz network${hidden === 1 ? "" : "s"} hidden — the ESP32 measures only channels 1–13.`
        : "Only 2.4 GHz networks (channels 1–13) can be measured by the ESP32.";
    }
    if (current) select.value = current;
    updateTargetWifiStatus();
  } catch {
    /* keep existing list */
  }
}

$("target-wifi-select")?.addEventListener("change", updateTargetWifiStatus);
$("target-wifi-refresh")?.addEventListener("click", () => refreshTargetWifiList(true));

/* ------------------------------------------------------------------ */
/* boot                                                                */
/* ------------------------------------------------------------------ */

const SPLASH_MIN_MS = 900;
const bootStartedAt = performance.now();

function hideSplash() {
  const splash = $("splash");
  if (!splash) return;
  const wait = Math.max(0, SPLASH_MIN_MS - (performance.now() - bootStartedAt));
  window.setTimeout(() => splash.classList.add("is-hidden"), wait);
}

async function boot() {
  initWifi({ api, toast });
  initSource();
  window.addEventListener("airtrace:source", () => {
    applyModeLabels();
    if (state.step) showStep(state.step);
    renderStepper();
  });
  try {
    const [config, roomPayload, pointsPayload] = await Promise.all([
      api("/api/config"),
      api("/api/room"),
      api("/api/points"),
    ]);
    state.config = config;
    state.room = roomPayload.room;
    state.tx = roomPayload.tx;
    state.points = pointsPayload.points;
    state.settings = config.survey ? { ...config.survey, min_points_analysis: config.spatial.min_points_for_model } : null;

    updateModeUi(config.source);
    refreshTargetWifiList(false);
    $("room-width").value = state.room.width_m.toFixed(2);
    $("room-depth").value = state.room.depth_m.toFixed(2);
    $("preset-width").value = Math.max(2, state.room.width_m).toFixed(1);
    $("preset-depth").value = Math.max(2, state.room.depth_m).toFixed(1);
    $("preset-cut-width").value = "1.5";
    $("preset-cut-depth").value = "1.5";
    if (state.tx) {
      $("tx-x").value = state.tx.x.toFixed(2);
      $("tx-y").value = state.tx.y.toFixed(2);
    }
    applySettingsToUi();

    map.setData({ room: state.room, tx: state.tx, points: state.points });
    map.setSketch(state.room?.sketch?.url || null);
    map.fit();
    renderRoomSummary();
    renderPoints();
    showStep(1);
    renderStepper();

    connect();
    await refreshSurvey();
    await refreshHeat();
    hideSplash();
  } catch (error) {
    toast(`Could not start: ${error.message}`, "error");
    hideSplash();
  }
}

$("theme-toggle").addEventListener("click", toggleTheme);

// Apply theme before first paint
applyTheme();

boot();
