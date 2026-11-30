// Checks the wheel handling of static/rfb_client.js; run by test_wheel_scroll_js.py.
"use strict";
const assert = require("node:assert/strict");

function eventTarget(extra = {}) {
  const listeners = {};
  return {
    listeners,
    addEventListener(name, fn, options) {
      (listeners[name] ||= []).push({ fn, options });
    },
    emit(name, event) {
      for (const { fn } of listeners[name] || []) fn(event);
    },
    ...extra,
  };
}

globalThis.window = eventTarget();
require(process.argv[2]);
const { WheelStepAccumulator, NoVncRfbClient } = globalThis.window;

// --- converter ---
let acc = new WheelStepAccumulator();
const feed = (dx, dy, t, mode = 0) => acc.feed(dx, dy, mode, 400, t);

// Accumulation keeps the remainder
assert.equal(feed(0, 20, 0).y, 0);
assert.equal(feed(0, 20, 10).y, 0);
assert.equal(feed(0, 20, 20).y, 1);
assert.equal(feed(0, 40, 30).y, 1);

// Axes are independent and signed
acc.reset();
assert.deepEqual(feed(-30, 30, 0), { x: 0, y: 0 });
assert.deepEqual(feed(-30, 120, 10), { x: -1, y: 3 });

// Reversal and idle both discard the partial step
acc.reset();
feed(0, 40, 0);
assert.equal(feed(0, -40, 10).y, 0);
assert.equal(feed(0, -10, 20).y, -1);
feed(0, 40, 30);
assert.equal(feed(0, 40, 500).y, 0);

// Cap, with nothing left over afterwards
acc.reset();
assert.equal(feed(0, 100000, 0).y, 8);
assert.equal(feed(0, 49, 10).y, 0);
acc.reset();
assert.equal(feed(-100000, 0, 0).x, -8);

// Line and page modes
acc.reset();
assert.equal(feed(0, 3, 0, 1).y, 1); // 3 lines = 57 px
acc.reset();
assert.equal(feed(0, 0.5, 0, 2).y, 4); // half of a 400 px page

// --- listener ---
const container = eventTarget({ focus() {} });
const canvas = eventTarget({
  width: 800,
  height: 600,
  parentElement: container,
  getContext: () => ({}),
  getBoundingClientRect: () => ({ left: 10, top: 20, width: 400, height: 300 }),
});
const client = new NoVncRfbClient(canvas, "ws://unused");
const sent = [];
client._sock.send = (buf) => {
  const v = new DataView(buf);
  if (v.getUint8(0) === 5) {
    sent.push([v.getUint8(1), v.getUint16(2), v.getUint16(4)]);
  }
};

assert.equal(canvas.listeners.wheel.length, 1);
assert.equal(canvas.listeners.wheel[0].options.passive, false);

let clock = 0;
function wheel(props) {
  let prevented = false;
  sent.length = 0;
  clock += 10;
  canvas.emit("wheel", {
    deltaX: 0,
    deltaY: 0,
    deltaMode: 0,
    ctrlKey: false,
    clientX: 110,
    clientY: 70,
    timeStamp: clock,
    preventDefault: () => (prevented = true),
    ...props,
  });
  assert.ok(prevented, "wheel default must be prevented");
  return sent.slice();
}
const step = (mask, held = 0) => [
  [mask, 200, 100],
  [held, 200, 100],
];

// Not connected: nothing is sent, and nothing is replayed later
assert.deepEqual(wheel({ deltaY: 40 }), []);
client.state = "NORMAL";
assert.deepEqual(wheel({ deltaY: 10 }), []);
client._wheel.reset();

// All four directions at the mapped remote position
assert.deepEqual(wheel({ deltaY: -50 }), step(8));
assert.deepEqual(wheel({ deltaY: 50 }), step(16));
assert.deepEqual(wheel({ deltaX: -50 }), step(32));
assert.deepEqual(wheel({ deltaX: 50 }), step(64));
assert.deepEqual(wheel({ deltaY: 100 }), [...step(16), ...step(16)]);

// A held button stays pressed through and after each step
client.buttonMask = 1;
assert.deepEqual(wheel({ deltaY: 50 }), step(17, 1));
assert.equal(client.buttonMask, 1);
client.buttonMask = 0;

// Pinch versus real Control+scroll
const control = { key: "Control", ctrlKey: true, preventDefault() {} };
assert.deepEqual(wheel({ deltaY: 100, ctrlKey: true }), []);
container.emit("keydown", control);
assert.deepEqual(wheel({ deltaY: 50, ctrlKey: true }), step(16));
window.emit("keyup", control);
assert.deepEqual(wheel({ deltaY: 100, ctrlKey: true }), []);
container.emit("keydown", control);
window.emit("blur", {});
assert.deepEqual(wheel({ deltaY: 100, ctrlKey: true }), []);

console.log("ok");
