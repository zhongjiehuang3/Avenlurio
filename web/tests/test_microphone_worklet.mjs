import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const source = readFileSync(new URL("../static/microphone-worklet.js", import.meta.url), "utf8");

function setup(shortFrames = true) {
  const frames = [];
  let Processor;
  const audio = {
    sampleRate: 16000, currentFrame: 0,
    registerProcessor(name, type) { Processor = type; },
    AudioWorkletProcessor: class {
      port = { postMessage(data) { frames.push(data); } };
    },
  };
  vm.runInNewContext(source, audio);
  const processor = new Processor({ processorOptions: { shortFrames, boundedDelivery: true } });
  function feed(samples, acknowledge = true) {
    for (let i = 0; i < samples.length; i += 128) {
      const input = samples.subarray(i, i + 128);
      const count = frames.length;
      assert.ok(processor.process([[input]]));
      audio.currentFrame += input.length;
      if (acknowledge && frames.length !== count) processor.port.onmessage();
    }
  }
  return { feed, processor, frames };
}

const rms = pcm => Math.sqrt(new Int16Array(pcm).reduce((sum, x) => sum + x * x, 0) / (pcm.byteLength / 2)) / 32768;

test("attenuates steady background and passes a soft interruption in its first frame", () => {
  const { feed, frames } = setup();
  const hum = i => 0.004 * Math.sin(2 * Math.PI * 50 * i / 16000);
  feed(Float32Array.from({ length: 16000 }, (_, i) => hum(i)));
  assert.equal(frames.length, 100);
  assert.ok(rms(frames[99].pcm) < 0.001);
  feed(Float32Array.from({ length: 320 }, (_, i) => hum(i) + 0.01 * Math.sin(2 * Math.PI * 420 * i / 16000)));
  assert.ok(rms(frames[100].pcm) > 0.005);
  assert.ok(rms(frames[101].pcm) > 0.005);
  feed(new Float32Array(1600));
  assert.equal(frames.length, 112);
  assert.equal(frames[111].endSample, 17920);
  assert.equal(frames[111].lost, 0);
});

test("a busy main thread cannot accumulate unlimited stale microphone frames", () => {
  const { feed, processor, frames } = setup();
  feed(new Float32Array(16000), false);
  const posted = frames.length;
  assert.ok(posted > 0 && posted <= 8);
  processor.port.onmessage();
  feed(new Float32Array(160), false);
  assert.equal(frames.at(-1).lost, 100 - posted);
  assert.equal(frames.at(-1).endSample, 16160);
});

test("clients without short frame support receive plain 20 ms buffers", () => {
  const { feed, frames } = setup(false);
  feed(new Float32Array(640));
  assert.deepEqual(frames.map(x => x.byteLength), [640, 640]);
});
