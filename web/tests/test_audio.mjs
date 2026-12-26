import assert from "node:assert/strict";
import test from "node:test";
import { Playout, RemoteAudio } from "../static/audio.js";

test("duplex playback builds a margin after late bursts and recovers on a stable link", () => {
  const player = new Playout();
  assert.equal(player.adjust(250, 220, false), 1);
  player.adjust(500, 285, true);
  assert.equal(player.target, 285);
  player.late(600, 1950);
  assert.equal(player.target, 680);
  assert.equal(player.adjust(750, 180, true), 0.95);
  // No abrupt rate reversal for another chunk in the same batch.
  assert.equal(player.adjust(775, 2000, true), 0.95);
  assert.equal(player.adjust(1000, 2000, true), 1.08);
  assert.equal(player.adjust(1250, 810, true), 1.04);
  assert.equal(player.adjust(1500, 720, true), 1);
  for (let now = 1600; now < 40000; now += 40) {
    player.late(now, 40);
    player.adjust(now, 285, true);
  }
  assert.equal(player.target, 285);
  assert.equal(player.rate, 1);
});

test("late speech is retained, real holes can be crossed, and stalls count once", t => {
  const originalSocket = globalThis.WebSocket;
  const ranges = { length: 1, start: () => 0, end: () => 5 };
  const media = Object.assign(new EventTarget(), {
    currentTime: 1, buffered: ranges, playbackRate: 1, play: async () => {},
    pause() {}, removeAttribute() {}, load() {},
  });
  const buffer = Object.assign(new EventTarget(), { buffered: ranges, appendBuffer() {} });
  globalThis.MediaSource = class extends EventTarget {
    static isTypeSupported() { return true; }
    addSourceBuffer() { return buffer; }
  };
  globalThis.WebSocket = class { close() {} };
  t.mock.method(URL, "createObjectURL", () => "blob:test");
  t.mock.method(URL, "revokeObjectURL", () => {});
  let prime;
  t.mock.method(globalThis, "setTimeout", callback => { prime = callback; return 1; });
  const failures = [];
  const audio = new RemoteAudio(media, () => "ws://localhost/", () => failures.push(1));
  t.after(() => {
    audio.stop();
    delete globalThis.MediaSource;
    globalThis.WebSocket = originalSocket;
  });
  audio.start();
  audio.source.dispatchEvent(new Event("sourceopen"));
  const socket = audio.socket;
  socket.onmessage({ data: new ArrayBuffer(100) });
  prime();
  media.dispatchEvent(new Event("playing"));
  buffer.dispatchEvent(new Event("updateend"));
  assert.equal(media.currentTime, 1);
  assert.deepEqual(audio.stats(), { bufferMs: 4000, stalls: 0 });
  ranges.start = () => 2;
  media.dispatchEvent(new Event("waiting"));
  media.dispatchEvent(new Event("waiting"));
  assert.equal(media.currentTime, 2);
  assert.deepEqual(audio.stats(), { bufferMs: 3000, stalls: 1 });
  audio.stop();
  assert.equal(media.playbackRate, 1);
  assert.equal(audio.stats(), null);
  audio.start();
  socket.onclose();
  media.dispatchEvent(new Event("waiting"));
  assert.equal(audio.stats().stalls, 0);
  assert.deepEqual(failures, []);
});
