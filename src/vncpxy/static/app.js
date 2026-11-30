/**
 * vncpxy Workbench Frontend:
 * - HTML5 Drag-and-Drop capture + hover overlay + 64 KiB chunked streaming (Channel 0x0002)
 * - Real-time OP_ACK (0x05) progress bars & bidirectional OP_ABORT (0x04) cancellation
 * - Multi-MIME Clipboard Sync (Channel 0x0001: text/plain, text/html, image/png, text/uri-list)
 * - VNCPluginManager with Channel 0x0020 Echo/Telemetry companion plugin
 */
(function () {
  "use strict";

  const CHANNEL_CLIPBOARD = 0x0001;
  const CHANNEL_FILE_TRANSFER = 0x0002;
  const CHANNEL_ECHO_DEMO = 0x0020;

  const OP_INIT = 0x01;
  const OP_DATA_CHUNK = 0x02;
  const OP_EOF = 0x03;
  const OP_ABORT = 0x04;
  const OP_ACK = 0x05;

  const CHUNK_SIZE = 64 * 1024; // 64 KiB slices

  const activeTransfers = Object.create(null);
  let nextStreamId = 100;

  // DOM elements
  const canvas = document.getElementById("noVNC_canvas");
  const container = document.getElementById("noVNC_container");
  const dropOverlay = document.getElementById("drop-overlay");
  const connStatus = document.getElementById("conn-status");
  const desktopNameEl = document.getElementById("desktop-name");
  const transfersList = document.getElementById("active-transfers-list");
  const errorBanner = document.getElementById("error-banner");
  const errorBannerText = document.getElementById("error-banner-text");
  const clipMimeBadge = document.getElementById("clip-mime-badge");
  const clipInspector = document.getElementById("clipboard-inspector");
  const pluginInspector = document.getElementById("plugin-inspector");
  const stagedCountBadge = document.getElementById("staged-count-badge");
  const stagedFilesList = document.getElementById("staged-files-list");
  const protocolLog = document.getElementById("protocol-log");

  function buildWebSocketUrl() {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const baseUrl = new URL("./websockify", window.location.href);
    baseUrl.protocol = proto;
    const pageParams = new URLSearchParams(window.location.search);
    const tok = pageParams.get("token");
    if (tok) {
      baseUrl.searchParams.set("token", tok);
    }
    return baseUrl.toString();
  }

  function buildApiUrl(relPath) {
    const url = new URL(relPath, window.location.href);
    const pageParams = new URLSearchParams(window.location.search);
    const tok = pageParams.get("token");
    if (tok) {
      url.searchParams.set("token", tok);
    }
    return url.toString();
  }

  function logProtocolFrame(direction, channelId, opcode, streamId, detail) {
    const row = document.createElement("div");
    row.className = "log-entry";
    const dirSpan = document.createElement("span");
    dirSpan.className =
      direction === "TX" ? "log-tx" : direction === "ERR" ? "log-err" : "log-rx";
    dirSpan.textContent = `[${direction}]`;
    const bodySpan = document.createElement("span");
    const chHex = "0x" + channelId.toString(16).padStart(4, "0").toUpperCase();
    const opHex = "0x" + opcode.toString(16).padStart(2, "0").toUpperCase();
    bodySpan.textContent = `ch=${chHex} op=${opHex} stream=${streamId} ${detail || ""}`;
    row.appendChild(dirSpan);
    row.appendChild(bodySpan);
    protocolLog.prepend(row);
    while (protocolLog.children.length > 60) {
      protocolLog.removeChild(protocolLog.lastChild);
    }
  }

  function showNotification(message) {
    errorBannerText.textContent = message;
    errorBanner.classList.remove("hidden");
  }

  document.getElementById("error-banner-close").addEventListener("click", () => {
    errorBanner.classList.add("hidden");
  });

  // Initialize RFB client & Plugin Manager
  const connDot = document.getElementById("conn-dot");
  let initialResizeDone = false;

  async function fitRemoteToBrowserWindow() {
    const w = window.innerWidth || 1280;
    const h = window.innerHeight || 800;
    try {
      await fetch(buildApiUrl("./api/resize"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ width: w, height: h }),
      });
    } catch (_e) {}
  }

  const rfb = new window.NoVncRfbClient(canvas, buildWebSocketUrl(), {
    onStatus(state, label) {
      connStatus.textContent = label;
      connStatus.className = `status-pill status-${state}`;
      if (connDot) {
        connDot.className = `conn-dot dot-${state}`;
      }
      if (rfb.desktopName) {
        desktopNameEl.textContent = `${rfb.width}×${rfb.height} (${rfb.desktopName})`;
      }
      if (state === "connected" && !initialResizeDone) {
        initialResizeDone = true;
        fitRemoteToBrowserWindow();
      }
    },
    onExtensionFrame(ext) {
      handleIncomingExtensionFrame(ext);
    },
  });

  const pluginManager = new window.VNCPluginManager(rfb);
  window.rfb = rfb;
  window.pluginManager = pluginManager;
  window.activeTransfers = activeTransfers;

  // Register Companion Demo Plugin on Channel 0x0020
  const echoCompanionPlugin = {
    onInit() {
      pluginInspector.textContent =
        "Plugin 0x0020 (echo-telemetry) initialized and listening.";
    },
    onMessage(opcode, payload, streamId) {
      let decoded;
      if (opcode === OP_INIT) {
        decoded = new TextDecoder().decode(payload);
      } else {
        decoded = `Binary (${payload.byteLength} B): ` + new TextDecoder().decode(payload);
      }
      pluginInspector.textContent = `[Stream ${streamId}, Op 0x0${opcode}] ${decoded}`;
    },
  };
  pluginManager.registerPlugin(CHANNEL_ECHO_DEMO, echoCompanionPlugin);

  function sendCustomRfbMessage(channelId, opcode, streamId, payloadBytes) {
    const packet = window.packExtensionFrame(
      channelId,
      opcode,
      streamId,
      payloadBytes
    );
    logProtocolFrame(
      "TX",
      channelId,
      opcode,
      streamId,
      `(${packet.byteLength - 12} B)`
    );
    rfb._sock.send(packet);
  }
  window.sendCustomRfbMessage = sendCustomRfbMessage;

  function encodeFileInitPayload(filename, totalSize, mimeType) {
    const enc = new TextEncoder();
    const nameBytes = enc.encode(filename);
    const mimeBytes = enc.encode(mimeType || "application/octet-stream");
    const buf = new ArrayBuffer(2 + nameBytes.byteLength + 8 + 2 + mimeBytes.byteLength);
    const view = new DataView(buf);
    let offset = 0;
    view.setUint16(offset, nameBytes.byteLength, false);
    offset += 2;
    new Uint8Array(buf, offset, nameBytes.byteLength).set(nameBytes);
    offset += nameBytes.byteLength;
    view.setBigUint64(offset, BigInt(totalSize), false);
    offset += 8;
    view.setUint16(offset, mimeBytes.byteLength, false);
    offset += 2;
    new Uint8Array(buf, offset, mimeBytes.byteLength).set(mimeBytes);
    return new Uint8Array(buf);
  }

  function createProgressModal(streamId, filename, totalSize) {
    const item = document.createElement("div");
    item.className = "transfer-item";
    item.id = `transfer-item-${streamId}`;

    const top = document.createElement("div");
    top.className = "transfer-top";

    const title = document.createElement("span");
    title.innerHTML = `<strong>#${streamId}</strong> ${filename} <span class="muted">(${totalSize} B)</span>`;

    const actions = document.createElement("div");
    const statusLabel = document.createElement("span");
    statusLabel.id = `transfer-status-${streamId}`;
    statusLabel.className = "badge";
    statusLabel.textContent = "Streaming…";

    const cancelBtn = document.createElement("button");
    cancelBtn.id = `transfer-cancel-${streamId}`;
    cancelBtn.className = "btn btn-danger btn-sm";
    cancelBtn.type = "button";
    cancelBtn.textContent = "Cancel";
    cancelBtn.addEventListener("click", () => cancelFileTransfer(streamId));

    actions.appendChild(statusLabel);
    actions.appendChild( document.createTextNode(" ") );
    actions.appendChild(cancelBtn);
    top.appendChild(title);
    top.appendChild(actions);

    const track = document.createElement("div");
    track.className = "progress-track";
    const bar = document.createElement("div");
    bar.id = `transfer-progress-${streamId}`;
    bar.className = "progress-bar";
    bar.style.width = "0%";
    bar.textContent = "0%";
    track.appendChild(bar);

    item.appendChild(top);
    item.appendChild(track);
    transfersList.prepend(item);
  }

  function updateFileTransferProgress(streamId, bytesWritten) {
    const transfer = activeTransfers[streamId];
    const total = transfer ? transfer.totalSize : bytesWritten;
    const percent = total > 0 ? Math.min(100, Math.round((bytesWritten / total) * 100)) : 100;

    const progressBar = document.getElementById(`transfer-progress-${streamId}`);
    if (progressBar) {
      progressBar.style.width = `${percent}%`;
      progressBar.textContent = `${percent}% (${bytesWritten}/${total} B)`;
    }

    if (bytesWritten >= total) {
      const statusLabel = document.getElementById(`transfer-status-${streamId}`);
      if (statusLabel) {
        statusLabel.textContent = "Completed ✓";
      }
      const cancelBtn = document.getElementById(`transfer-cancel-${streamId}`);
      if (cancelBtn) {
        cancelBtn.remove();
      }
      delete activeTransfers[streamId];
      refreshServerState();
    }
  }

  function cancelFileTransfer(streamId) {
    const transfer = activeTransfers[streamId];
    if (transfer) {
      transfer.cancelled = true;
    }
    const reason = new TextEncoder().encode("Cancelled by user");
    sendCustomRfbMessage(CHANNEL_FILE_TRANSFER, OP_ABORT, streamId, reason);

    const statusLabel = document.getElementById(`transfer-status-${streamId}`);
    if (statusLabel) {
      statusLabel.textContent = "Cancelled";
    }
    const cancelBtn = document.getElementById(`transfer-cancel-${streamId}`);
    if (cancelBtn) {
      cancelBtn.remove();
    }
    delete activeTransfers[streamId];
    setTimeout(refreshServerState, 100);
  }
  window.cancelFileTransfer = cancelFileTransfer;

  async function streamFilePayload(filename, buffer, mimeType, options = {}) {
    const streamId = ++nextStreamId;
    const bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
    const declaredSize =
      options.declaredSize !== undefined ? options.declaredSize : bytes.byteLength;
    const chunkSize = options.chunkSize || CHUNK_SIZE;
    const delayMs = options.chunkDelayMs || 0;

    activeTransfers[streamId] = {
      streamId,
      filename,
      totalSize: declaredSize,
      cancelled: false,
    };
    createProgressModal(streamId, filename, declaredSize);

    // 1. Send OP_INIT (0x01)
    const initPayload = encodeFileInitPayload(filename, declaredSize, mimeType);
    sendCustomRfbMessage(CHANNEL_FILE_TRANSFER, OP_INIT, streamId, initPayload);

    // 2. Stream OP_DATA_CHUNK (0x02) slices
    for (let offset = 0; offset < bytes.byteLength; offset += chunkSize) {
      if (!activeTransfers[streamId] || activeTransfers[streamId].cancelled) {
        return streamId;
      }
      const slice = bytes.subarray(
        offset,
        Math.min(bytes.byteLength, offset + chunkSize)
      );
      sendCustomRfbMessage(CHANNEL_FILE_TRANSFER, OP_DATA_CHUNK, streamId, slice);
      if (delayMs > 0) {
        await new Promise((r) => setTimeout(r, delayMs));
      }
    }

    // 3. Send OP_EOF (0x03) if still active
    if (activeTransfers[streamId] && !activeTransfers[streamId].cancelled) {
      sendCustomRfbMessage(
        CHANNEL_FILE_TRANSFER,
        OP_EOF,
        streamId,
        new Uint8Array(0)
      );
    }
    return streamId;
  }
  window.streamFilePayload = streamFilePayload;

  // Clipboard helpers (Channel 0x0001)
  function sendCustomRfbClipboardData(mimeType, data) {
    const enc = new TextEncoder();
    const mimeHeader = enc.encode(mimeType + "\0");
    const rawBytes =
      typeof data === "string"
        ? enc.encode(data)
        : data instanceof Uint8Array
        ? data
        : new Uint8Array(data);
    const combined = new Uint8Array(mimeHeader.byteLength + rawBytes.byteLength);
    combined.set(mimeHeader, 0);
    combined.set(rawBytes, mimeHeader.byteLength);
    const streamId = ++nextStreamId;
    sendCustomRfbMessage(CHANNEL_CLIPBOARD, OP_INIT, streamId, combined);
    renderClipboardPreview(mimeType, rawBytes, { helper_used: "syncing…" });
    setTimeout(refreshServerState, 150);
    setTimeout(refreshServerState, 450);
  }
  window.sendCustomRfbClipboardData = sendCustomRfbClipboardData;

  function renderClipboardPreview(mimeType, rawBytes, meta = {}) {
    clipMimeBadge.textContent = mimeType;
    clipInspector.innerHTML = "";

    const info = document.createElement("div");
    const helperText = meta.helper_used ? ` | helper=${meta.helper_used}` : "";
    info.textContent = `MIME: ${mimeType} (${rawBytes.byteLength} bytes${helperText})`;
    clipInspector.appendChild(info);

    if (mimeType.startsWith("image/")) {
      const blob = new Blob([rawBytes], { type: mimeType });
      const img = document.createElement("img");
      img.className = "clip-preview-img";
      img.alt = "Clipboard image preview";
      img.src = URL.createObjectURL(blob);
      clipInspector.appendChild(img);
    } else {
      const pre = document.createElement("div");
      pre.style.marginTop = "6px";
      pre.style.color = "#38bdf8";
      pre.textContent = new TextDecoder().decode(rawBytes);
      clipInspector.appendChild(pre);
    }
  }

  function handleIncomingExtensionFrame(ext) {
    const { channelId, opcode, streamId, payload } = ext;
    logProtocolFrame("RX", channelId, opcode, streamId, `(${payload.byteLength} B)`);

    if (channelId === CHANNEL_FILE_TRANSFER) {
      if (opcode === OP_ACK && payload.byteLength === 8) {
        const view = new DataView(
          payload.buffer,
          payload.byteOffset,
          payload.byteLength
        );
        const bytesWritten = Number(view.getBigUint64(0, false));
        updateFileTransferProgress(streamId, bytesWritten);
      } else if (opcode === OP_ABORT) {
        const reason =
          payload.byteLength > 0
            ? new TextDecoder().decode(payload)
            : "Unknown server error";
        const statusLabel = document.getElementById(`transfer-status-${streamId}`);
        if (statusLabel) {
          statusLabel.textContent = "Aborted";
        }
        const cancelBtn = document.getElementById(`transfer-cancel-${streamId}`);
        if (cancelBtn) {
          cancelBtn.remove();
        }
        delete activeTransfers[streamId];
        showNotification(`File transfer #${streamId} failed: ${reason}`);
        refreshServerState();
      }
      return;
    }

    if (channelId === CHANNEL_CLIPBOARD && opcode === OP_INIT) {
      const nulIdx = payload.indexOf(0);
      if (nulIdx > 0) {
        const mimeType = new TextDecoder().decode(payload.subarray(0, nulIdx));
        const body = payload.subarray(nulIdx + 1);
        renderClipboardPreview(mimeType, body, { helper_used: "remote-sync" });
        syncRemoteClipboardToLocal(mimeType, body);
      }
      refreshServerState();
      return;
    }

    pluginManager.handleIncomingMessage(channelId, opcode, payload, streamId);
  }

  async function syncRemoteClipboardToLocal(mimeType, body) {
    const text = mimeType.startsWith("image/")
      ? ""
      : new TextDecoder().decode(body);
    window.lastRemoteClipboard = {
      mimeType,
      size: body.byteLength,
      text,
      updatedAt: new Date().toISOString(),
    };
    const pill = document.getElementById("remote-copy-pill");
    if (pill) {
      pill.textContent = `Remote → Local: ${mimeType} (${body.byteLength} B)`;
      pill.classList.remove("hidden");
    }
    if (!navigator.clipboard) return;
    try {
      if (mimeType.startsWith("image/") && window.ClipboardItem) {
        const blob = new Blob([body], { type: mimeType });
        await navigator.clipboard.write([
          new window.ClipboardItem({ [mimeType]: blob }),
        ]);
      } else if (mimeType === "text/html" && window.ClipboardItem) {
        // Offer markup as HTML, with readable text for plain-text targets
        const plain = new DOMParser().parseFromString(text, "text/html").body
          .textContent;
        await navigator.clipboard.write([
          new window.ClipboardItem({
            "text/html": new Blob([text], { type: "text/html" }),
            "text/plain": new Blob([plain || ""], { type: "text/plain" }),
          }),
        ]);
      } else if (text && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
      }
    } catch (_e) {
      // Browser may restrict programmatic clipboard write when tab lacks user activation
    }
  }

  function eventToCanvasCoords(e) {
    const rect = canvas.getBoundingClientRect();
    const scaleX = (rfb.width || 1280) / (rect.width || 1280);
    const scaleY = (rfb.height || 800) / (rect.height || 800);
    return {
      x: Math.round((e.clientX - rect.left) * scaleX),
      y: Math.round((e.clientY - rect.top) * scaleY),
    };
  }

  // HTML5 Drag & Drop Listeners on the noVNC Container / Canvas
  let dragDepth = 0;
  container.addEventListener("dragenter", (e) => {
    e.preventDefault();
    dragDepth++;
    dropOverlay.classList.remove("hidden");
  });

  container.addEventListener("dragover", (e) => {
    e.preventDefault();
    dropOverlay.classList.remove("hidden");
    if (e.clientX && e.clientY) {
      const { x, y } = eventToCanvasCoords(e);
      rfb.sendPointerEvent(x, y, 0);
    }
  });

  container.addEventListener("dragleave", (e) => {
    e.preventDefault();
    dragDepth = Math.max(0, dragDepth - 1);
    if (dragDepth === 0) {
      dropOverlay.classList.add("hidden");
    }
  });

  container.addEventListener("drop", async (e) => {
    e.preventDefault();
    dragDepth = 0;
    dropOverlay.classList.add("hidden");

    if (e.clientX && e.clientY) {
      const { x, y } = eventToCanvasCoords(e);
      rfb.sendPointerEvent(x, y, 1);
      rfb.sendPointerEvent(x, y, 0);
    }

    const files = e.dataTransfer ? e.dataTransfer.files : [];
    for (const file of files) {
      const buffer = await file.arrayBuffer();
      await streamFilePayload(
        file.name,
        buffer,
        file.type || "application/octet-stream"
      );
    }
  });

  // File input fallback
  document.getElementById("file-input").addEventListener("change", async (e) => {
    const files = e.target.files || [];
    for (const file of files) {
      const buffer = await file.arrayBuffer();
      await streamFilePayload(
        file.name,
        buffer,
        file.type || "application/octet-stream"
      );
    }
    e.target.value = "";
  });

  // Browser Paste Event Capture (Ctrl+V) -> Auto-pastes at remote
  document.addEventListener("paste", async (e) => {
    if (
      document.activeElement &&
      document.activeElement.tagName === "INPUT"
    ) {
      return;
    }
    if (!e.clipboardData) return;
    e.preventDefault();

    const items = Array.from(e.clipboardData.items || []);
    for (const item of items) {
      if (item.type.startsWith("image/")) {
        const blob = item.getAsFile();
        if (blob) {
          const buffer = await blob.arrayBuffer();
          sendCustomRfbClipboardData(item.type, buffer);
          return;
        }
      } else if (item.kind === "file") {
        const file = item.getAsFile();
        if (file) {
          const buffer = await file.arrayBuffer();
          await streamFilePayload(
            file.name,
            buffer,
            file.type || "application/octet-stream"
          );
          return;
        }
      }
    }

    const plain = e.clipboardData.getData("text/plain");
    const html = e.clipboardData.getData("text/html");
    if (plain) {
      sendCustomRfbClipboardData("text/plain", plain);
    } else if (html) {
      sendCustomRfbClipboardData("text/html", html);
    }
  });
  // Interactive Workbench Simulation Controls
  document.getElementById("btn-sim-drop").addEventListener("click", async () => {
    const lines = [];
    for (let i = 0; i < 2200; i++) {
      lines.push(`Line ${i}: Wayland noVNC chunked DND verification payload.`);
    }
    const content = new TextEncoder().encode(lines.join("\n"));
    await streamFilePayload("wayland-demo-drop.txt", content, "text/plain", {
      chunkSize: 32768,
    });
  });

  document.getElementById("btn-sim-cancel").addEventListener("click", async () => {
    const payload = new Uint8Array(256 * 1024);
    payload.fill(65);
    const sid = nextStreamId + 1;
    // Start a slow multi-chunk upload and cancel midway automatically if not clicked
    const promise = streamFilePayload(
      "cancelable-large-video.mp4",
      payload,
      "video/mp4",
      { chunkSize: 32768, chunkDelayMs: 120 }
    );
    setTimeout(() => {
      if (activeTransfers[sid]) {
        cancelFileTransfer(sid);
      }
    }, 200);
    await promise;
  });

  document.getElementById("btn-sim-oversize").addEventListener("click", async () => {
    // Declare a size exceeding server max_upload_bytes (e.g. 10 GiB) to trigger server OP_ABORT
    const smallChunk = new TextEncoder().encode("trigger-server-abort");
    await streamFilePayload("too-large-disk-full.iso", smallChunk, "application/octet-stream", {
      declaredSize: 10 * 1024 * 1024 * 1024,
    });
  });

  document.getElementById("btn-send-text").addEventListener("click", () => {
    const text = document.getElementById("clip-text-input").value;
    sendCustomRfbClipboardData("text/plain", text);
  });

  document.getElementById("btn-send-html").addEventListener("click", () => {
    const text = document.getElementById("clip-text-input").value;
    const html = `<div class="rich-clip"><strong>Rich HTML:</strong> <em>${text}</em></div>`;
    sendCustomRfbClipboardData("text/html", html);
  });

  document.getElementById("btn-send-png").addEventListener("click", () => {
    const off = document.createElement("canvas");
    off.width = 160;
    off.height = 60;
    const octx = off.getContext("2d");
    octx.fillStyle = "#0284c7";
    octx.fillRect(0, 0, 160, 60);
    octx.fillStyle = "#ffffff";
    octx.font = "bold 14px sans-serif";
    octx.fillText("noVNC PNG Clip", 16, 35);
    off.toBlob(async (blob) => {
      if (!blob) return;
      const buf = await blob.arrayBuffer();
      sendCustomRfbClipboardData("image/png", buf);
    }, "image/png");
  });

  document
    .getElementById("btn-server-push-clip")
    .addEventListener("click", async () => {
      const text =
        "Server-pushed Wayland clipboard @ " + new Date().toISOString();
      await fetch(buildApiUrl("./api/clipboard"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mime_type: "text/plain", text }),
      });
    });

  document.getElementById("btn-send-ctrlv").addEventListener("click", () => {
    rfb.sendCtrlV();
  });

  document.getElementById("btn-plugin-json").addEventListener("click", () => {
    const raw = document.getElementById("plugin-json-input").value;
    const bytes = new TextEncoder().encode(raw);
    const sid = pluginManager.sendToPlugin(CHANNEL_ECHO_DEMO, OP_INIT, bytes);
    logProtocolFrame("TX", CHANNEL_ECHO_DEMO, OP_INIT, sid, `JSON (${bytes.byteLength} B)`);
  });

  document.getElementById("btn-plugin-bin").addEventListener("click", () => {
    const raw = new TextEncoder().encode("binary-frame-payload");
    const sid = pluginManager.sendToPlugin(CHANNEL_ECHO_DEMO, OP_DATA_CHUNK, raw);
    logProtocolFrame("TX", CHANNEL_ECHO_DEMO, OP_DATA_CHUNK, sid, `BIN (${raw.byteLength} B)`);
  });

  document.getElementById("btn-reconnect").addEventListener("click", () => {
    rfb.connect();
  });

  document.getElementById("btn-refresh-state").addEventListener("click", () => {
    refreshServerState();
  });

  document.getElementById("btn-clear-log").addEventListener("click", () => {
    protocolLog.innerHTML = "";
  });

  const drawer = document.getElementById("inspector-drawer");
  const toggleDrawerBtn = document.getElementById("btn-toggle-drawer");
  const closeDrawerBtn = document.getElementById("btn-close-drawer");
  const fitWindowBtn = document.getElementById("btn-fit-window");

  function setDrawerOpen(open) {
    if (!drawer || !toggleDrawerBtn) return;
    drawer.classList.toggle("hidden", !open);
    toggleDrawerBtn.classList.toggle("active", open);
  }

  if (toggleDrawerBtn && drawer) {
    toggleDrawerBtn.addEventListener("click", () => {
      setDrawerOpen(drawer.classList.contains("hidden"));
    });
  }

  if (closeDrawerBtn) {
    closeDrawerBtn.addEventListener("click", () => setDrawerOpen(false));
  }

  if (fitWindowBtn) {
    fitWindowBtn.addEventListener("click", () => fitRemoteToBrowserWindow());
  }

  let resizeTimer = null;
  window.addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(fitRemoteToBrowserWindow, 250);
  });

  async function refreshServerState() {
    try {
      const resp = await fetch(buildApiUrl("./api/state"));
      if (!resp.ok) return;
      const state = await resp.json();

      // Update staged files list
      const files = state.staged_files || [];
      stagedCountBadge.textContent = `${files.length} file${files.length === 1 ? "" : "s"}`;
      if (files.length === 0) {
        stagedFilesList.innerHTML = '<div class="muted">No files staged yet.</div>';
      } else {
        stagedFilesList.innerHTML = "";
        for (const f of files) {
          const div = document.createElement("div");
          div.className = "staged-item";
          const dlUrl = buildApiUrl(`./api/staging/${encodeURIComponent(f.filename)}`);
          div.innerHTML =
            `<div><strong><a href="${dlUrl}" target="_blank">${f.filename}</a></strong> (${f.size} B)</div>` +
            `<div class="muted">${f.uri}</div>` +
            `<div class="muted">sha256: ${f.sha256.slice(0, 16)}…</div>`;
          stagedFilesList.appendChild(div);
        }
      }

      // Update clipboard inspector if server has clipboard state
      if (state.clipboard) {
        clipMimeBadge.textContent = state.clipboard.mime_type;
        if (
          state.clipboard.mime_type.startsWith("image/") &&
          state.clipboard.data_b64
        ) {
          const binStr = atob(state.clipboard.data_b64);
          const arr = new Uint8Array(binStr.length);
          for (let i = 0; i < binStr.length; i++) {
            arr[i] = binStr.charCodeAt(i);
          }
          renderClipboardPreview(state.clipboard.mime_type, arr, state.clipboard);
        } else {
          const textBytes = new TextEncoder().encode(state.clipboard.preview || "");
          renderClipboardPreview(
            state.clipboard.mime_type,
            textBytes,
            state.clipboard
          );
        }
      }
    } catch (_e) {}
  }

  // Start connection and initial state poll
  rfb.connect();
  refreshServerState();
})();
