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

// Keep the desktop within the motion encoder's source limit when switching modes.
export function displayProfile(node, video, choice, probeMs) {
  if (node === "jp" && !video) {
    const smooth = choice === "smooth";
    return {
      pixels: smooth ? 960 * 540 : 1280 * 720,
      quality: smooth ? 4 : choice === "sharp" ? 8 : 6,
      adaptive: !smooth && choice !== "sharp",
      limited: false,
    };
  }
  const limited = !video && probeMs >= 1500;
  return { pixels: normalPixels, quality: limited ? 0 : 1, limited };
}

export function watchDisplay(view, display, label, limited, profile) {
  if (!view.probeDisplay) return () => {};
  let slowSamples = 0;
  let fastSamples = 0;
  let baseline = Infinity;
  let reduced = false;
  let ignorePending = false;
  const report = (ms) => {
    label.textContent = (ms === undefined ? t("Measuring display latency") : t("Display round trip: {0} ms", Math.round(ms))) +
      (limited ? t(" · Low bandwidth") : reduced ? t(" · Reduced image quality") : "");
    label.hidden = false;
  };
  const sample = ({ detail: ms }) => {
    if (document.hidden || ignorePending) {
      ignorePending = false;
      return;
    }
    // An intercontinental RTT is not a bandwidth measurement. During sustained
    // queuing, adjust JPEG quality without resizing or disabling server push.
    if (profile?.adaptive !== undefined) {
      if (profile.adaptive && Number.isFinite(ms) && ms > 0) {
        baseline = Math.min(baseline, ms, 600);
        slowSamples = ms >= Math.max(650, baseline + 350) ? slowSamples + 1 : 0;
        fastSamples = ms <= Math.max(450, baseline + 200) ? fastSamples + 1 : 0;
        if (!reduced && slowSamples >= 3) {
          view.qualityLevel = 3;
          reduced = true;
        } else if (reduced && fastSamples >= 3) {
          view.qualityLevel = profile.quality;
          reduced = false;
        }
      }
      report(ms);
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
      slowSamples = fastSamples = 0;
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
