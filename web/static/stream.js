import { t } from "./language.js";
export const normalPixels = 854 * 480;

export function watchVideo(view, label, stalled) {
  // Count completed canvas updates. Receiving bytes does not guarantee that
  // the local H.264 decoder actually produced an image.
  let frames = 0;
  let lastFrame = performance.now();
  let previous = lastFrame;
  const frame = () => {
    frames++;
    lastFrame = performance.now();
  };
  const reset = () => {
    frames = 0;
    previous = lastFrame = performance.now();
  };
  label.textContent = t("Video mode · Receiving frames");
  label.hidden = false;
  view.addEventListener("videoframe", frame);
  document.addEventListener("visibilitychange", reset);
  const timer = setInterval(() => {
    if (document.hidden) return;
    const now = performance.now();
    if (now - lastFrame >= 8000) {
      clearInterval(timer);
      stalled();
      return;
    }
    const fps = Math.round(frames * 1000 / Math.max(1, now - previous));
    label.textContent = t("Video mode · {0} fps", fps);
    previous = now;
    frames = 0;
  }, 1000);
  return () => {
    clearInterval(timer);
    view.removeEventListener("videoframe", frame);
    document.removeEventListener("visibilitychange", reset);
    label.hidden = true;
  };
}

export function reducedPixels(width, height) {
  if (!(width > 0 && height > 0)) return normalPixels;
  // Leave room for the Chrome window on portrait or very wide displays.
  const aspect = width / height;
  return Math.min(normalPixels, Math.max(540 * 300, 500 ** 2 / aspect, 270 ** 2 * aspect));
}

export function watchDisplay(view, display, label, limited) {
  if (!view.probeDisplay) return () => {};
  let slowSamples = 0;
  let ignorePending = false;
  const report = (ms) => {
    label.textContent = (ms === undefined ? t("Measuring display latency") : t("Display round trip: {0} ms", Math.round(ms))) +
      (limited ? t(" · Low bandwidth") : "");
    label.hidden = false;
  };
  const sample = ({ detail: ms }) => {
    if (document.hidden || ignorePending) {
      ignorePending = false;
      return;
    }
    slowSamples = ms >= 200 ? slowSamples + 1 : 0;
    // Change at most once per connection to avoid moving the target under a
    // pointer each time the link fluctuates. Re-evaluate on the next connect.
    if (!limited && (slowSamples >= 2 || ms >= 1200)) {
      limited = true;
      view.limitDisplay(reducedPixels(display.clientWidth, display.clientHeight));
    }
    report(ms);
  };
  const probe = () => {
    if (!document.hidden) view.probeDisplay();
  };
  const visibility = () => {
    if (document.hidden) {
      slowSamples = 0;
      ignorePending = true;
    } else probe();
  };
  report();
  view.addEventListener("displaylatency", sample);
  document.addEventListener("visibilitychange", visibility);
  const timer = setInterval(probe, 3000);
  return () => {
    clearInterval(timer);
    view.removeEventListener("displaylatency", sample);
    document.removeEventListener("visibilitychange", visibility);
    label.hidden = true;
  };
}
