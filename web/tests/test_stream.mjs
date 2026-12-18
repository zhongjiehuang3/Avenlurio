import assert from "node:assert/strict";
import test from "node:test";
import { normalPixels, reducedPixels, watchDisplay, watchVideo } from "../static/stream.js";

test("only a visible video that stops rendering falls back", t => {
  globalThis.document = Object.assign(new EventTarget(), { hidden: false });
  let now = 0,
    tick,
    failures = 0;
  t.mock.method(performance, "now", () => now);
  t.mock.method(globalThis, "setInterval", fn => {
    tick = fn;
    return 7;
  });
  t.mock.method(globalThis, "clearInterval", () => {});
  const view = new EventTarget();
  const label = {};
  const stop = watchVideo(view, label, () => failures++);
  t.after(() => {
    stop();
    delete globalThis.document;
  });
  for (let i = 0; i < 11; i++) view.dispatchEvent(new Event("videoframe"));
  now = 1000;
  tick();
  assert.match(label.textContent, /11 fps/);
  document.hidden = true;
  now += 16000;
  tick();
  document.hidden = false;
  document.dispatchEvent(new Event("visibilitychange"));
  now += 7000;
  tick();
  assert.equal(failures, 0);
  view.dispatchEvent(new Event("videoframe"));
  now += 8000;
  tick();
  assert.equal(failures, 1);
  stop();
  assert.equal(label.hidden, true);
});

test("limit a desktop stream without squeezing a narrow window further", () => {
  assert.equal(reducedPixels(1600, 900), 540 * 300);
  // Wide laptop viewport after the Edge and Ave toolbars are accounted for.
  const aspect = 1432 / 640;
  const budget = reducedPixels(1432, 640);
  assert.ok(budget < 640 * 360);
  assert.ok(Math.sqrt(budget / aspect) >= 270);
  assert.equal(reducedPixels(640, 640), 500 * 500);
  assert.equal(reducedPixels(360, 720), normalPixels);
  assert.equal(reducedPixels(0, 0), normalPixels);
});

function watch(t, limited = false) {
  const view = new EventTarget();
  const label = {};
  const display = { clientWidth: 1080, clientHeight: 608 };
  globalThis.document = Object.assign(new EventTarget(), { hidden: false });
  const changes = [];
  view.probeDisplay = () => {};
  view.limitDisplay = pixels => changes.push(pixels);
  const stop = watchDisplay(view, display, label, limited);
  t.after(() => {
    stop();
    delete globalThis.document;
  });
  const sample = ms =>
    view.dispatchEvent(Object.assign(new Event("displaylatency"), { detail: ms }));
  return { sample, changes, label, stop };
}

test("one latency spike does not resize, sustained delay does so only once", t => {
  const { sample, changes, label, stop } = watch(t);
  [32, 245, 44, 262].forEach(sample);
  assert.deepEqual(changes, []);
  [290, 521, 305, 86, 1530].forEach(sample);
  assert.deepEqual(changes, [540 * 300]);
  assert.match(label.textContent, /1530 ms.*Low bandwidth/);
  stop();
  sample(500);
  assert.equal(label.hidden, true);
});

test("a late reply while Edge is hidden cannot downgrade the stream", t => {
  const { sample, changes } = watch(t);
  sample(210);
  document.hidden = true;
  document.dispatchEvent(new Event("visibilitychange"));
  document.hidden = false;
  document.dispatchEvent(new Event("visibilitychange"));
  sample(3000);
  assert.deepEqual(changes, []);
  sample(1800);
  assert.deepEqual(changes, [540 * 300]);
});

test("a slow route starts in request mode without a second resize", t => {
  const { sample, changes, label } = watch(t, true);
  [287, 302, 1924].forEach(sample);
  assert.deepEqual(changes, []);
  assert.match(label.textContent, /Low bandwidth/);
});
