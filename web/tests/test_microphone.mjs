import assert from "node:assert/strict";
import test from "node:test";
import { RemoteMicrophone } from "../static/microphone.js";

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
      assert.equal(requested.channelCount.ideal, 1);
      assert.equal(nodeOptions.numberOfOutputs, 0);
      assert.deepEqual(constraints, mode === "unsupported" ? [] : ["all"]);
      assert.deepEqual(notices, []);
    } finally {
      mic.stop();
    }
  }
});
