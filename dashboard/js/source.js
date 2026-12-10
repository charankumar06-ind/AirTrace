// v2 board source control: choose what the RX measures, scan Wi-Fi from the
// board, and tune a TX that is on USB. Every action goes through the backend;
// the page never writes to a serial port itself.

const $ = (id) => document.getElementById(id);

const FAV_KEY = "airtrace-v2-favourites";

const state = {
  mode: "ESPNOW",
  bssid: "",
  channel: "",
  measureMode: "link",
  scanning: false,
  scanTimer: null,
  refreshTimer: null,
  available: true,
};

function toast(message, kind = "") {
  const el = $("toast");
  if (!el) return;
  el.textContent = message;
  el.className = `toast${kind ? ` is-${kind}` : ""}`;
  el.hidden = false;
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => {
    el.hidden = true;
  }, 4200);
}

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
    throw new Error(detail);
  }
  return response.json();
}

function setStatus(el, text, kind = "") {
  if (!el) return;
  el.textContent = text;
  el.classList.toggle("is-error", kind === "error");
  el.classList.toggle("is-ok", kind === "ok");
}

function favourites() {
  try {
    const rows = JSON.parse(localStorage.getItem(FAV_KEY) || "[]");
    return Array.isArray(rows) ? rows : [];
  } catch {
    return [];
  }
}

function saveFavourite() {
  const name = prompt("Name this router, for example 'Classroom router':");
  if (!name || !state.bssid) return;
  const rows = favourites().filter((row) => row.bssid !== state.bssid);
  rows.push({ name: name.slice(0, 40), bssid: state.bssid, channel: state.channel });
  localStorage.setItem(FAV_KEY, JSON.stringify(rows.slice(-8)));
  renderFavourites();
  toast(`Saved favourite ${name}.`);
}

function renderFavourites() {
  const select = $("source-favourite");
  if (!select) return;
  const rows = favourites();
  select.innerHTML =
    '<option value="">No favourite chosen</option>' +
    rows
      .map(
        (row) =>
          `<option value="${row.bssid}">${escapeHtml(row.name)} · ${row.bssid} · ch ${row.channel}</option>`,
      )
      .join("");
}

function escapeHtml(text) {
  return String(text ?? "").replace(
    /[&<>"]/g,
    (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[char],
  );
}

function setMode(mode, { apply = false } = {}) {
  state.mode = mode;
  for (const button of document.querySelectorAll("#source-choice [data-source-mode]")) {
    button.classList.toggle("is-active", button.dataset.sourceMode === mode);
  }
  $("source-ap-fields").hidden = mode !== "AP";
  $("source-explain").textContent =
    mode === "AP"
      ? "One board: the RX counts the router's beacons. Carry the RX to each spot; the router stays fixed."
      : "Two boards: the TX sends ESP-NOW packets and the RX measures them. Keep the TX fixed and move the RX.";
  if (apply) applySource();
}

async function applySource() {
  const status = $("source-status");
  const bssid = ($("source-bssid")?.value || "").trim();
  const channel = ($("source-channel")?.value || "").trim();
  if (state.mode === "AP" && (!bssid || !channel)) {
    setStatus(status, "Choose the router BSSID and its channel first. Scan Wi-Fi if you are unsure.", "error");
    return;
  }
  setStatus(status, "Sending the source to the receiver…");
  try {
    const result = await api("/api/source/v2", {
      method: "POST",
      body: JSON.stringify({
        mode: state.mode,
        bssid: state.mode === "AP" ? bssid : null,
        channel: state.mode === "AP" ? Number(channel) : null,
      }),
    });
    state.bssid = bssid;
    state.channel = channel;
    toast(`Source set to ${state.mode}. The receiver must acknowledge it.`, "ok");
    setStatus(status, "Sent. Waiting for the receiver's $ACK,SOURCE…");
    refreshSource(true);
    return result;
  } catch (error) {
    setStatus(status, error.message, "error");
  }
}

function renderScan(scan) {
  const list = $("source-net-list");
  const wrap = $("source-scan-wrap");
  if (!list || !wrap) return;
  wrap.hidden = false;
  const note = $("source-scan-note");
  if (note) {
    note.textContent = scan.scanning
      ? "Scanning… the receiver pauses measurements for 2–4 s."
      : scan.error || `${scan.networks || 0} networks heard by the receiver.`;
  }
  const rows = scan.rows || [];
  if (!rows.length) {
    list.innerHTML = scan.scanning
      ? '<li class="muted small">Listening…</li>'
      : '<li class="muted small">No 2.4 GHz network was heard. Move closer to the router and scan again.</li>';
    return;
  }
  // One row per SSID; when an SSID has several BSSIDs, the row asks which one.
  const bySsid = new Map();
  for (const row of rows) {
    const key = row.hidden ? "(hidden)" : row.ssid;
    if (!bySsid.has(key)) bySsid.set(key, []);
    bySsid.get(key).push(row);
  }
  list.innerHTML = [...bySsid.entries()]
    .map(([ssid, entries]) => {
      const options = entries
        .map(
          (row) =>
            `<option value="${row.bssid}" data-channel="${row.channels?.[0] ?? ""}">${row.bssid} · ch ${row.channels?.[0] ?? "?"} · ${row.rssi ?? "—"} dBm</option>`,
        )
        .join("");
      return `<li>
        <span class="source-net-name">${escapeHtml(ssid)}</span>
        <select class="input source-net-pick" data-ssid="${escapeHtml(ssid)}">${options}</select>
      </li>`;
    })
    .join("");
  for (const select of list.querySelectorAll(".source-net-pick")) {
    select.addEventListener("change", () => {
      const option = select.selectedOptions[0];
      $("source-bssid").value = select.value;
      $("source-channel").value = option?.dataset.channel || "";
    });
  }
  const five = $("source-ghz-note");
  if (five) five.hidden = true;
}

function renderFiveGhz(networks) {
  const note = $("source-ghz-note");
  if (!note) return;
  const five = (networks || []).filter((row) => Number(row.channel) >= 15);
  if (!five.length) {
    note.hidden = true;
    return;
  }
  note.hidden = false;
  note.innerHTML =
    "5 GHz networks from the laptop scan are disabled for this source: " +
    "the ESP32 radio hears 2.4 GHz only.";
}

async function scanWifi() {
  const status = $("source-status");
  if (state.scanning) return;
  state.scanning = true;
  $("source-scan").disabled = true;
  setStatus(status, "Scanning from the board… measurements pause for 2–4 s.");
  try {
    await api("/api/source/v2/scan", { method: "POST" });
    pollScan();
  } catch (error) {
    state.scanning = false;
    $("source-scan").disabled = false;
    setStatus(status, error.message, "error");
  }
}

async function pollScan() {
  try {
    const scan = await api("/api/source/v2/scan");
    renderScan(scan);
    if (scan.scanning) {
      clearTimeout(state.scanTimer);
      state.scanTimer = setTimeout(pollScan, 600);
      return;
    }
    state.scanning = false;
    $("source-scan").disabled = false;
    setStatus(
      $("source-status"),
      scan.error || `${scan.networks || 0} networks heard. Pick one, then press Use this source.`,
      scan.error ? "error" : "ok",
    );
  } catch (error) {
    state.scanning = false;
    $("source-scan").disabled = false;
    setStatus($("source-status"), error.message, "error");
  }
}

async function refreshSource(force = false) {
  let source;
  try {
    source = await api("/api/source/v2");
  } catch {
    return;
  }
  state.available = Boolean(source.available);
  if (!source.available) {
    setStatus(
      $("source-status"),
      source.reason || "Demo mode has no serial port. Switch to Real hardware.",
    );
    return;
  }
  const nextMode = source.measure_mode || "link";
  if (nextMode !== state.measureMode) {
    state.measureMode = nextMode;
    window.dispatchEvent(new CustomEvent("airtrace:source", { detail: nextMode }));
  }
  const src = source.source || {};
  const status = $("source-status");
  if (src.error) {
    setStatus(status, src.error, "error");
  } else if (src.warning) {
    setStatus(status, src.warning, "error");
  } else if (src.confirmed) {
    setStatus(
      status,
      `Source confirmed: ${src.reported}${src.reported === "AP" ? ` · channel ${src.channel ?? "—"}` : ""}.`,
      "ok",
    );
  } else if (src.desired) {
    setStatus(status, `Waiting for the receiver to confirm ${src.desired}…`);
  } else if (force) {
    setStatus(status, "No source chosen yet. Pick Link or Router and press Use this source.");
  }
  const modeEl = $("source-measure-mode");
  if (modeEl) {
    modeEl.textContent =
      state.measureMode === "router"
        ? "Measurement mode: Router (fixed) + RX board (moving). No TX is needed."
        : "Measurement mode: TX (fixed) + RX (moving). Two boards.";
  }
  if (src.desired) {
    if (!state.mode || (!state.bssid && src.desired === "AP")) setMode(src.desired);
    if ($("source-bssid") && !$("source-bssid").value && src.desired_bssid) {
      $("source-bssid").value = src.desired_bssid;
    }
    if ($("source-channel") && !$("source-channel").value && src.desired_channel) {
      $("source-channel").value = src.desired_channel;
    }
  }
  refreshTx();
}

async function refreshTx() {
  let tx;
  try {
    tx = await api("/api/tx/v2");
  } catch {
    return;
  }
  const line = $("v2-tx-line");
  const stats = $("v2-tx-stats");
  if (!line) return;
  if (!tx.port) {
    line.textContent =
      tx.reason ||
      "No TX board on USB. What you see comes from the radio only; plug the TX in to tune it.";
    stats.hidden = true;
    return;
  }
  line.textContent = tx.connected
    ? `TX on ${tx.port}${tx.age_s === null ? "" : ` · last line ${tx.age_s} s ago`}`
    : `TX port ${tx.port} is not open. Check the cable.`;
  stats.hidden = !tx.connected;
  $("v2-tx-sent").textContent = tx.sent_ok ?? "—";
  $("v2-tx-failed").textContent = tx.failed ?? "—";
  $("v2-tx-seq").textContent = tx.seq ?? "—";
  $("v2-tx-ack").textContent = tx.last_ack || "—";
  const status = $("v2-tx-status");
  if (tx.last_error && status) setStatus(status, tx.last_error, "error");
}

async function sendTx(command) {
  const status = $("v2-tx-status");
  try {
    const result = await api("/api/tx/v2", {
      method: "POST",
      body: JSON.stringify({ command }),
    });
    if (result.sent === false) {
      setStatus(status, result.reason, "error");
      return;
    }
    setStatus(status, `Sent ${result.command}. The board answers with $ACK or $ERR.`, "ok");
    setTimeout(refreshTx, 400);
  } catch (error) {
    setStatus(status, error.message, "error");
  }
}

function commandValue(kind) {
  if (kind === "CH") return `CH ${$("tx-ch").value || ""}`;
  if (kind === "RATE") return `RATE ${$("tx-rate").value || ""}`;
  return `PWR ${$("tx-pwr").value || ""}`;
}

export function initSource() {
  if (!$("source-card")) return;
  renderFavourites();
  $("source-choice").addEventListener("click", (event) => {
    const button = event.target.closest("[data-source-mode]");
    if (button) setMode(button.dataset.sourceMode);
  });
  $("source-apply").addEventListener("click", applySource);
  $("source-scan").addEventListener("click", scanWifi);
  $("source-favourite").addEventListener("change", () => {
    const chosen = favourites().find((row) => row.bssid === $("source-favourite").value);
    if (!chosen) return;
    $("source-bssid").value = chosen.bssid;
    $("source-channel").value = chosen.channel;
  });
  $("source-save-fav").addEventListener("click", saveFavourite);
  for (const kind of ["CH", "RATE", "PWR"]) {
    $(`tx-${kind.toLowerCase()}-send`).addEventListener("click", () => sendTx(commandValue(kind)));
  }
  $("tx-pause").addEventListener("click", () => sendTx("PAUSE"));
  $("tx-resume").addEventListener("click", () => sendTx("RESUME"));

  refreshSource(true);
  fetch("/api/wifi/networks")
    .then((response) => (response.ok ? response.json() : null))
    .then((payload) => {
      if (!payload) return;
      const rows = payload.networks || payload.aps || [];
      renderFiveGhz(rows);
    })
    .catch(() => {});

  clearInterval(state.refreshTimer);
  state.refreshTimer = setInterval(() => refreshSource(false), 2500);

  window.addEventListener("airtrace:step", (event) => {
    if (Number(event.detail) === 1) refreshSource(false);
  });
}

export function sourceMeasureMode() {
  return state.measureMode;
}
