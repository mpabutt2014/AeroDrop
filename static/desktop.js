/* AeroDrop v3.0 Desktop Client (Folder Drops, Clipboard/Screenshot Beam, Trusted Devices, Inline Thumbnails & Verified Auto-Updater) */

const state = {
  device: null,
  security: null,
  pairing: null,
  direct: null,
  clipboard: null,
  updateInfo: null,
  peers: [],
  phones: [],
  shared_files: [],
  transfers: [],
  pending_offers: [],
  text_drops: [],
  activeOfferId: null,
  activeOfferIp: null,
  pairMode: "wifi",
  ws: null,
  heartbeatTimer: null,
  stagingXhr: null,
  stagingCancelled: false,
};

const $ = (id) => document.getElementById(id);

function formatBytes(bytes) {
  if (!bytes || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  const i = Math.min(units.length - 1, Math.floor(Math.log(bytes) / Math.log(1024)));
  const val = bytes / Math.pow(1024, i);
  return `${val >= 10 || i === 0 ? val.toFixed(0) : val.toFixed(1)} ${units[i]}`;
}

function escapeHtml(str) {
  const div = document.createElement("div");
  div.textContent = str ?? "";
  return div.innerHTML;
}

function linkify(text) {
  return escapeHtml(text).replace(
    /(https?:\/\/[^\s<]+)/g,
    '<a href="$1" target="_blank" rel="noopener noreferrer">$1</a>'
  );
}

function showToast(msg) {
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = msg;
  $("toast-container").appendChild(el);
  setTimeout(() => el.remove(), 3400);
}

function playChime() {
  if (!state.device || !state.device.sound_enabled) return;
  try {
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    const now = ctx.currentTime;
    [587.33, 880.0].forEach((freq, idx) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(freq, now + idx * 0.11);
      gain.gain.setValueAtTime(0.0001, now + idx * 0.11);
      gain.gain.exponentialRampToValueAtTime(0.11, now + idx * 0.11 + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + idx * 0.11 + 0.35);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + idx * 0.11);
      osc.stop(now + idx * 0.11 + 0.38);
    });
  } catch (_) {}
}

function applyTheme(theme) {
  const t = theme === "light" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", t);
  $("theme-icon").innerHTML =
    t === "light"
      ? `<circle cx="12" cy="12" r="5"/><line x1="12" y1="1" x2="12" y2="3"/><line x1="12" y1="21" x2="12" y2="23"/><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/><line x1="1" y1="12" x2="3" y2="12"/><line x1="21" y1="12" x2="23" y2="12"/><line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/>`
      : `<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>`;
}

/* ---------- API & WebSocket Sync ---------- */

async function fetchState(refresh = false) {
  const res = await fetch(refresh ? "/api/state?refresh=true" : "/api/state");
  if (!res.ok) return;
  const data = await res.json();
  state.device = data.device;
  state.security = data.security;
  state.pairing = data.pairing;
  state.direct = data.direct;
  state.peers = data.peers || [];
  state.phones = data.phones || [];
  state.shared_files = data.shared_files || [];
  state.transfers = data.transfers || [];
  state.pending_offers = data.pending_offers || [];
  state.text_drops = data.text_drops || [];
  if (state.direct && state.direct.active) state.pairMode = "direct";
  applyTheme(state.device.theme);
  renderAll();
}

function connectWebSocket() {
  clearInterval(state.heartbeatTimer);
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${location.host}/ws/desktop`);
  state.ws = ws;

  ws.onopen = () => {
    $("ws-dot").classList.remove("offline");
    fetchState(true);
    state.heartbeatTimer = setInterval(() => {
      if (ws.readyState === WebSocket.OPEN) {
        try { ws.send("ping"); } catch (_) {}
      }
    }, 15000);
  };

  ws.onclose = () => {
    clearInterval(state.heartbeatTimer);
    $("ws-dot").classList.add("offline");
    setTimeout(connectWebSocket, 1800);
  };

  ws.onmessage = (evt) => {
    if (evt.data === "pong") return;
    let msg;
    try { msg = JSON.parse(evt.data); } catch (_) { return; }

    if (msg.type === "devices_updated" || msg.type === "state_refresh") {
      fetchState(false);
    } else if (msg.type === "shared_files") {
      state.shared_files = msg.files || [];
      renderSharedFiles();
    } else if (msg.type === "transfer_update") {
      upsertTransfer(msg.transfer);
      renderTransfers();
    } else if (msg.type === "incoming_offer") {
      state.pending_offers.push(msg.offer);
      playChime();
      renderOfferModal();
    } else if (msg.type === "offer_resolved") {
      state.pending_offers = state.pending_offers.filter((o) => o.id !== msg.offer_id);
      renderOfferModal();
    } else if (msg.type === "text_drop") {
      state.text_drops.unshift(msg.drop);
      state.text_drops = state.text_drops.slice(0, 30);
      if (msg.drop.direction === "in") {
        playChime();
        showToast(`Text received from ${msg.drop.sender_name}`);
      }
      renderTextDrops();
    } else if (msg.type === "clipboard_item") {
      state.clipboard = msg.item;
      renderClipboardBanner();
    }
  };
}

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") {
    fetchState(true);
    if (!state.ws || state.ws.readyState !== WebSocket.OPEN) connectWebSocket();
  }
});

function upsertTransfer(rec) {
  const idx = state.transfers.findIndex((t) => t.id === rec.id);
  const wasActive = idx >= 0 && state.transfers[idx].status === "active";
  if (idx >= 0) {
    state.transfers[idx] = rec;
  } else {
    state.transfers.unshift(rec);
    if (rec.direction === "in") {
      playChime();
      switchTab("transfers");
    }
  }
  if (wasActive && rec.status === "done" && rec.direction === "in") {
    showToast(`${rec.sha256_verified ? "E2E verified" : "Saved"} ${rec.filename} from ${rec.peer_name}`);
  }
}

/* ---------- Renderers ---------- */

function renderAll() {
  renderHeaderAndQR();
  renderDirectMode();
  renderConnectedPhones();
  renderRadar();
  renderSharedFiles();
  renderTransfers();
  renderTextDrops();
  renderOfferModal();
  renderTrustedDevicesInSettings();
}

function renderClipboardBanner() {
  const banner = $("clipboard-banner");
  const item = state.clipboard;
  if (!item) {
    banner.style.display = "none";
    return;
  }
  banner.style.display = "flex";
  const thumb = $("clip-thumb");
  if (item.kind === "image") {
    $("clip-title").textContent = "Screenshot Detected in Clipboard";
    $("clip-preview").textContent = `${item.name} · ${formatBytes(item.size)}`;
    thumb.src = `/api/clipboard/preview?t=${Date.now()}`;
    thumb.style.display = "block";
    $("btn-beam-clipboard").textContent = "Beam Screenshot";
  } else {
    $("clip-title").textContent = "Copied Text Detected";
    $("clip-preview").textContent = item.preview || item.text || "";
    thumb.style.display = "none";
    $("btn-beam-clipboard").textContent = "Beam Text";
  }
}

function setPairMode(mode) {
  state.pairMode = mode;
  $("mode-wifi-btn").classList.toggle("active", mode === "wifi");
  $("mode-direct-btn").classList.toggle("active", mode === "direct");
  $("view-wifi-mode").style.display = mode === "wifi" ? "block" : "none";
  $("view-direct-mode").style.display = mode === "direct" ? "block" : "none";
}

function renderHeaderAndQR() {
  if (!state.device || !state.pairing) return;
  $("device-name-label").textContent = state.device.name;
  $("radar-self-name").textContent = state.device.name;
  $("receiving-mode-select").value = state.device.receiving_mode || "everyone";

  const isOff = state.device.receiving_mode === "off";
  $("radar-sweep").classList.toggle("paused", isOff);
  if (state.direct && state.direct.active) {
    $("lan-ip-label").textContent = `Direct ${state.direct.ip}:${state.pairing.port}`;
    $("radar-self-status").textContent = `Direct SoftAP · ${state.direct.ssid}`;
  } else if (isOff) {
    $("lan-ip-label").textContent = `${state.pairing.ip}:${state.pairing.port}`;
    $("radar-self-status").textContent = "Receiving Paused";
  } else {
    $("lan-ip-label").textContent = `${state.pairing.ip}:${state.pairing.port}`;
    $("radar-self-status").textContent =
      state.device.receiving_mode === "paired_only" ? "Paired Phones Only" : "Ready on local Wi-Fi";
  }

  $("qr-container").innerHTML = state.pairing.qr_svg;
  $("pin-display").textContent = state.pairing.pin;
  $("url-display").textContent = state.pairing.manual_url;

  const adapters = state.pairing.adapters || [];
  if (adapters.length > 1) {
    $("adapter-row").style.display = "flex";
    const sel = $("adapter-select");
    sel.innerHTML = adapters
      .map(
        (a) =>
          `<option value="${escapeHtml(a.ip)}" ${a.ip === state.pairing.ip ? "selected" : ""}>${escapeHtml(a.name)} (${escapeHtml(a.ip)})</option>`
      )
      .join("");
  } else {
    $("adapter-row").style.display = "none";
  }

  const textSel = $("text-target-select");
  const prevVal = textSel.value;
  textSel.innerHTML =
    `<option value="">All Paired Phones (${state.phones.length})</option>` +
    state.peers
      .map((p) => `<option value="${escapeHtml(p.id)}">PC: ${escapeHtml(p.name)}</option>`)
      .join("");
  textSel.value = prevVal;

  setPairMode(state.pairMode);
}

function renderDirectMode() {
  const d = state.direct || { active: false };
  $("direct-idle-card").style.display = d.active ? "none" : "block";
  $("direct-active-card").style.display = d.active ? "block" : "none";
  $("direct-error").textContent = d.error || "";

  if (d.active) {
    $("direct-wifi-qr").innerHTML = d.wifi_qr_svg || "";
    $("direct-pair-qr").innerHTML = d.pair_qr_svg || "";
    $("direct-ssid-val").textContent = d.ssid || "";
    $("direct-pass-val").textContent = d.password || "";
    $("direct-pin-inline").textContent = state.pairing ? state.pairing.pin : "------";
  }
}

function renderConnectedPhones() {
  const sec = $("connected-phones-section");
  const list = $("connected-phones-list");
  if (!state.phones.length) {
    sec.style.display = "none";
    list.innerHTML = "";
    return;
  }
  sec.style.display = "block";
  list.innerHTML = state.phones
    .map(
      (p) => `
      <div class="connected-row">
        <div>
          <strong>${escapeHtml(p.name)}</strong>
          <small>${escapeHtml(p.ip)} · Session Active</small>
        </div>
        <button class="btn btn-danger btn-sm" data-revoke="${escapeHtml(p.id)}">Revoke</button>
      </div>`
    )
    .join("");

  list.querySelectorAll("[data-revoke]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await fetch(`/api/phones/${btn.dataset.revoke}/revoke`, { method: "POST" });
      showToast("Device session revoked");
    });
  });
}

function renderTrustedDevicesInSettings() {
  const box = $("settings-trusted-box");
  const list = $("settings-trusted-list");
  const trusted = (state.security && state.security.trusted_devices) || [];
  if (!trusted.length) {
    box.style.display = "none";
    list.innerHTML = "";
    return;
  }
  box.style.display = "block";
  list.innerHTML = trusted
    .map(
      (d) => `
      <div class="trusted-row">
        <span><strong>${escapeHtml(d.name)}</strong> (${escapeHtml(d.kind)})</span>
        <button class="btn btn-danger btn-sm" data-revoke-trusted="${escapeHtml(d.device_id)}">Revoke</button>
      </div>`
    )
    .join("");

  list.querySelectorAll("[data-revoke-trusted]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await fetch(`/api/trusted/${encodeURIComponent(btn.dataset.revokeTrusted)}`, { method: "DELETE" });
      showToast("Trusted device removed");
      fetchState(false);
    });
  });
}

function deviceIconSvg(kind) {
  if (kind === "pc") {
    return `<svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" stroke-width="2"><rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/></svg>`;
  }
  return `<svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" stroke-width="2"><rect x="5" y="2" width="14" height="20" rx="3"/><line x1="12" y1="18" x2="12.01" y2="18"/></svg>`;
}

function renderRadar() {
  const orbit = $("device-orbit");
  orbit.innerHTML = "";

  const allDevices = [
    ...state.peers.map((p) => ({ ...p, targetType: "pc" })),
    ...state.phones.map((p) => ({ ...p, targetType: "phone" })),
  ];

  $("radar-empty-hint").style.display = allDevices.length ? "none" : "block";
  if (!allDevices.length) return;

  const rect = orbit.getBoundingClientRect();
  const cx = rect.width / 2;
  const cy = rect.height / 2;
  const rx = Math.min(cx - 75, 195);
  const ry = Math.min(cy - 65, 155);

  allDevices.forEach((dev, idx) => {
    const angle = -Math.PI / 2 + (idx * 2 * Math.PI) / allDevices.length;
    const x = cx + Math.cos(angle) * rx;
    const y = cy + Math.sin(angle) * ry;

    const el = document.createElement("div");
    el.className = `device-bubble kind-${dev.targetType}`;
    el.style.left = `${x}px`;
    el.style.top = `${y}px`;
    el.title = `Click to send files to ${dev.name}, or drag & drop files/folders here`;

    el.innerHTML = `
      <div class="bubble-circle">${deviceIconSvg(dev.targetType)}</div>
      <div class="bubble-name">${escapeHtml(dev.name)}</div>
      <div class="bubble-meta">${dev.targetType === "pc" ? "Nearby PC" : "Paired Phone"} · ${escapeHtml(dev.ip)}</div>
    `;

    el.addEventListener("click", () => pickNativeFiles(dev.targetType, dev.id, dev.name));
    el.addEventListener("dragover", (e) => {
      e.preventDefault();
      e.stopPropagation();
      el.classList.add("drop-hover");
    });
    el.addEventListener("dragleave", () => el.classList.remove("drop-hover"));
    el.addEventListener("drop", async (e) => {
      e.preventDefault();
      e.stopPropagation();
      el.classList.remove("drop-hover");
      $("global-dropzone").classList.remove("drag-active");
      const items = await extractDroppedItems(e.dataTransfer);
      if (items.length) uploadDroppedEntries(items, dev.targetType, dev.id, dev.name);
    });

    orbit.appendChild(el);
  });
}

function renderSharedFiles() {
  const strip = $("shared-strip");
  const clearBtn = $("btn-clear-shared");
  const sub = $("shared-count-sub");

  if (!state.shared_files.length) {
    strip.innerHTML = "";
    clearBtn.style.display = "none";
    sub.textContent = "Drag files or folders here, pick below, or right-click in Explorer";
    return;
  }

  clearBtn.style.display = "inline-flex";
  sub.textContent = `${state.shared_files.length} item${state.shared_files.length === 1 ? "" : "s"} ready for paired phones`;

  strip.innerHTML = state.shared_files
    .map(
      (f) => `
      <div class="shared-chip">
        <span>${escapeHtml(f.name)}</span>
        <span class="shared-chip-size">${formatBytes(f.size)}</span>
        <button class="shared-chip-remove" data-remove="${escapeHtml(f.id)}" title="Remove">&times;</button>
      </div>`
    )
    .join("");

  strip.querySelectorAll("[data-remove]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await fetch(`/api/shared/${btn.dataset.remove}`, { method: "DELETE" });
    });
  });
}

function renderTransfers() {
  const list = $("transfers-list");
  const badge = $("transfers-badge");
  const activeCount = state.transfers.filter((t) => t.status === "active" || t.status === "pending").length;
  badge.style.display = activeCount > 0 ? "inline-block" : "none";
  badge.textContent = String(activeCount);

  if (!state.transfers.length) {
    list.innerHTML = `<div class="empty-state">No file transfers yet. Drop a file/folder or send from your phone!</div>`;
    return;
  }

  list.innerHTML = state.transfers
    .map((t) => {
      const dirArrow = t.direction === "in" ? "↓ From" : "↑ To";
      const speed = t.speed_bps > 0 ? ` · ${formatBytes(t.speed_bps)}/s` : "";
      const pct = t.status === "done" ? 100 : t.percent;
      const statusLabel =
        t.status === "done"
          ? "Done"
          : t.status === "active"
          ? `${pct}%`
          : t.status === "pending"
          ? "Waiting..."
          : t.status === "declined"
          ? "Declined"
          : "Error";

      let shaBadge = "";
      if (t.status === "done" && t.sha256_short) {
        shaBadge = t.sha256_verified
          ? `<span class="sha-pill" data-copy-sha="${escapeHtml(t.sha256)}" title="End-to-end SHA-256 verified! Click to copy">✓ E2E SHA-256 ${escapeHtml(t.sha256_short)}…</span>`
          : `<span class="sha-pill local-only" data-copy-sha="${escapeHtml(t.sha256)}" title="SHA-256 recorded locally. Click to copy">SHA-256 ${escapeHtml(t.sha256_short)}…</span>`;
      }

      const thumbHtml = t.has_thumb
        ? `<img class="transfer-thumb" src="/api/transfers/${encodeURIComponent(t.id)}/thumb" alt="" loading="lazy" />`
        : "";

      const actions =
        t.status === "done" && t.saved_path
          ? `<div class="transfer-actions">
               <button class="btn btn-ghost btn-sm" data-open-file="${escapeHtml(t.saved_path)}">Open</button>
               <button class="btn btn-ghost btn-sm" data-reveal-file="${escapeHtml(t.saved_path)}">Show in Folder</button>
             </div>`
          : "";

      return `
        <div class="transfer-card">
          <div class="transfer-top">
            <div class="transfer-row-flex">
              ${thumbHtml}
              <div>
                <div class="transfer-name">${escapeHtml(t.filename)}</div>
                <div class="transfer-meta">${dirArrow} ${escapeHtml(t.peer_name)} · ${formatBytes(t.size)}${speed}</div>
                ${shaBadge}
              </div>
            </div>
            <span class="transfer-status status-${t.status}">${statusLabel}</span>
          </div>
          ${
            t.status === "active" || t.status === "pending"
              ? `<div class="progress-track"><div class="progress-fill" style="width:${pct}%"></div></div>`
              : ""
          }
          ${t.error ? `<div class="transfer-meta" style="color:var(--danger);">${escapeHtml(t.error)}</div>` : ""}
          ${actions}
        </div>
      `;
    })
    .join("");

  list.querySelectorAll("[data-copy-sha]").forEach((el) => {
    el.addEventListener("click", async () => {
      await navigator.clipboard.writeText(el.dataset.copySha);
      showToast("Copied full SHA-256 checksum");
    });
  });

  list.querySelectorAll("[data-open-file]").forEach((btn) => {
    btn.addEventListener("click", () =>
      fetch("/api/open-file", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ file_path: btn.dataset.openFile }),
      })
    );
  });

  list.querySelectorAll("[data-reveal-file]").forEach((btn) => {
    btn.addEventListener("click", () =>
      fetch("/api/open-folder", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ file_path: btn.dataset.revealFile }),
      })
    );
  });
}

function renderTextDrops() {
  const list = $("text-list");
  const badge = $("text-badge");
  badge.style.display = state.text_drops.length ? "inline-block" : "none";
  badge.textContent = String(state.text_drops.length);

  if (!state.text_drops.length) {
    list.innerHTML = `<div class="empty-state">Beam links or text snippets instantly between PC and phone.</div>`;
    return;
  }

  list.innerHTML = state.text_drops
    .map(
      (d) => `
      <div class="text-card">
        <div class="text-card-header">
          <span>${d.direction === "in" ? "↓" : "↑"} ${escapeHtml(d.sender_name)}</span>
          <button class="btn btn-ghost btn-sm" data-copy-text="${escapeHtml(d.id)}">Copy</button>
        </div>
        <div class="text-card-body">${linkify(d.text)}</div>
      </div>`
    )
    .join("");

  list.querySelectorAll("[data-copy-text]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const item = state.text_drops.find((x) => x.id === btn.dataset.copyText);
      if (item) {
        await navigator.clipboard.writeText(item.text);
        showToast("Copied to clipboard");
      }
    });
  });
}

function renderOfferModal() {
  const modal = $("offer-modal");
  if (!state.pending_offers.length) {
    modal.style.display = "none";
    state.activeOfferId = null;
    state.activeOfferIp = null;
    return;
  }
  const offer = state.pending_offers[0];
  state.activeOfferId = offer.id;
  state.activeOfferIp = offer.sender_ip;
  $("offer-title").textContent = `${offer.sender_name} wants to share`;
  $("offer-subtitle").textContent = `${offer.files.length} file${offer.files.length === 1 ? "" : "s"} · ${formatBytes(offer.total_size)} (${offer.sender_ip})`;
  $("offer-files").innerHTML = offer.files
    .map(
      (f) =>
        `<div class="offer-file-row"><span>${escapeHtml(f.name)}</span><span style="color:var(--text-muted)">${formatBytes(f.size)}</span></div>`
    )
    .join("");
  $("btn-offer-trust").style.display =
    offer.sender_kind === "pc" && offer.sender_device_id ? "inline-flex" : "none";
  modal.style.display = "flex";
}

/* ---------- Recursive Folder Drag-and-Drop Helper ---------- */

async function readEntryRecursively(entry, prefix = "") {
  if (entry.isFile) {
    return await new Promise((resolve) => {
      entry.file(
        (file) => resolve([{ file, relPath: prefix ? `${prefix}/${file.name}` : file.name }]),
        () => resolve([])
      );
    });
  }
  if (entry.isDirectory) {
    const reader = entry.createReader();
    const out = [];
    const nextPrefix = prefix ? `${prefix}/${entry.name}` : entry.name;
    while (true) {
      const batch = await new Promise((resolve) => reader.readEntries(resolve, () => resolve([])));
      if (!batch.length) break;
      for (const child of batch) {
        const sub = await readEntryRecursively(child, nextPrefix);
        out.push(...sub);
      }
    }
    return out;
  }
  return [];
}

async function extractDroppedItems(dataTransfer) {
  const items = Array.from(dataTransfer.items || []);
  const results = [];
  if (items.length && typeof items[0].webkitGetAsEntry === "function") {
    for (const item of items) {
      const entry = item.webkitGetAsEntry();
      if (entry) {
        const found = await readEntryRecursively(entry, "");
        results.push(...found);
      }
    }
    if (results.length) return results;
  }
  return Array.from(dataTransfer.files || []).map((file) => ({ file, relPath: file.name }));
}

/* ---------- Actions ---------- */

function switchTab(tabName) {
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === tabName));
  document.querySelectorAll(".tab-pane").forEach((p) => p.classList.toggle("active", p.id === `pane-${tabName}`));
}

async function checkUpdates(silent = false) {
  const res = await fetch("/api/updates/check");
  if (!res.ok) return;
  const info = await res.json();
  state.updateInfo = info;
  const btn = $("btn-update-banner");
  if (info.update_available) {
    btn.textContent = `↑ Update v${info.latest_version}`;
    btn.style.display = "inline-flex";
    if (!silent) showToast(`AeroDrop v${info.latest_version} is available!`);
  } else {
    btn.style.display = "none";
    if (!silent) showToast(info.ok ? `You're up to date (v${info.current_version})` : "Could not check for updates");
  }
}

async function installUpdate() {
  if (!state.updateInfo || !state.updateInfo.update_available) return;
  showToast("Downloading & verifying SHA-256 update...");
  const res = await fetch("/api/updates/install", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      exe_url: state.updateInfo.exe_url,
      sums_url: state.updateInfo.sums_url,
    }),
  });
  const data = await res.json();
  if (data.ok) {
    showToast("Verified! Launching AeroDrop installer...");
  } else {
    showToast(data.error || "Update failed");
  }
}

async function runFirewallHelper() {
  showToast("Requesting Windows Firewall permission...");
  const res = await fetch("/api/firewall/setup", { method: "POST" });
  const data = await res.json();
  showToast(data.message || (data.ok ? "Firewall configured!" : "Firewall setup failed"));
}

async function pickNativeFiles(targetType = "phone", targetId = null, targetName = "") {
  const res = await fetch("/api/dialog/pick-files", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ target_type: targetType, target_id: targetId }),
  });
  if (!res.ok) { showToast("Could not share selected files"); return; }
  const data = await res.json();
  if (data.selected > 0) {
    if (targetType === "pc") {
      showToast(`Offering ${data.selected} file(s) to ${targetName}...`);
      switchTab("transfers");
    } else {
      showToast(`Shared ${data.selected} file(s) — ready on phone!`);
    }
  }
}

async function pickNativeFolderShare() {
  const res = await fetch("/api/dialog/pick-folder-share", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ target_type: "phone" }),
  });
  if (!res.ok) { showToast("Could not share folder"); return; }
  const data = await res.json();
  if (data.selected > 0) {
    showToast(`Packed folder as ${data.file.name} — ready on phone!`);
  }
}

async function uploadDroppedEntries(entries, targetType = "phone", targetId = null, targetName = "") {
  state.stagingCancelled = false;
  const bar = $("staging-bar");
  const fill = $("staging-fill");
  const label = $("staging-label");
  bar.style.display = "block";

  let sentCount = 0;
  for (let idx = 0; idx < entries.length; idx++) {
    if (state.stagingCancelled) break;
    const { file, relPath } = entries[idx];
    label.textContent = `Preparing ${relPath} (${idx + 1}/${entries.length}) — 0%`;
    fill.style.width = "0%";

    const ok = await new Promise((resolve) => {
      const xhr = new XMLHttpRequest();
      state.stagingXhr = xhr;
      xhr.open("POST", "/api/desktop/stage-upload");
      xhr.setRequestHeader("X-Filename", encodeURIComponent(file.name));
      xhr.setRequestHeader("X-Relative-Path", encodeURIComponent(relPath));
      xhr.setRequestHeader("X-Target-Type", targetType);
      xhr.setRequestHeader("X-Target-Id", targetId || "");

      xhr.upload.onprogress = (ev) => {
        if (ev.lengthComputable && ev.total > 0) {
          const pct = Math.min(99, Math.round((ev.loaded / ev.total) * 100));
          fill.style.width = `${pct}%`;
          label.textContent = `Preparing ${relPath} (${idx + 1}/${entries.length}) — ${pct}%`;
        }
      };
      xhr.onload = () => resolve(xhr.status >= 200 && xhr.status < 300);
      xhr.onerror = () => resolve(false);
      xhr.onabort = () => resolve(false);
      xhr.send(file);
    });
    state.stagingXhr = null;
    if (ok) sentCount++;
  }

  bar.style.display = "none";
  if (state.stagingCancelled) { showToast("Staging cancelled"); return; }
  if (sentCount > 0) {
    if (targetType === "pc") {
      showToast(`Offering ${sentCount} file(s) to ${targetName}...`);
      switchTab("transfers");
    } else {
      showToast(`Shared ${sentCount} file(s) for phone download!`);
    }
  }
}

/* ---------- Event Listeners ---------- */

document.querySelectorAll(".tab").forEach((tab) => {
  tab.addEventListener("click", () => switchTab(tab.dataset.tab));
});

$("mode-wifi-btn").addEventListener("click", () => setPairMode("wifi"));
$("mode-direct-btn").addEventListener("click", () => setPairMode("direct"));
$("btn-update-banner").addEventListener("click", installUpdate);
$("btn-check-updates").addEventListener("click", () => checkUpdates(false));

$("btn-beam-clipboard").addEventListener("click", async () => {
  const res = await fetch("/api/clipboard/beam", { method: "POST" });
  if (res.ok) {
    const data = await res.json();
    showToast(data.kind === "image" ? "Screenshot ready on paired phone!" : "Copied text beamed to phone!");
    state.clipboard = null;
    renderClipboardBanner();
  }
});

$("btn-dismiss-clipboard").addEventListener("click", () => {
  state.clipboard = null;
  renderClipboardBanner();
});

$("btn-start-direct").addEventListener("click", async () => {
  const btn = $("btn-start-direct");
  btn.disabled = true;
  btn.textContent = "Starting Wi-Fi Direct SoftAP...";
  $("direct-error").textContent = "";
  try {
    const res = await fetch("/api/direct/start", { method: "POST" });
    const data = await res.json();
    state.direct = data.direct;
    renderAll();
    showToast(data.ok ? `Direct Mode active: ${data.direct.ssid}` : "Could not start Direct Mode");
  } finally {
    btn.disabled = false;
    btn.textContent = "Start Direct Mode";
  }
});

$("btn-stop-direct").addEventListener("click", async () => {
  const res = await fetch("/api/direct/stop", { method: "POST" });
  const data = await res.json();
  state.direct = data.direct;
  renderAll();
  showToast("Direct Mode stopped");
});

$("receiving-mode-select").addEventListener("change", async (e) => {
  await fetch("/api/settings", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ receiving_mode: e.target.value }),
  });
  fetchState(false);
  showToast(`Receiving mode: ${e.target.options[e.target.selectedIndex].text}`);
});

$("btn-cancel-staging").addEventListener("click", () => {
  state.stagingCancelled = true;
  if (state.stagingXhr) state.stagingXhr.abort();
});

$("btn-theme").addEventListener("click", async () => {
  const next = document.documentElement.getAttribute("data-theme") === "light" ? "dark" : "light";
  applyTheme(next);
  await fetch("/api/settings", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ theme: next }),
  });
});

$("btn-open-folder").addEventListener("click", () =>
  fetch("/api/open-folder", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" })
);

$("btn-pick-files").addEventListener("click", () => pickNativeFiles("phone", null));
$("btn-pick-folder").addEventListener("click", pickNativeFolderShare);

$("btn-clear-shared").addEventListener("click", async () => {
  await fetch("/api/shared/clear", { method: "POST" });
  showToast("Cleared shared queue");
});

$("btn-regen-pin").addEventListener("click", async () => {
  const res = await fetch("/api/pin/regenerate", { method: "POST" });
  if (res.ok) {
    showToast("New PIN generated — previous sessions revoked");
    fetchState(false);
  }
});

$("btn-copy-url").addEventListener("click", async () => {
  if (state.pairing) {
    await navigator.clipboard.writeText(state.pairing.mobile_url);
    showToast("Copied direct pairing link");
  }
});

$("btn-firewall-quick").addEventListener("click", runFirewallHelper);
$("btn-firewall-settings").addEventListener("click", runFirewallHelper);

$("adapter-select").addEventListener("change", async (e) => {
  await fetch("/api/settings", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ preferred_ip: e.target.value }),
  });
  fetchState(true);
  showToast(`Switched QR code to ${e.target.value}`);
});

$("btn-send-text").addEventListener("click", async () => {
  const text = $("text-input").value.trim();
  if (!text) return;
  const peerId = $("text-target-select").value || null;
  const res = await fetch("/api/text/send", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text, peer_id: peerId }),
  });
  if (res.ok) {
    $("text-input").value = "";
    showToast(peerId ? "Text beamed to PC" : "Text beamed to paired phones");
  } else {
    showToast("Failed to send text");
  }
});

$("btn-offer-accept").addEventListener("click", async () => {
  if (!state.activeOfferId) return;
  await fetch(`/api/offers/${state.activeOfferId}/accept`, { method: "POST" });
  switchTab("transfers");
});

$("btn-offer-trust").addEventListener("click", async () => {
  if (!state.activeOfferId) return;
  await fetch(`/api/offers/${state.activeOfferId}/accept-trust`, { method: "POST" });
  showToast("Accepted & added PC to Trusted Devices");
  switchTab("transfers");
});

$("btn-offer-decline").addEventListener("click", async () => {
  if (!state.activeOfferId) return;
  await fetch(`/api/offers/${state.activeOfferId}/decline`, { method: "POST" });
});

$("btn-offer-block").addEventListener("click", async () => {
  if (!state.activeOfferIp) return;
  await fetch("/api/peers/block", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ip: state.activeOfferIp }),
  });
  showToast(`Blocked ${state.activeOfferIp}`);
});

$("btn-settings").addEventListener("click", () => {
  if (!state.device) return;
  $("setting-name").value = state.device.name;
  $("setting-save-dir").value = state.device.save_dir;
  $("setting-auto-phones").checked = state.device.auto_accept_phones;
  $("setting-auto-peers").checked = state.device.auto_accept_peers;
  $("setting-sound").checked = state.device.sound_enabled;
  $("setting-tray").checked = state.device.tray_enabled;
  $("setting-clipboard-sync").checked = state.device.clipboard_sync_enabled;
  renderTrustedDevicesInSettings();
  $("settings-modal").style.display = "flex";
});

const closeSettings = () => { $("settings-modal").style.display = "none"; };
$("btn-close-settings").addEventListener("click", closeSettings);
$("btn-cancel-settings").addEventListener("click", closeSettings);

$("btn-browse-folder").addEventListener("click", async () => {
  const res = await fetch("/api/dialog/pick-folder", { method: "POST" });
  if (res.ok) {
    const data = await res.json();
    if (data.path) $("setting-save-dir").value = data.path;
  }
});

$("btn-save-settings").addEventListener("click", async () => {
  await fetch("/api/settings", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      device_name: $("setting-name").value.trim(),
      save_dir: $("setting-save-dir").value.trim(),
      auto_accept_phones: $("setting-auto-phones").checked,
      auto_accept_peers: $("setting-auto-peers").checked,
      sound_enabled: $("setting-sound").checked,
      tray_enabled: $("setting-tray").checked,
      clipboard_sync_enabled: $("setting-clipboard-sync").checked,
    }),
  });
  closeSettings();
  fetchState(false);
  showToast("Settings saved");
});

const dz = $("global-dropzone");
let dragDepth = 0;
dz.addEventListener("dragenter", (e) => { e.preventDefault(); dragDepth++; dz.classList.add("drag-active"); });
dz.addEventListener("dragover", (e) => e.preventDefault());
dz.addEventListener("dragleave", () => { dragDepth = Math.max(0, dragDepth - 1); if (dragDepth === 0) dz.classList.remove("drag-active"); });
dz.addEventListener("drop", async (e) => {
  e.preventDefault();
  dragDepth = 0;
  dz.classList.remove("drag-active");
  const entries = await extractDroppedItems(e.dataTransfer);
  if (entries.length) uploadDroppedEntries(entries, "phone", null);
});

window.addEventListener("resize", () => renderRadar());
connectWebSocket();
setTimeout(() => checkUpdates(true), 4000);
