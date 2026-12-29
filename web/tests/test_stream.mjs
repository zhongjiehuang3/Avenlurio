import assert from "node:assert/strict";
import test from "node:test";
import { displayProfile, normalPixels, reducedPixels, watchDisplay, watchVideo } from "../static/stream.js";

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

function watch(t, limited = false, profile) {
  const view = new EventTarget();
  const label = {};
  const display = { clientWidth: 1080, clientHeight: 608 };
  globalThis.document = Object.assign(new EventTarget(), { hidden: false });
  const changes = [];
  view.probeDisplay = () => {};
  view.limitDisplay = pixels => changes.push(pixels);
  const stop = watchDisplay(view, display, label, limited, profile);
  t.after(() => {
    stop();
    delete globalThis.document;
  });
  const sample = ms =>
    view.dispatchEvent(Object.assign(new Event("displaylatency"), { detail: ms }));
  return { sample, changes, label, stop, view };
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

test("Japan keeps readable text and server push on a steady 273 ms path", t => {
  const profile = displayProfile("jp", false, "auto", 1600);
  assert.equal(profile.pixels, 1280 * 720);
  assert.equal(profile.limited, false);
  const { sample, changes, label, view } = watch(t, false, profile);
  view.qualityLevel = profile.quality;
  [273, 273, 258, 1500, 310, 273].forEach(sample);
  assert.equal(view.qualityLevel, 6);
  assert.doesNotMatch(label.textContent, /Low bandwidth/);
  [780, 900, 880].forEach(sample);
  assert.equal(view.qualityLevel, 3);
  [273, 280, 300].forEach(sample);
  assert.equal(view.qualityLevel, 6);
  assert.deepEqual(changes, []);
});

test("Japan manual quality choices remain fixed and other routes preserve their policy", t => {
  const sharp = displayProfile("jp", false, "sharp");
  const { sample, changes, view } = watch(t, false, sharp);
  view.qualityLevel = sharp.quality;
  [221, 1202, 1220, 1500, 300].forEach(sample);
  assert.equal(view.qualityLevel, 8);
  assert.deepEqual(changes, []);
  assert.equal(displayProfile("jp", false, "smooth").pixels, 960 * 540);
  assert.equal(displayProfile("jp", true, "sharp").pixels, normalPixels);
  assert.equal(displayProfile("uk", false, "auto", 1800).limited, true);
  assert.equal(displayProfile("de", false, "auto", 240).pixels, normalPixels);
});
