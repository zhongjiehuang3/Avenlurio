import assert from "node:assert/strict";
import test from "node:test";
import { MicrophoneLink, RemoteMicrophone } from "../static/microphone.js";

test("capture has no speaker output and only requests supported echo cancellation", async t => {
  const saved = ["AudioContext", "AudioWorkletNode", "WebSocket"].map(name => [name, globalThis[name]]);
  const devices = Object.getOwnPropertyDescriptor(navigator, "mediaDevices");
  t.after(() => {
    for (const [name, value] of saved) {
      if (value === undefined) delete globalThis[name];
      else globalThis[name] = value;
    }
    if (devices) Object.defineProperty(navigator, "mediaDevices", devices);
    else delete navigator.mediaDevices;
  });
  let nodeOptions, requested, track;
  globalThis.AudioContext = class {
    sampleRate = 16000;
    audioWorklet = { async addModule() {} };
    async resume() {}
    async close() {}
    createMediaStreamSource() { return { connect() {}, disconnect() {} }; }
  };
  globalThis.AudioWorkletNode = class extends EventTarget {
    constructor(context, name, options) {
      super();
      nodeOptions = options;
      this.port = { close() {} };
    }
    disconnect() {}
  };
  globalThis.WebSocket = class extends EventTarget { close() {} };
  Object.defineProperty(navigator, "mediaDevices", {
    configurable: true,
    value: { async getUserMedia({ audio }) {
      requested = audio;
      return { getAudioTracks: () => [track], getTracks: () => [track] };
    } },
  });
  for (const mode of ["unsupported", "all", "rejected"]) {
    const constraints = [], notices = [];
    track = Object.assign(new EventTarget(), {
      stop() {},
      async applyConstraints(options) {
        constraints.push(options.echoCancellation.exact);
        if (mode === "rejected") throw new Error("Unavailable");
      },
    });
    if (mode !== "unsupported") track.getCapabilities = () => ({ echoCancellation: [true, "all"] });
    const mic = new RemoteMicrophone(() => "ws://localhost/", () => {}, msg => notices.push(msg));
    try {
      await mic.start();
      assert.ok(mic.session?.socket);
      assert.equal(requested.echoCancellation, true);
      assert.equal(requested.noiseSuppression, true);
      assert.equal(requested.latency.ideal, 0.01);
      assert.equal(requested.channelCount.ideal, 1);
      assert.equal(nodeOptions.numberOfOutputs, 0);
      assert.equal(nodeOptions.processorOptions.shortFrames, true);
      assert.deepEqual(constraints, mode === "unsupported" ? [] : ["all"]);
      assert.deepEqual(notices, []);
    } finally {
      mic.stop();
    }
  }
});

function connection() {
  const sent = [];
  const socket = { bufferedAmount: 0, send: pcm => sent.push(pcm) };
  const link = new MicrophoneLink(socket);
  const frame = (ms, lost = 0, age = 0) => link.push({
    pcm: new Uint8Array(320).fill(ms).buffer, endSample: ms * 16, lost,
  }, (ms + age) / 1000, ms);
  return { sent, socket, frame, link };
}

function receipt(index) {
  const view = new DataView(new ArrayBuffer(5));
  view.setUint8(0, 2);
  view.setUint32(1, index);
  return view.buffer;
}

test("20 ms fallback moves to 10 ms without losing a partial frame", () => {
  const { sent, link, frame } = connection();
  frame(10);
  frame(20);
  assert.equal(link.acknowledge(Uint8Array.of(1).buffer, 25), true);
  frame(30);
  assert.equal(link.stats(35).queuedMs, 10);
  assert.equal(link.acknowledge(receipt(1), 38), true);
  frame(40);
  frame(50);
  assert.deepEqual(sent.map(packet => packet.byteLength), [640, 640, 320]);
  assert.equal(new Uint8Array(sent[1])[0], 30);
  assert.equal(new Uint8Array(sent[1])[320], 40);
  assert.deepEqual(link.stats(51), { roundTrip: 18, queuedMs: 0, droppedMs: 0 });
  assert.equal(link.acknowledge(receipt(3), 99), true);
  assert.equal(link.stats(100).roundTrip, 49);
  assert.equal(link.acknowledge(receipt(1), 150), false);
  assert.equal(link.acknowledge(receipt(4), 150), false);
  assert.equal(link.acknowledge(new ArrayBuffer(0), 150), false);
  assert.equal(link.stats(2600).roundTrip, null);
  assert.equal(connection().link.acknowledge(receipt(1), 2600), false);
});

test("stale captures and send congestion cannot replay an old turn", () => {
  const { sent, socket, frame, link } = connection();
  frame(10);
  frame(20, 0, 100);
  frame(50, 2);
  frame(60);
  assert.deepEqual(sent.map(packet => packet.byteLength), [640]);
  assert.equal(new Uint8Array(sent[0])[0], 50);
  link.acknowledge(receipt(1), 75);
  socket.bufferedAmount = 60 * 32;
  frame(80);
  assert.deepEqual(link.stats(85), { roundTrip: 15, queuedMs: 60, droppedMs: 50 });
  socket.bufferedAmount = 0;
  frame(90);
  assert.equal(new Uint8Array(sent[1])[0], 90);
  assert.equal(link.acknowledge(receipt(2), 110), true);
  assert.equal(link.stats(110).roundTrip, 20);
});
