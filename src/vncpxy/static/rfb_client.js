/**
 * noVNC-compatible RFB 3.8 client + 0xFE extension multiplexer
 * and VNCPluginManager for vncpxy workbench (compatible with real VNC servers
 * such as wayvnc, x11vnc, TigerVNC, and built-in synthetic RFB server).
 */
(function (global) {
  "use strict";

  const MSG_TYPE_EXT = 0xfe;
  const HEADER_SIZE = 12;

  const WHEEL_STEP_PX = 50; // scrolled distance per remote scroll step
  const WHEEL_LINE_PX = 19;
  const WHEEL_IDLE_RESET_MS = 200;
  const WHEEL_MAX_STEPS = 8; // per axis and browser event
  const WHEEL_DELTA_LINE = 1;
  const WHEEL_DELTA_PAGE = 2;
  // RFB button mask bits for buttons 4-7
  const BUTTON_SCROLL_UP = 8;
  const BUTTON_SCROLL_DOWN = 16;
  const BUTTON_SCROLL_LEFT = 32;
  const BUTTON_SCROLL_RIGHT = 64;

  /**
   * Pack a 12-byte 0xFE extension header (!BHBII) + payloadBytes.
   */
  function packExtensionFrame(channelId, opcode, streamId, payloadBytes) {
    const payload =
      payloadBytes instanceof Uint8Array
        ? payloadBytes
        : new Uint8Array(payloadBytes || 0);
    const buffer = new ArrayBuffer(HEADER_SIZE + payload.byteLength);
    const view = new DataView(buffer);
    view.setUint8(0, MSG_TYPE_EXT);
    view.setUint16(1, channelId & 0xffff, false);
    view.setUint8(3, opcode & 0xff);
    view.setUint32(4, streamId >>> 0, false);
    view.setUint32(8, payload.byteLength >>> 0, false);
    new Uint8Array(buffer, HEADER_SIZE).set(payload);
    return buffer;
  }

  function tryUnpackExtensionFrame(arrayBuffer) {
    if (
      !(arrayBuffer instanceof ArrayBuffer) ||
      arrayBuffer.byteLength < HEADER_SIZE
    ) {
      return null;
    }
    const view = new DataView(arrayBuffer);
    const msgType = view.getUint8(0);
    if (msgType !== MSG_TYPE_EXT) {
      return null;
    }
    const channelId = view.getUint16(1, false);
    const opcode = view.getUint8(3);
    const streamId = view.getUint32(4, false);
    const payloadLen = view.getUint32(8, false);
    if (arrayBuffer.byteLength !== HEADER_SIZE + payloadLen) {
      return null;
    }
    const payload = new Uint8Array(arrayBuffer, HEADER_SIZE, payloadLen);
    return { channelId, opcode, streamId, payload, rawBuffer: arrayBuffer };
  }

  function domKeyToKeysym(e) {
    const map = {
      Backspace: 0xff08,
      Tab: 0xff09,
      Enter: 0xff0d,
      Escape: 0xff1b,
      Insert: 0xff63,
      Delete: 0xffff,
      Home: 0xff50,
      End: 0xff57,
      PageUp: 0xff55,
      PageDown: 0xff56,
      ArrowLeft: 0xff51,
      ArrowUp: 0xff52,
      ArrowRight: 0xff53,
      ArrowDown: 0xff54,
      Shift: 0xffe1,
      Control: 0xffe3,
      Alt: 0xffe9,
      Meta: 0xffeb,
      F1: 0xffbe,
      F2: 0xffbf,
      F3: 0xffc0,
      F4: 0xffc1,
      F5: 0xffc2,
      F6: 0xffc3,
      F7: 0xffc4,
      F8: 0xffc5,
      F9: 0xffc6,
      F10: 0xffc7,
      F11: 0xffc8,
      F12: 0xffc9,
    };
    if (map[e.key]) {
      return map[e.key];
    }
    if (e.key && e.key.length === 1) {
      return e.key.charCodeAt(0);
    }
    return null;
  }

  /**
   * Turn wheel deltas into signed scroll step counts per axis.
   * RFB only has discrete steps, so small trackpad deltas accumulate here.
   */
  class WheelStepAccumulator {
    constructor() {
      this.reset();
    }

    reset() {
      this._rest = { x: 0, y: 0 };
      this._lastTime = -Infinity;
    }

    feed(deltaX, deltaY, deltaMode, pageHeight, now) {
      if (now - this._lastTime > WHEEL_IDLE_RESET_MS) {
        this.reset();
      }
      this._lastTime = now;
      let unit = 1;
      if (deltaMode === WHEEL_DELTA_LINE) unit = WHEEL_LINE_PX;
      else if (deltaMode === WHEEL_DELTA_PAGE) unit = pageHeight;
      return {
        x: this._feedAxis("x", deltaX * unit),
        y: this._feedAxis("y", deltaY * unit),
      };
    }

    _feedAxis(axis, delta) {
      if (delta === 0) return 0;
      let rest = this._rest[axis];
      if (rest * delta < 0) rest = 0; // direction reversed
      rest += delta;
      let steps = Math.trunc(rest / WHEEL_STEP_PX);
      if (Math.abs(steps) > WHEEL_MAX_STEPS) {
        steps = Math.sign(steps) * WHEEL_MAX_STEPS;
        rest = 0;
      } else {
        rest -= steps * WHEEL_STEP_PX;
      }
      this._rest[axis] = rest;
      return steps || 0; // avoid -0
    }
  }

  class VNCPluginManager {
    constructor(rfbConnection) {
      this.rfb = rfbConnection;
      this.plugins = new Map();
      this._streamSeq = 5000;
    }

    registerPlugin(channelId, pluginInstance) {
      this.plugins.set(channelId, pluginInstance);
      if (pluginInstance && typeof pluginInstance.onInit === "function") {
        pluginInstance.onInit(this);
      }
    }

    handleIncomingMessage(channelId, opcode, payload, streamId) {
      const plugin = this.plugins.get(channelId);
      if (plugin && typeof plugin.onMessage === "function") {
        plugin.onMessage(opcode, payload, streamId);
        return true;
      }
      return false;
    }

    sendToPlugin(channelId, opcode, payload, streamId) {
      const sid = streamId !== undefined ? streamId : ++this._streamSeq;
      let bytes;
      if (typeof payload === "string") {
        bytes = new TextEncoder().encode(payload);
      } else if (payload instanceof Uint8Array) {
        bytes = payload;
      } else if (payload instanceof ArrayBuffer) {
        bytes = new Uint8Array(payload);
      } else {
        bytes = new TextEncoder().encode(JSON.stringify(payload));
      }
      const packet = packExtensionFrame(channelId, opcode, sid, bytes);
      this.rfb._sock.send(packet);
      return sid;
    }
  }

  class NoVncRfbClient {
    constructor(canvas, wsUrl, callbacks = {}) {
      this.canvas = canvas;
      this.ctx = canvas.getContext("2d", { willReadFrequently: true });
      this.wsUrl = wsUrl;
      this.callbacks = callbacks;
      this.ws = null;
      this.state = "DISCONNECTED";
      this.rxBuf = new Uint8Array(0);
      this.width = canvas.width || 800;
      this.height = canvas.height || 600;
      this.desktopName = "";
      this.buttonMask = 0;
      this._wheel = new WheelStepAccumulator();
      this._controlHeld = false;
      this._msgListeners = [];
      this._fbRequestPending = false;

      // Provide noVNC-compatible _sock facade for sendCustomRfbMessage()
      this._sock = {
        send: (buf) => {
          if (this.ws && this.ws.readyState === WebSocket.OPEN) {
            this.ws.send(buf);
          }
        },
        on: (event, fn) => {
          if (event === "message") {
            this._msgListeners.push(fn);
          }
        },
      };

      this._bindCanvasInput();
    }

    connect() {
      this.disconnect();
      this.state = "PROTOCOL_VERSION";
      this.rxBuf = new Uint8Array(0);
      this._fbRequestPending = false;
      this._wheel.reset();
      if (this.callbacks.onStatus) {
        this.callbacks.onStatus("connecting", "Connecting…");
      }
      const ws = new WebSocket(this.wsUrl, ["binary"]);
      ws.binaryType = "arraybuffer";
      this.ws = ws;

      ws.addEventListener("open", () => {
        if (this.callbacks.onStatus) {
          this.callbacks.onStatus("connecting", "RFB Handshake…");
        }
      });

      ws.addEventListener("message", (event) => {
        if (!(event.data instanceof ArrayBuffer)) {
          return;
        }
        for (const listener of this._msgListeners) {
          listener(event);
        }
        const ext = tryUnpackExtensionFrame(event.data);
        if (ext) {
          if (this.callbacks.onExtensionFrame) {
            this.callbacks.onExtensionFrame(ext);
          }
          return;
        }
        this._feedRfbBytes(new Uint8Array(event.data));
      });

      ws.addEventListener("close", () => {
        this.state = "DISCONNECTED";
        if (this.callbacks.onStatus) {
          this.callbacks.onStatus("disconnected", "Disconnected");
        }
        if (!this._manualClose) {
          clearTimeout(this._reconnectTimer);
          this._reconnectTimer = setTimeout(() => this.connect(), 1500);
        }
      });

      ws.addEventListener("error", () => {
        if (this.callbacks.onStatus) {
          this.callbacks.onStatus("disconnected", "WebSocket Error");
        }
      });
    }

    disconnect() {
      this._manualClose = true;
      clearTimeout(this._reconnectTimer);
      if (this.ws) {
        try {
          this.ws.close();
        } catch (_e) {}
        this.ws = null;
      }
      this.state = "DISCONNECTED";
      this._manualClose = false;
    }

    _appendBytes(chunk) {
      if (this.rxBuf.byteLength === 0) {
        this.rxBuf = chunk;
        return;
      }
      const merged = new Uint8Array(this.rxBuf.byteLength + chunk.byteLength);
      merged.set(this.rxBuf, 0);
      merged.set(chunk, this.rxBuf.byteLength);
      this.rxBuf = merged;
    }

    _consume(n) {
      this.rxBuf = this.rxBuf.subarray(n);
    }

    _sendPixelFormatAndEncodings() {
      // 1. SetPixelFormat (msgType = 0, 20 bytes): 32bpp, depth 24, little-endian BGRA (R shift 16, G shift 8, B shift 0)
      const pf = new ArrayBuffer(20);
      const pfView = new DataView(pf);
      pfView.setUint8(0, 0);    // SetPixelFormat
      pfView.setUint8(4, 32);   // bits-per-pixel
      pfView.setUint8(5, 24);   // depth
      pfView.setUint8(6, 0);    // big-endian-flag = 0
      pfView.setUint8(7, 1);    // true-color-flag = 1
      pfView.setUint16(8, 255, false);  // red-max
      pfView.setUint16(10, 255, false); // green-max
      pfView.setUint16(12, 255, false); // blue-max
      pfView.setUint8(14, 16);  // red-shift
      pfView.setUint8(15, 8);   // green-shift
      pfView.setUint8(16, 0);   // blue-shift
      this._sock.send(pf);

      // 2. SetEncodings (msgType = 2): Raw (0), CopyRect (1), DesktopSize (-223)
      const encodings = [0, 1, -223];
      const encBuf = new ArrayBuffer(4 + encodings.length * 4);
      const encView = new DataView(encBuf);
      encView.setUint8(0, 2); // SetEncodings
      encView.setUint8(1, 0);
      encView.setUint16(2, encodings.length, false);
      encodings.forEach((enc, idx) => {
        encView.setInt32(4 + idx * 4, enc, false);
      });
      this._sock.send(encBuf);
    }

    _feedRfbBytes(chunk) {
      this._appendBytes(chunk);

      while (this.rxBuf.byteLength > 0) {
        if (this.state === "PROTOCOL_VERSION") {
          if (this.rxBuf.byteLength < 12) return;
          this._consume(12);
          this._sock.send(new TextEncoder().encode("RFB 003.008\n"));
          this.state = "SECURITY_TYPES";
        } else if (this.state === "SECURITY_TYPES") {
          if (this.rxBuf.byteLength < 1) return;
          const count = this.rxBuf[0];
          if (count === 0) {
            if (this.rxBuf.byteLength < 5) return;
            const view = new DataView(
              this.rxBuf.buffer,
              this.rxBuf.byteOffset,
              this.rxBuf.byteLength
            );
            const reasonLen = view.getUint32(1, false);
            if (this.rxBuf.byteLength < 5 + reasonLen) return;
            this._consume(5 + reasonLen);
            this.state = "DISCONNECTED";
            return;
          }
          if (this.rxBuf.byteLength < 1 + count) return;
          this._consume(1 + count);
          // Select SecurityType = 1 (None)
          this._sock.send(new Uint8Array([1]));
          this.state = "SECURITY_RESULT";
        } else if (this.state === "SECURITY_RESULT") {
          if (this.rxBuf.byteLength < 4) return;
          const view = new DataView(
            this.rxBuf.buffer,
            this.rxBuf.byteOffset,
            this.rxBuf.byteLength
          );
          const status = view.getUint32(0, false);
          this._consume(4);
          if (status !== 0) {
            this.state = "DISCONNECTED";
            return;
          }
          // Send ClientInit (shared = 1)
          this._sock.send(new Uint8Array([1]));
          this.state = "SERVER_INIT";
        } else if (this.state === "SERVER_INIT") {
          if (this.rxBuf.byteLength < 24) return;
          const view = new DataView(
            this.rxBuf.buffer,
            this.rxBuf.byteOffset,
            this.rxBuf.byteLength
          );
          const w = view.getUint16(0, false);
          const h = view.getUint16(2, false);
          const nameLen = view.getUint32(20, false);
          if (this.rxBuf.byteLength < 24 + nameLen) return;
          const nameBytes = this.rxBuf.subarray(24, 24 + nameLen);
          this.desktopName = new TextDecoder().decode(nameBytes);
          this._consume(24 + nameLen);

          this.width = w;
          this.height = h;
          this.canvas.width = w;
          this.canvas.height = h;
          this.state = "NORMAL";

          this._sendPixelFormatAndEncodings();

          if (this.callbacks.onStatus) {
            this.callbacks.onStatus(
              "connected",
              `Connected (${w}×${h} ${this.desktopName})`
            );
          }

          // Request full initial FramebufferUpdate
          this.requestFramebufferUpdate(0);
        } else if (this.state === "NORMAL") {
          const msgType = this.rxBuf[0];
          if (msgType === 0) {
            // FramebufferUpdate
            if (this.rxBuf.byteLength < 4) return;
            const view = new DataView(
              this.rxBuf.buffer,
              this.rxBuf.byteOffset,
              this.rxBuf.byteLength
            );
            const numRects = view.getUint16(2, false);
            let offset = 4;
            const ops = [];
            for (let i = 0; i < numRects; i++) {
              if (this.rxBuf.byteLength < offset + 12) return;
              const rx = view.getUint16(offset, false);
              const ry = view.getUint16(offset + 2, false);
              const rw = view.getUint16(offset + 4, false);
              const rh = view.getUint16(offset + 6, false);
              const enc = view.getInt32(offset + 8, false);
              offset += 12;
              if (enc === 0) {
                // Raw encoding
                const byteLen = rw * rh * 4;
                if (this.rxBuf.byteLength < offset + byteLen) return;
                const pixels = this.rxBuf.subarray(offset, offset + byteLen);
                ops.push({ kind: "raw", x: rx, y: ry, w: rw, h: rh, pixels });
                offset += byteLen;
              } else if (enc === 1) {
                // CopyRect encoding (4 bytes: srcX, srcY)
                if (this.rxBuf.byteLength < offset + 4) return;
                const srcX = view.getUint16(offset, false);
                const srcY = view.getUint16(offset + 2, false);
                ops.push({
                  kind: "copy",
                  x: rx,
                  y: ry,
                  w: rw,
                  h: rh,
                  srcX,
                  srcY,
                });
                offset += 4;
              } else if (enc === -223) {
                // DesktopSize pseudo-encoding
                ops.push({ kind: "resize", w: rw, h: rh });
              } else {
                // Unknown encoding: reset buffer and request full refresh
                this._consume(this.rxBuf.byteLength);
                this.requestFramebufferUpdate(0);
                return;
              }
            }
            let resized = false;
            for (const op of ops) {
              if (op.kind === "raw") {
                this._drawRawRect(op.x, op.y, op.w, op.h, op.pixels);
              } else if (op.kind === "copy") {
                if (op.w > 0 && op.h > 0) {
                  const img = this.ctx.getImageData(
                    op.srcX,
                    op.srcY,
                    op.w,
                    op.h
                  );
                  this.ctx.putImageData(img, op.x, op.y);
                }
              } else if (op.kind === "resize") {
                this.width = op.w;
                this.height = op.h;
                this.canvas.width = op.w;
                this.canvas.height = op.h;
                resized = true;
                if (this.callbacks.onStatus) {
                  this.callbacks.onStatus(
                    "connected",
                    `Connected (${op.w}×${op.h} ${this.desktopName})`
                  );
                }
              }
            }
            this._consume(offset);
            this._fbRequestPending = false;
            this.requestFramebufferUpdate(resized ? 0 : 1);
          } else if (msgType === 1) {
            // SetColourMapEntries: 6 + 6 * numColors
            if (this.rxBuf.byteLength < 6) return;
            const view = new DataView(
              this.rxBuf.buffer,
              this.rxBuf.byteOffset,
              this.rxBuf.byteLength
            );
            const numColors = view.getUint16(4, false);
            const total = 6 + numColors * 6;
            if (this.rxBuf.byteLength < total) return;
            this._consume(total);
          } else if (msgType === 2) {
            // Bell (1 byte)
            this._consume(1);
          } else if (msgType === 3) {
            // ServerCutText: 8 + length
            if (this.rxBuf.byteLength < 8) return;
            const view = new DataView(
              this.rxBuf.buffer,
              this.rxBuf.byteOffset,
              this.rxBuf.byteLength
            );
            const cutLen = view.getUint32(4, false);
            const total = 8 + cutLen;
            if (this.rxBuf.byteLength < total) return;
            const textBytes = this.rxBuf.subarray(8, total);
            this._consume(total);
            if (this.callbacks.onServerCutText) {
              this.callbacks.onServerCutText(textBytes);
            }
          } else {
            this._consume(1);
          }
        } else {
          return;
        }
      }
    }

    _drawRawRect(x, y, w, h, bgraPixels) {
      if (w <= 0 || h <= 0) return;
      const imgData = this.ctx.createImageData(w, h);
      const dst = imgData.data;
      for (let i = 0; i < bgraPixels.length; i += 4) {
        dst[i] = bgraPixels[i + 2];     // R
        dst[i + 1] = bgraPixels[i + 1]; // G
        dst[i + 2] = bgraPixels[i];     // B
        dst[i + 3] = 255;               // A
      }
      this.ctx.putImageData(imgData, x, y);
    }

    requestFramebufferUpdate(incremental = 1) {
      if (this.state !== "NORMAL") return;
      const buf = new ArrayBuffer(10);
      const view = new DataView(buf);
      view.setUint8(0, 3); // FramebufferUpdateRequest
      view.setUint8(1, incremental ? 1 : 0);
      view.setUint16(2, 0, false);
      view.setUint16(4, 0, false);
      view.setUint16(6, this.width, false);
      view.setUint16(8, this.height, false);
      this._sock.send(buf);
      this._fbRequestPending = true;
    }

    sendPointerEvent(x, y, buttonMask) {
      if (this.state !== "NORMAL") return;
      const buf = new ArrayBuffer(6);
      const view = new DataView(buf);
      view.setUint8(0, 5); // PointerEvent
      view.setUint8(1, buttonMask & 0xff);
      view.setUint16(2, Math.max(0, Math.min(this.width - 1, x)), false);
      view.setUint16(4, Math.max(0, Math.min(this.height - 1, y)), false);
      this._sock.send(buf);
    }

    _sendScrollSteps(x, y, steps, negativeBit, positiveBit) {
      const bit = steps < 0 ? negativeBit : positiveBit;
      for (let i = 0; i < Math.abs(steps); i++) {
        this.sendPointerEvent(x, y, this.buttonMask | bit);
        this.sendPointerEvent(x, y, this.buttonMask);
      }
    }

    sendKeyEvent(keysym, down) {
      if (this.state !== "NORMAL") return;
      const buf = new ArrayBuffer(8);
      const view = new DataView(buf);
      view.setUint8(0, 4); // KeyEvent
      view.setUint8(1, down ? 1 : 0);
      view.setUint16(2, 0, false);
      view.setUint32(4, keysym >>> 0, false);
      this._sock.send(buf);
    }

    sendCtrlV() {
      // Control_L = 0xffe3, 'v' = 0x0076
      this.sendKeyEvent(0xffe3, true);
      this.sendKeyEvent(0x0076, true);
      this.sendKeyEvent(0x0076, false);
      this.sendKeyEvent(0xffe3, false);
    }

    _bindCanvasInput() {
      const toCoords = (e) => {
        const rect = this.canvas.getBoundingClientRect();
        const scaleX = this.width / (rect.width || this.width);
        const scaleY = this.height / (rect.height || this.height);
        return {
          x: Math.round((e.clientX - rect.left) * scaleX),
          y: Math.round((e.clientY - rect.top) * scaleY),
        };
      };

      this.canvas.addEventListener("mousemove", (e) => {
        const { x, y } = toCoords(e);
        this.sendPointerEvent(x, y, this.buttonMask);
      });

      this.canvas.addEventListener("mousedown", (e) => {
        if (this.canvas.parentElement) {
          this.canvas.parentElement.focus();
        }
        const btnBit = e.button === 2 ? 4 : e.button === 1 ? 2 : 1;
        this.buttonMask |= btnBit;
        const { x, y } = toCoords(e);
        this.sendPointerEvent(x, y, this.buttonMask);
      });

      this.canvas.addEventListener("mouseup", (e) => {
        const btnBit = e.button === 2 ? 4 : e.button === 1 ? 2 : 1;
        this.buttonMask &= ~btnBit;
        const { x, y } = toCoords(e);
        this.sendPointerEvent(x, y, this.buttonMask);
      });

      this.canvas.addEventListener("contextmenu", (e) => e.preventDefault());

      // Not passive: preventDefault() stops swipe-back, page bounce and zoom
      this.canvas.addEventListener(
        "wheel",
        (e) => {
          e.preventDefault();
          if (this.state !== "NORMAL") {
            this._wheel.reset();
            return;
          }
          // ctrlKey without a Control key press is a trackpad pinch
          if (e.ctrlKey && !this._controlHeld) return;
          const rect = this.canvas.getBoundingClientRect();
          const steps = this._wheel.feed(
            e.deltaX,
            e.deltaY,
            e.deltaMode,
            rect.height,
            e.timeStamp
          );
          const { x, y } = toCoords(e);
          this._sendScrollSteps(
            x,
            y,
            steps.y,
            BUTTON_SCROLL_UP,
            BUTTON_SCROLL_DOWN
          );
          this._sendScrollSteps(
            x,
            y,
            steps.x,
            BUTTON_SCROLL_LEFT,
            BUTTON_SCROLL_RIGHT
          );
        },
        { passive: false }
      );

      // On window, so a release outside the remote display is still seen
      global.addEventListener("keyup", (e) => {
        if (e.key === "Control") this._controlHeld = false;
      });
      global.addEventListener("blur", () => {
        this._controlHeld = false;
      });

      const container = this.canvas.parentElement;
      if (container) {
        container.addEventListener("keydown", (e) => {
          if (e.key === "Control") this._controlHeld = true;
          // Allow native browser paste (Ctrl+V) to fire the paste listener
          if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "v") {
            return;
          }
          const ks = domKeyToKeysym(e);
          if (ks !== null) {
            e.preventDefault();
            this.sendKeyEvent(ks, true);
          }
        });
        container.addEventListener("keyup", (e) => {
          if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "v") {
            return;
          }
          const ks = domKeyToKeysym(e);
          if (ks !== null) {
            e.preventDefault();
            this.sendKeyEvent(ks, false);
          }
        });
      }
    }
  }

  global.packExtensionFrame = packExtensionFrame;
  global.tryUnpackExtensionFrame = tryUnpackExtensionFrame;
  global.VNCPluginManager = VNCPluginManager;
  global.NoVncRfbClient = NoVncRfbClient;
  global.WheelStepAccumulator = WheelStepAccumulator;
})(window);
