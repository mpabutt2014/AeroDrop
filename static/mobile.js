/* AeroDrop v3.0 Mobile Companion (Trusted 30-day Reconnect, Resumable Chunked Multi-GB Uploads, 3x Parallel Pool & E2E SHA-256) */

const mState = {
  token: "",
  clientId: null,
  deviceName: localStorage.getItem("aerodrop_phone_name") || "",
  deviceKind: "phone",
  autoAccept: true,
  pcName: "Windows PC",
  sharedFiles: [],
  textDrops: [],
  ws: null,
  heartbeatTimer: null,
};

const RESUMABLE_THRESHOLD = 6 * 1024 * 1024; // Files > 6 MB use resumable 2 MB chunks
const PARALLEL_WORKERS = 3;
const $ = (id) => document.getElementById(id);

function fmtBytes(bytes) {
  if (!bytes || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  const i = Math.min(units.length - 1, Math.floor(Math.log(bytes) / Math.log(1024)));
  const val = bytes / Math.pow(1024, i);
  return `${val >= 10 || i === 0 ? val.toFixed(0) : val.toFixed(1)} ${units[i]}`;
}

function escapeHtml(s) {
  const d = document.createElement("div");
  d.textContent = s ?? "";
  return d.innerHTML;
}

function linkify(s) {
  return escapeHtml(s).replace(
    /(https?:\/\/[^\s<]+)/g,
    '<a href="$1" target="_blank" rel="noopener noreferrer">$1</a>'
  );
}

let toastTimer = null;
function toast(msg) {
  const el = $("m-toast");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), 2800);
}

/* ---------- Pure-JS SHA-256 (works even over local HTTP!) ---------- */
function sha256Bytes(bytes) {
  const K = new Uint32Array([
    0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
    0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
    0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
    0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
    0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
    0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
    0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
    0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2
  ]);
  const H = new Uint32Array([
    0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19
  ]);
  const len = bytes.length;
  const bitLenHi = Math.floor((len * 8) / 0x100000000);
  const bitLenLo = (len * 8) >>> 0;
  const paddedLen = (len + 9 + 63) & ~63;
  const msg = new Uint8Array(paddedLen);
  msg.set(bytes);
  msg[len] = 0x80;
  const dv = new DataView(msg.buffer);
  dv.setUint32(paddedLen - 8, bitLenHi, false);
  dv.setUint32(paddedLen - 4, bitLenLo, false);

  const W = new Uint32Array(64);
  for (let off = 0; off < paddedLen; off += 64) {
    for (let i = 0; i < 16; i++) W[i] = dv.getUint32(off + i * 4, false);
    for (let i = 16; i < 64; i++) {
      const s0 = ((W[i-15] >>> 7) | (W[i-15] << 25)) ^ ((W[i-15] >>> 18) | (W[i-15] << 14)) ^ (W[i-15] >>> 3);
      const s1 = ((W[i-2] >>> 17) | (W[i-2] << 15)) ^ ((W[i-2] >>> 19) | (W[i-2] << 13)) ^ (W[i-2] >>> 10);
      W[i] = (W[i-16] + s0 + W[i-7] + s1) >>> 0;
    }
    let [a, b, c, d, e, f, g, h] = H;
    for (let i = 0; i < 64; i++) {
      const S1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7));
      const ch = (e & f) ^ ((~e) & g);
      const temp1 = (h + S1 + ch + K[i] + W[i]) >>> 0;
      const S0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10));
      const maj = (a & b) ^ (a & c) ^ (b & c);
      const temp2 = (S0 + maj) >>> 0;
      h = g; g = f; f = e; e = (d + temp1) >>> 0;
      d = c; c = b; b = a; a = (temp1 + temp2) >>> 0;
    }
    H[0] = (H[0] + a) >>> 0; H[1] = (H[1] + b) >>> 0; H[2] = (H[2] + c) >>> 0; H[3] = (H[3] + d) >>> 0;
    H[4] = (H[4] + e) >>> 0; H[5] = (H[5] + f) >>> 0; H[6] = (H[6] + g) >>> 0; H[7] = (H[7] + h) >>> 0;
  }
  return Array.from(H).map((x) => x.toString(16).padStart(8, "0")).join("");
}

async function computeE2eSha256(file) {
  if (file.size > 40 * 1024 * 1024) return null;
  try {
    const buf = await file.arrayBuffer();
    if (window.crypto && window.crypto.subtle) {
      const hashBuf = await window.crypto.subtle.digest("SHA-256", buf);
      return Array.from(new Uint8Array(hashBuf)).map((b) => b.toString(16).padStart(2, "0")).join("");
    }
    return sha256Bytes(new Uint8Array(buf));
  } catch (_) {
    return null;
  }
}

function showLockScreen(message = "") {
  sessionStorage.removeItem("aerodrop_token");
  mState.token = "";
  clearInterval(mState.heartbeatTimer);
  $("mobile-app").style.display = "none";
  $("pin-screen").style.display = "flex";
  $("pin-error").textContent = message;
}

function applyAuthPayload(data) {
  mState.token = data.token;
  mState.clientId = data.client_id;
  mState.pcName = data.pc_name;
  mState.deviceName = data.device_name;
  mState.deviceKind = data.kind || "phone";
  mState.autoAccept = data.auto_accept;
  mState.sharedFiles = data.shared_files || [];
  mState.textDrops = data.text_drops || [];
  sessionStorage.setItem("aerodrop_token", mState.token);
  if (data.trusted && data.trusted.device_id && data.trusted.secret) {
    localStorage.setItem("aerodrop_trusted_id", data.trusted.device_id);
    localStorage.setItem("aerodrop_trusted_secret", data.trusted.secret);
  }
  enterPairedApp();
}

/* ---------- Auth: PIN Exchange or Trusted 30-Day Reconnect ---------- */

async function exchangePinForToken(pin) {
  const cleanPin = (pin || "").replace(/\D/g, "");
  if (cleanPin.length !== 6) {
    $("pin-error").textContent = "Please enter the 6-digit PIN from your PC.";
    return;
  }
  $("pin-error").textContent = "";
  const remember = Boolean($("remember-device") && $("remember-device").checked);

  const res = await fetch("/api/mobile/auth", {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ pin: cleanPin, name: mState.deviceName, remember }),
  });

  if (!res.ok) {
    let detail = "Incorrect PIN. Check your Windows PC screen.";
    try {
      const err = await res.json();
      if (err.detail) detail = err.detail;
    } catch (_) {}
    $("pin-error").textContent = detail;
    return;
  }

  const data = await res.json();
  if (location.search.includes("pin=")) {
    history.replaceState(null, "", "/mobile");
  }
  applyAuthPayload(data);
}

async function tryTrustedReconnect() {
  const devId = localStorage.getItem("aerodrop_trusted_id");
  const secret = localStorage.getItem("aerodrop_trusted_secret");
  if (!devId || !secret) return false;
  const res = await fetch("/api/mobile/auth-trusted", {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ device_id: devId, secret }),
  });
  if (!res.ok) {
    localStorage.removeItem("aerodrop_trusted_id");
    localStorage.removeItem("aerodrop_trusted_secret");
    return false;
  }
  applyAuthPayload(await res.json());
  toast("Reconnected as Trusted Device ✓");
  return true;
}

async function resumeSession() {
  const headers = mState.token ? { Authorization: `Bearer ${mState.token}` } : {};
  const res = await fetch("/api/mobile/info", { credentials: "same-origin", headers });
  if (!res.ok) {
    return await tryTrustedReconnect();
  }
  const data = await res.json();
  mState.clientId = data.client_id;
  mState.pcName = data.pc_name;
  mState.deviceName = data.device_name;
  mState.deviceKind = data.kind || "phone";
  mState.autoAccept = data.auto_accept;
  mState.sharedFiles = data.shared_files || [];
  mState.textDrops = data.text_drops || [];
  enterPairedApp();
  return true;
}

function enterPairedApp() {
  $("pin-screen").style.display = "none";
  $("mobile-app").style.display = "block";
  $("pc-name-title").textContent = mState.pcName;
  $("my-device-name").textContent = mState.deviceName;
  renderShared();
  renderTextDrops();
  connectMobileWS();
}

function connectMobileWS() {
  clearInterval(mState.heartbeatTimer);
  if (mState.ws) {
    try { mState.ws.onclose = null; mState.ws.close(); } catch (_) {}
  }
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const qs = mState.token ? `?token=${encodeURIComponent(mState.token)}` : "";
  const ws = new WebSocket(`${proto}//${location.host}/ws/mobile${qs}`);
  mState.ws = ws;

  ws.onopen = () => {
    $("m-status-dot").classList.remove("offline");
    $("m-status-text").textContent = "Verified session · Local Wi-Fi";
    mState.heartbeatTimer = setInterval(() => {
      if (ws.readyState === WebSocket.OPEN) {
        try { ws.send(JSON.stringify({ type: "ping" })); } catch (_) {}
      }
    }, 15000);
  };

  ws.onclose = (ev) => {
    clearInterval(mState.heartbeatTimer);
    $("m-status-dot").classList.add("offline");
    if (ev.code === 4001) {
      showLockScreen("PIN was changed on PC. Enter the new PIN or rescan QR.");
      return;
    }
    if (ev.code === 4002) {
      localStorage.removeItem("aerodrop_trusted_id");
      localStorage.removeItem("aerodrop_trusted_secret");
      showLockScreen("Disconnected by Windows PC. Rescan QR to pair again.");
      return;
    }
    $("m-status-text").textContent = "Reconnecting...";
    setTimeout(() => {
      if ($("mobile-app").style.display !== "none") connectMobileWS();
    }, 1800);
  };

  ws.onmessage = (evt) => {
    let msg;
    try { msg = JSON.parse(evt.data); } catch (_) { return; }

    if (msg.type === "welcome") {
      mState.clientId = msg.client_id;
      refreshSharedFiles();
    } else if (msg.type === "shared_files_changed") {
      refreshSharedFiles();
      toast("New file ready from Windows PC!");
    } else if (msg.type === "text_drop") {
      mState.textDrops.unshift(msg.drop);
      mState.textDrops = mState.textDrops.slice(0, 20);
      renderTextDrops();
      if (msg.drop.direction === "out") {
        toast(`Text received from ${mState.pcName}`);
      }
    }
  };
}

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && $("mobile-app").style.display !== "none") {
    refreshSharedFiles();
    if (!mState.ws || mState.ws.readyState !== WebSocket.OPEN) connectMobileWS();
  }
});

async function refreshSharedFiles() {
  const headers = mState.token ? { Authorization: `Bearer ${mState.token}` } : {};
  const res = await fetch("/api/mobile/shared", { credentials: "same-origin", headers });
  if (res.status === 401) {
    const ok = await tryTrustedReconnect();
    if (!ok) showLockScreen("Session expired. Please pair again.");
    return;
  }
  if (res.ok) {
    const data = await res.json();
    mState.sharedFiles = data.files || [];
    renderShared();
  }
}

/* ---------- Rendering ---------- */

function renderShared() {
  const list = $("pc-shared-list");
  const dlAll = $("btn-download-all");

  if (mState.sharedFiles.length >= 2) {
    dlAll.href = "/api/mobile/download-all";
    dlAll.style.display = "inline-block";
  } else {
    dlAll.style.display = "none";
  }

  if (!mState.sharedFiles.length) {
    list.innerHTML = `<div class="empty">Files you drop on your Windows PC will appear here instantly.</div>`;
    return;
  }

  list.innerHTML = mState.sharedFiles
    .map((f) => {
      const dlUrl = `/api/mobile/download/${encodeURIComponent(f.id)}`;
      const thumb = f.is_image
        ? `<img class="file-thumb" src="${dlUrl}?inline=true" alt="" />`
        : `<div class="file-thumb">${escapeHtml((f.name.split(".").pop() || "FILE").slice(0, 4).toUpperCase())}</div>`;
      return `
        <div class="file-row">
          ${thumb}
          <div class="file-info">
            <div class="file-name">${escapeHtml(f.name)}</div>
            <div class="file-size">${fmtBytes(f.size)}</div>
          </div>
          <a class="btn-dl" href="${dlUrl}" download="${escapeHtml(f.name)}">Save</a>
        </div>
      `;
    })
    .join("");
}

function renderTextDrops() {
  const list = $("m-text-list");
  if (!mState.textDrops.length) {
    list.innerHTML = "";
    return;
  }
  list.innerHTML = mState.textDrops
    .map(
      (d) => `
      <div class="m-text-item">
        <div class="m-text-top">
          <span>${escapeHtml(d.sender_name)}</span>
          <button class="m-copy-btn" data-copy="${escapeHtml(d.id)}">Copy</button>
        </div>
        <div class="m-text-body">${linkify(d.text)}</div>
      </div>`
    )
    .join("");

  list.querySelectorAll("[data-copy]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const item = mState.textDrops.find((x) => x.id === btn.dataset.copy);
      if (!item) return;
      try {
        await navigator.clipboard.writeText(item.text);
        toast("Copied to clipboard");
      } catch (_) {
        const ta = document.createElement("textarea");
        ta.value = item.text;
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        ta.remove();
        toast("Copied!");
      }
    });
  });
}

/* ---------- Resumable Chunked Upload (Files > 6 MB) & Fast Single-Shot Upload ---------- */

async function uploadResumableFile(file, statusEl, fillEl, offerId, uploadToken) {
  const authHeaders = mState.token ? { Authorization: `Bearer ${mState.token}` } : {};
  const initHeaders = { "Content-Type": "application/json", ...authHeaders };
  if (offerId) {
    initHeaders["X-Offer-Id"] = offerId;
    initHeaders["X-Transfer-Token"] = uploadToken;
  }

  statusEl.textContent = "Starting resumable...";
  const initRes = await fetch("/api/mobile/upload/init", {
    method: "POST",
    credentials: "same-origin",
    headers: initHeaders,
    body: JSON.stringify({
      filename: file.name,
      size: file.size,
      sender_name: mState.deviceName,
    }),
  });
  if (!initRes.ok) {
    statusEl.textContent = initRes.status === 507 ? "Disk Full" : "Init Failed";
    statusEl.classList.add("err");
    return false;
  }

  const { upload_id, chunk_size } = await initRes.json();
  let offset = 0;
  const started = performance.now();

  while (offset < file.size) {
    const end = Math.min(file.size, offset + chunk_size);
    const slice = file.slice(offset, end);
    let sent = false;

    for (let attempt = 0; attempt < 5; attempt++) {
      try {
        const patchRes = await fetch(`/api/mobile/upload/${encodeURIComponent(upload_id)}`, {
          method: "PATCH",
          credentials: "same-origin",
          headers: { ...authHeaders, "Upload-Offset": String(offset) },
          body: slice,
        });
        if (patchRes.ok) {
          offset = end;
          const pct = Math.min(99, Math.round((offset / file.size) * 100));
          const sec = Math.max(0.05, (performance.now() - started) / 1000);
          statusEl.textContent = `${pct}% · ${fmtBytes(offset / sec)}/s`;
          fillEl.style.width = `${pct}%`;
          sent = true;
          break;
        }
        if (patchRes.status === 409) {
          // Query server offset and resync
          const headRes = await fetch(`/api/mobile/upload/${encodeURIComponent(upload_id)}`, {
            method: "HEAD",
            credentials: "same-origin",
            headers: authHeaders,
          });
          if (headRes.ok) {
            offset = Number(headRes.headers.get("Upload-Offset") || 0);
            sent = true;
            break;
          }
        }
      } catch (_) {
        statusEl.textContent = `Reconnecting (${attempt + 1}/5)...`;
        await new Promise((r) => setTimeout(r, 1200 * (attempt + 1)));
        try {
          const headRes = await fetch(`/api/mobile/upload/${encodeURIComponent(upload_id)}`, {
            method: "HEAD",
            credentials: "same-origin",
            headers: authHeaders,
          });
          if (headRes.ok) {
            offset = Number(headRes.headers.get("Upload-Offset") || offset);
          }
        } catch (_) {}
      }
    }

    if (!sent) {
      statusEl.textContent = "Interrupted";
      statusEl.classList.add("err");
      return false;
    }
  }

  statusEl.textContent = "Finalizing...";
  const compRes = await fetch(`/api/mobile/upload/${encodeURIComponent(upload_id)}/complete`, {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", ...authHeaders },
    body: JSON.stringify({}),
  });
  if (compRes.ok) {
    statusEl.textContent = "Resumable ✓";
    statusEl.classList.add("done");
    fillEl.style.width = "100%";
    return true;
  }
  statusEl.textContent = "Verify Failed";
  statusEl.classList.add("err");
  return false;
}

async function uploadSingleFile(file, statusEl, fillEl, offerId, uploadToken) {
  statusEl.textContent = "Hashing...";
  const fileSha = await computeE2eSha256(file);
  statusEl.textContent = "0%";

  return await new Promise((resolve) => {
    const xhr = new XMLHttpRequest();
    const started = performance.now();

    xhr.open("POST", "/api/mobile/upload");
    xhr.withCredentials = true;
    if (mState.token) xhr.setRequestHeader("Authorization", `Bearer ${mState.token}`);
    xhr.setRequestHeader("X-Filename", encodeURIComponent(file.name));
    xhr.setRequestHeader("X-File-Size", String(file.size));
    xhr.setRequestHeader("X-Client-Name", encodeURIComponent(mState.deviceName));
    if (fileSha) xhr.setRequestHeader("X-Content-SHA256", fileSha);
    if (offerId) {
      xhr.setRequestHeader("X-Offer-Id", offerId);
      xhr.setRequestHeader("X-Transfer-Token", uploadToken);
    }

    xhr.upload.onprogress = (ev) => {
      if (ev.lengthComputable && ev.total > 0) {
        const pct = Math.min(99, Math.round((ev.loaded / ev.total) * 100));
        const sec = Math.max(0.05, (performance.now() - started) / 1000);
        statusEl.textContent = `${pct}% · ${fmtBytes(ev.loaded / sec)}/s`;
        fillEl.style.width = `${pct}%`;
      }
    };

    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        statusEl.textContent = fileSha ? "E2E Verified ✓" : "Sent ✓";
        statusEl.classList.add("done");
        fillEl.style.width = "100%";
        resolve(true);
      } else {
        statusEl.textContent = xhr.status === 401 ? "Session Expired" : xhr.status === 507 ? "Disk Full" : "Failed";
        statusEl.classList.add("err");
        resolve(false);
      }
    };

    xhr.onerror = () => {
      statusEl.textContent = "Network Error";
      statusEl.classList.add("err");
      resolve(false);
    };

    xhr.send(file);
  });
}

async function sendFilesToPC(files) {
  if (!files.length) return;

  const headers = mState.token ? { Authorization: `Bearer ${mState.token}` } : {};
  const infoRes = await fetch("/api/mobile/info", { credentials: "same-origin", headers });
  if (infoRes.status === 401) {
    showLockScreen("Session expired. Please pair again.");
    return;
  }
  if (infoRes.ok) {
    const info = await infoRes.json();
    mState.autoAccept = info.auto_accept;
  }

  let offerId = "";
  let uploadToken = "";

  if (!mState.autoAccept) {
    toast("Waiting for Windows PC to accept...");
    const offerRes = await fetch("/api/mobile/offer", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", ...headers },
      body: JSON.stringify({
        sender_name: mState.deviceName,
        files: files.map((f) => ({ name: f.name, size: f.size })),
      }),
    });
    const offerData = await offerRes.json();
    if (!offerData.accepted) {
      toast(offerData.reason || "Transfer declined");
      return;
    }
    offerId = offerData.offer_id;
    uploadToken = offerData.upload_token;
  }

  const queue = $("upload-queue");
  const jobs = files.map((file) => {
    const item = document.createElement("div");
    item.className = "q-item";
    item.innerHTML = `
      <div class="q-top">
        <span class="q-name">${escapeHtml(file.name)}</span>
        <span class="q-status">Queued</span>
      </div>
      <div class="q-bar"><div class="q-fill" style="width:0%"></div></div>
    `;
    queue.prepend(item);
    return {
      file,
      statusEl: item.querySelector(".q-status"),
      fillEl: item.querySelector(".q-fill"),
    };
  });

  // 3-worker parallel upload pool for 3x faster camera rolls!
  let cursor = 0;
  let okCount = 0;
  const concurrency = Math.min(PARALLEL_WORKERS, jobs.length);

  async function worker() {
    while (cursor < jobs.length) {
      const job = jobs[cursor++];
      const ok =
        job.file.size > RESUMABLE_THRESHOLD
          ? await uploadResumableFile(job.file, job.statusEl, job.fillEl, offerId, uploadToken)
          : await uploadSingleFile(job.file, job.statusEl, job.fillEl, offerId, uploadToken);
      if (ok) okCount++;
    }
  }

  await Promise.all(Array.from({ length: concurrency }, () => worker()));
  toast(`Sent ${okCount}/${files.length} file${files.length === 1 ? "" : "s"} to ${mState.pcName}!`);
}

/* ---------- Events ---------- */

$("btn-pair").addEventListener("click", () => exchangePinForToken($("pin-input").value));
$("pin-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter") exchangePinForToken($("pin-input").value);
});

$("btn-choose-files").addEventListener("click", () => $("mobile-file-input").click());
$("mobile-file-input").addEventListener("change", (e) => {
  const files = Array.from(e.target.files || []);
  e.target.value = "";
  sendFilesToPC(files);
});

$("btn-edit-name").addEventListener("click", () => {
  const next = prompt("Device name shown on Windows PC:", mState.deviceName);
  if (next && next.trim()) {
    mState.deviceName = next.trim().slice(0, 40);
    localStorage.setItem("aerodrop_phone_name", mState.deviceName);
    $("my-device-name").textContent = mState.deviceName;
    if (mState.ws && mState.ws.readyState === WebSocket.OPEN) {
      mState.ws.send(JSON.stringify({ type: "rename", name: mState.deviceName }));
    }
  }
});

$("btn-m-send-text").addEventListener("click", async () => {
  const text = $("m-text-input").value.trim();
  if (!text) return;
  const headers = mState.token ? { Authorization: `Bearer ${mState.token}` } : {};
  const res = await fetch("/api/mobile/text", {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", ...headers },
    body: JSON.stringify({ text, sender_name: mState.deviceName }),
  });
  if (res.ok) {
    $("m-text-input").value = "";
    toast("Sent to PC!");
  } else {
    toast("Failed to send");
  }
});

(async function init() {
  const params = new URLSearchParams(location.search);
  const urlPin = params.get("pin");
  const savedToken = sessionStorage.getItem("aerodrop_token");
  if (savedToken) mState.token = savedToken;

  if (urlPin) {
    $("pin-input").value = urlPin;
    await exchangePinForToken(urlPin);
    return;
  }
  await resumeSession();
})();
