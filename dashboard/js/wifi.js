// Wi-Fi networks tab: passive scan of what this computer sees.

let deps = null;
let latest = null;

const $ = (id) => document.getElementById(id);

export function initWifi(dependencies) {
  deps = dependencies;
  $("wifi-scan").addEventListener("click", () => scan());
  $("wifi-csv").addEventListener("click", () => exportCsv());

  $("wifi-rows").addEventListener("change", async (event) => {
    const box = event.target.closest("input[data-mine]");
    if (!box) return;
    const row = box.closest("tr");
    try {
      await deps.api("/api/wifi/mine", {
        method: "POST",
        body: JSON.stringify({
          ssid: row.dataset.ssid,
          bssid: row.dataset.bssid,
          mine: box.checked,
        }),
      });
      await refreshWifi();
    } catch (error) {
      deps.toast(error.message, "error");
      box.checked = !box.checked;
    }
  });

  $("wifi-alert-list").addEventListener("click", async (event) => {
    const button = event.target.closest("button[data-ack]");
    if (!button) return;
    try {
      await deps.api("/api/wifi/alerts/ack", {
        method: "POST",
        body: JSON.stringify({ id: button.dataset.ack }),
      });
      await refreshWifi();
    } catch (error) {
      deps.toast(error.message, "error");
    }
  });
}

export function showWifi() {
  if (!latest) refreshWifi();
}

export async function refreshWifi() {
  if (!deps) return;
  try {
    latest = await deps.api("/api/wifi/networks");
    render(latest);
  } catch (error) {
    $("wifi-error").hidden = false;
    $("wifi-error").textContent = `Could not read the Wi-Fi scan: ${error.message}`;
  }
}

async function scan() {
  $("wifi-scan").disabled = true;
  $("wifi-sub").textContent = "Scanning…";
  try {
    latest = await deps.api("/api/wifi/scan");
    render(latest);
    deps.toast(`Scan finished: ${latest.count ?? 0} networks.`, "ok");
  } catch (error) {
    $("wifi-error").hidden = false;
    $("wifi-error").textContent = error.message;
  } finally {
    $("wifi-scan").disabled = false;
    $("wifi-sub").textContent = "Passive scan of what this computer sees. AirTrace never connects or injects frames.";
  }
}

function render(data) {
  const networks = data.networks || [];
  const alerts = data.alerts || [];
  const mine = new Set(data.mine || []);

  $("wifi-count").textContent = `${data.count ?? networks.length} networks`;
  $("wifi-esp").textContent = `ESP-NOW channel ${data.esp_channel ?? "—"}`;
  const overlap = $("wifi-overlap");
  if (data.esp_channel === null || data.esp_channel === undefined) {
    overlap.textContent = "Channel overlap —";
    overlap.className = "chip";
  } else if (data.overlap_count === 0) {
    overlap.textContent = "No nearby 2.4 GHz network";
    overlap.className = "chip";
  } else {
    overlap.textContent = `${data.overlap_count} network(s) within 4 channels`;
    overlap.className = `chip ${data.overlap_count > 0 ? "is-warn" : ""}`;
  }
  const activeAlerts = alerts.filter((alert) => !alert.acknowledged);
  $("wifi-alerts").textContent = activeAlerts.length ? `${activeAlerts.length} alert(s)` : "No alerts";
  $("wifi-alerts").className = `chip ${activeAlerts.length ? "is-bad" : ""}`;

  const error = $("wifi-error");
  const problem = data.error || data.location_hint;
  error.hidden = !problem;
  error.textContent = problem ? String(problem) : "";
  error.classList.toggle("is-error", Boolean(data.error));

  const channels = new Array(14).fill(0);
  for (const network of networks) {
    if (network.band === "2.4 GHz" || (network.channel >= 1 && network.channel <= 14)) {
      if (network.channel >= 1 && network.channel <= 14) channels[network.channel - 1] += 1;
    }
  }
  const peak = Math.max(1, ...channels);
  $("channel-strip").innerHTML = channels
    .map((count, index) => {
      const channel = index + 1;
      const esp = channel === data.esp_channel;
      const height = count === 0 ? 3 : Math.max(6, Math.round((count / peak) * 58));
      return `<div class="channel-col${esp ? " is-esp" : ""}" title="Channel ${channel}: ${count} network(s)">
        <span class="channel-bar" style="height:${height}px"></span>
        <span class="channel-num">${channel}</span>
      </div>`;
    })
    .join("");
  $("channel-note").textContent = data.esp_channel
    ? `Green column is the ESP-NOW channel ${data.esp_channel}. A router within ±4 channels can make readings noisier.`
    : "The ESP-NOW channel appears once the receiver sends its HELLO line.";

  const rows = networks
    .slice()
    .sort((a, b) => (b.signal_dbm ?? -999) - (a.signal_dbm ?? -999))
    .map((network) => {
      const key = `${network.ssid ?? ""}|${String(network.bssid).toLowerCase()}`;
      const isMine = mine.has(key);
      const pct = network.signal_pct ?? 0;
      return `<tr class="${isMine ? "is-mine" : ""}" data-ssid="${escapeAttr(network.ssid ?? "")}" data-bssid="${escapeAttr(network.bssid)}">
        <td>${escapeHtml(network.ssid || "(hidden)")}</td>
        <td class="bssid">${escapeHtml(network.bssid)}</td>
        <td>${network.channel ?? "—"}</td>
        <td>${escapeHtml(network.band || "—")}</td>
        <td><span class="signal-bar"><i style="width:${pct}%"></i></span>${network.signal_dbm ?? "—"} dBm</td>
        <td>${escapeHtml(network.security || "—")}</td>
        <td><input type="checkbox" data-mine ${isMine ? "checked" : ""} aria-label="Mark as mine"></td>
      </tr>`;
    })
    .join("");
  $("wifi-rows").innerHTML = rows;
  $("wifi-empty").hidden = networks.length > 0;
  if (networks.length === 0) {
    $("wifi-empty").textContent = data.scanned_by
      ? `No wifi signal found — no networks returned by ${data.scanned_by}${data.approximate ? " (Windows reports approximate signal strength)" : ""}.`
      : "No scan yet.";
    $("wifi-empty").className = "muted small is-error";
  } else {
    $("wifi-empty").textContent = "";
    $("wifi-empty").className = "muted small";
  }

  $("wifi-alert-list").innerHTML = alerts
    .map(
      (alert) => `<li>
        <span class="alert-level">${escapeHtml(alert.level)}${alert.acknowledged ? " · acknowledged" : ""}</span>
        <span>${escapeHtml(alert.text)}</span>
        ${alert.acknowledged ? "" : `<button class="link-btn" type="button" data-ack="${escapeAttr(alert.id)}">Acknowledge</button>`}
      </li>`
    )
    .join("");
  $("wifi-alert-empty").hidden = alerts.length > 0;
}

function exportCsv() {
  const networks = latest?.networks || [];
  if (!networks.length) {
    deps.toast("Nothing to export yet — scan first.", "error");
    return;
  }
  const mine = new Set(latest.mine || []);
  const lines = ["ssid,bssid,channel,band,signal_dbm,security,mine"];
  for (const network of networks) {
    const key = `${network.ssid ?? ""}|${String(network.bssid).toLowerCase()}`;
    lines.push(
      [
        quote(network.ssid ?? ""),
        network.bssid,
        network.channel ?? "",
        quote(network.band ?? ""),
        network.signal_dbm ?? "",
        quote(network.security ?? ""),
        mine.has(key) ? "yes" : "no",
      ].join(",")
    );
  }
  const blob = new Blob([lines.join("\r\n")], { type: "text/csv" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = "airtrace_wifi_networks.csv";
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 2000);
}

function quote(value) {
  const text = String(value ?? "");
  return /[",\r\n]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
}

function escapeHtml(text) {
  return String(text ?? "").replace(/[&<>"]/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[char]);
}

function escapeAttr(text) {
  return String(text ?? "").replace(/&/g, "&amp;").replace(/"/g, "&quot;");
}
