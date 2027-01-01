/* AeroDrop Hardened Mobile Companion (Ephemeral Token Auth + Streaming Uploads) */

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
};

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

function showLockScreen(message = "") {
  sessionStorage.removeItem("aerodrop_token");
  mState.token = "";
  $("mobile-app").style.display = "none";
  $("pin-screen").style.display = "flex";
  $("pin-error").textContent = message;
}

/* ---------- Secure PIN -> Token Exchange ---------- */

async function exchangePinForToken(pin) {
  const cleanPin = (pin || "").replace(/\D/g, "");
  if (cleanPin.length !== 6) {
    $("pin-error").textContent = "Please enter the 6-digit PIN from your PC.";
    return;
  }
  $("pin-error").textContent = "";

  const res = await fetch("/api/mobile/auth", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ pin: cleanPin, name: mState.deviceName }),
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
  mState.token = data.token;
  mState.clientId = data.client_id;
  mState.pcName = data.pc_name;
  mState.deviceName = data.device_name;
  mState.deviceKind = data.kind || "phone";
  mState.autoAccept = data.auto_accept;
  mState.sharedFiles = data.shared_files || [];
  mState.textDrops = data.text_drops || [];

  sessionStorage.setItem("aerodrop_token", mState.token);
  if (location.search.includes("pin=")) {
    history.replaceState(null, "", "/mobile");
  }

  enterPairedApp();
}

async function resumeWithToken(token) {
  const res = await fetch("/api/mobile/info", {
    headers: { Authorization: `Bearer ${token}` },
  });
  if (!res.ok) {
    showLockScreen("");
    return false;
  }
  const data = await res.json();
  mState.token = token;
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
  if (mState.ws) {
    try { mState.ws.close(); } catch (_) {}
  }
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const url = `${proto}//${location.host}/ws/mobile?token=${encodeURIComponent(mState.token)}`;
  const ws = new WebSocket(url);
  mState.ws = ws;

  ws.onopen = () => {
    $("m-status-dot").classList.remove("offline");
    $("m-status-text").textContent = "Verified session · Local Wi-Fi";
  };

  ws.onclose = (ev) => {
    $("m-status-dot").classList.add("offline");
    if (ev.code === 4001) {
      showLockScreen("PIN was changed on PC. Enter the new PIN or rescan QR.");
      return;
    }
    if (ev.code === 4002) {
      showLockScreen("Disconnected by Windows PC. Rescan QR to pair again.");
      return;
    }
    $("m-status-text").textContent = "Reconnecting...";
    setTimeout(() => {
      if (mState.token) connectMobileWS();
    }, 2000);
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

async function refreshSharedFiles() {
  const res = await fetch("/api/mobile/shared", {
    headers: { Authorization: `Bearer ${mState.token}` },
  });
  if (res.status === 401) {
    showLockScreen("Session expired. Please pair again.");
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
    dlAll.href = `/api/mobile/download-all?token=${encodeURIComponent(mState.token)}`;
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
      const dlUrl = `/api/mobile/download/${encodeURIComponent(f.id)}?token=${encodeURIComponent(mState.token)}`;
      const thumb = f.is_image
        ? `<img class="file-thumb" src="${dlUrl}&inline=true" alt="" />`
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

/* ---------- Streaming File Uploads ---------- */

async function sendFilesToPC(files) {
  if (!files.length) return;

  const infoRes = await fetch("/api/mobile/info", {
    headers: { Authorization: `Bearer ${mState.token}` },
  });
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
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${mState.token}`,
      },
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

  for (const file of files) {
    const item = document.createElement("div");
    item.className = "q-item";
    item.innerHTML = `
      <div class="q-top">
        <span class="q-name">${escapeHtml(file.name)}</span>
        <span class="q-status">0%</span>
      </div>
      <div class="q-bar"><div class="q-fill" style="width:0%"></div></div>
    `;
    queue.prepend(item);

    const statusEl = item.querySelector(".q-status");
    const fillEl = item.querySelector(".q-fill");

    await new Promise((resolve) => {
      const xhr = new XMLHttpRequest();
      const started = performance.now();

      xhr.open("POST", "/api/mobile/upload");
      xhr.setRequestHeader("Authorization", `Bearer ${mState.token}`);
      xhr.setRequestHeader("X-Filename", encodeURIComponent(file.name));
      xhr.setRequestHeader("X-File-Size", String(file.size));
      xhr.setRequestHeader("X-Client-Name", encodeURIComponent(mState.deviceName));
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
          statusEl.textContent = "Verified ✓";
          statusEl.classList.add("done");
          fillEl.style.width = "100%";
        } else {
          statusEl.textContent = xhr.status === 401 ? "Session Expired" : "Failed";
          statusEl.classList.add("err");
        }
        resolve();
      };

      xhr.onerror = () => {
        statusEl.textContent = "Network Error";
        statusEl.classList.add("err");
        resolve();
      };

      xhr.send(file);
    });
  }

  toast(`Sent ${files.length} file${files.length === 1 ? "" : "s"} to ${mState.pcName}!`);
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
  const res = await fetch("/api/mobile/text", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${mState.token}`,
    },
    body: JSON.stringify({ text, sender_name: mState.deviceName }),
  });
  if (res.ok) {
    $("m-text-input").value = "";
    toast("Sent to PC!");
  } else {
    toast("Failed to send");
  }
});

// Auto-pair from QR query param or resume existing session token
(async function init() {
  const params = new URLSearchParams(location.search);
  const urlPin = params.get("pin");
  const savedToken = sessionStorage.getItem("aerodrop_token");

  if (urlPin) {
    $("pin-input").value = urlPin;
    await exchangePinForToken(urlPin);
    return;
  }
  if (savedToken) {
    await resumeWithToken(savedToken);
  }
})();
