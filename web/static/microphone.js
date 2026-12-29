import { t } from "./language.js";
const sampleRate = 16000;
const worklet = new URL("./microphone-worklet.js", import.meta.url);
const reconnectDelays = [500, 1500, 3000, 6000, 8000];
const bytesPerMs = sampleRate * 2 / 1000;
const queueLimitMs = 60;
const stallMs = 6000;
const captureOptions = {
  channelCount: { ideal: 1 }, latency: { ideal: 0.01 },
  echoCancellation: true, noiseSuppression: true, autoGainControl: true,
};

// A fresh link per socket keeps sequence numbers and partial frames local to
// that connection. Timestamps never leave the browser.
export class MicrophoneLink {
  sent = 0;
  confirmed = 0;
  droppedMs = 0;
  times = new Float64Array(1024);

  constructor(socket) {
    this.socket = socket;
  }

  push({ pcm, endSample, lost }, currentTime, now) {
    this.droppedMs += lost * 10;
    const stale = currentTime - endSample / sampleRate > queueLimitMs / 1000;
    if (lost || stale) {
      if (this.half) this.droppedMs += 10;
      this.half = null;
      if (stale) {
        this.droppedMs += 10;
        return;
      }
    }
    // Pair 10 ms frames until the server advertises numbered receipts.
    if (this.half) {
      const pair = new Uint8Array(pcm.byteLength * 2);
      pair.set(new Uint8Array(this.half));
      pair.set(new Uint8Array(pcm), pcm.byteLength);
      pcm = pair.buffer;
      this.half = null;
    } else if (!this.confirmed) {
      this.half = pcm;
      return;
    }
    if (this.socket.bufferedAmount + pcm.byteLength > queueLimitMs * bytesPerMs) {
      this.droppedMs += pcm.byteLength / bytesPerMs;
      return;
    }
    this.socket.send(pcm);
    this.sent++;
    this.times[this.sent % this.times.length] = now;
  }

  acknowledge(data, now) {
    if (!(data instanceof ArrayBuffer)) return false;
    const view = new DataView(data);
    if (data.byteLength === 1) return view.getUint8(0) === 1;
    if (data.byteLength !== 5 || view.getUint8(0) !== 2) return false;
    const index = view.getUint32(1);
    if (index <= this.confirmed || index > this.sent || this.sent - index >= this.times.length) return false;
    this.confirmed = index;
    this.receivedAt = now;
    this.roundTrip = Math.round(now - this.times[index % this.times.length]);
    return true;
  }

  stats(now) {
    return {
      roundTrip: now - this.receivedAt < 2500 ? this.roundTrip : null,
      queuedMs: Math.ceil(this.socket.bufferedAmount / bytesPerMs) + (this.half ? 10 : 0),
      droppedMs: this.droppedMs,
    };
  }
}

export class RemoteMicrophone {
  constructor(streamUrl, update, notice) {
    this.streamUrl = streamUrl;
    this.update = update;
    this.notice = notice;
  }

  toggle() {
    if (this.session) this.stop();
    else this.start();
  }

  stats() {
    return this.session?.link?.stats(performance.now()) ?? null;
  }

  async start() {
    if (!navigator.mediaDevices?.getUserMedia || !globalThis.AudioWorkletNode) {
      this.notice(t("Microphone access is unavailable in this browser."));
      return;
    }
    const session = { retries: 0 };
    this.session = session;
    this.update("starting");
    try {
      const context = session.context = new AudioContext({ sampleRate, latencyHint: "interactive" });
      if (context.sampleRate !== sampleRate) throw new Error("Microphone sample rate is unavailable");
      const capture = navigator.mediaDevices.getUserMedia({ audio: captureOptions }).then(async (stream) => {
        if (this.session !== session) {
          stream.getTracks().forEach((track) => track.stop());
          return;
        }
        session.stream = stream;
        for (const track of stream.getAudioTracks()) {
          track.enabled = !session.paused;
          // The reply is HTML audio. WebRTC-only cancellation may miss it.
          const modes = track.getCapabilities?.().echoCancellation;
          if (Array.isArray(modes) && modes.includes("all")) {
            await track.applyConstraints({
              ...captureOptions, echoCancellation: { exact: "all" },
            }).catch(() => {}); // Keep the original native echo canceller.
          }
        }
      });
      await Promise.all([context.resume(), context.audioWorklet.addModule(worklet), capture]);
      if (this.session !== session) return;

      const node = session.node = new AudioWorkletNode(context, "ave-microphone", {
        // Capture only. Do not open a second, silent speaker path at 16 kHz.
        numberOfOutputs: 0,
        channelCount: 1,
        channelCountMode: "explicit",
        processorOptions: { boundedDelivery: true, shortFrames: true },
      });
      node.port.onmessage = ({ data }) => {
        if (this.session !== session) return;
        node.port.postMessage(null);
        session.lastCapture = performance.now();
        if (!session.paused && session.socket?.readyState === WebSocket.OPEN) {
          session.link?.push(data, context.currentTime, session.lastCapture);
        }
      };
      node.addEventListener("processorerror", () => this.fail(session, t("Local microphone processing stopped. Enable the microphone again.")));
      const source = session.source = context.createMediaStreamSource(session.stream);
      source.connect(node);
      for (const track of session.stream.getAudioTracks()) {
        track.addEventListener("ended", () => this.fail(session, t("The local microphone stopped. Check the device and enable it again.")));
      }
      this.connect(session);
    } catch (error) {
      this.fail(session, error.name === "NotAllowedError"
        ? t("Allow microphone access for Ave in your local browser.") : t("Cannot start the microphone. Check your local microphone settings."));
    }
  }

  async connect(session) {
    if (this.session !== session || session.paused || session.socket) return;
    const attempt = session.attempt = {};
    const link = this.streamUrl();
    const open = typeof link === "string" ? () => new WebSocket(link, "binary") : await link;
    if (!open || this.session !== session || session.paused || session.attempt !== attempt) return;
    const socket = session.socket = open();
    if (!socket) return;
    socket.binaryType = "arraybuffer";
    const dropped = () => {
      if (this.session !== session || session.socket !== socket) return;
      this.closeConnection(session);
      const delay = reconnectDelays[session.retries];
      session.retries = Math.min(session.retries + 1, reconnectDelays.length - 1);
      this.update("retrying");
      session.retry = setTimeout(() => this.connect(session), delay);
    };
    session.deadline = setTimeout(dropped, 8000);
    socket.addEventListener("error", dropped);
    socket.addEventListener("close", dropped);
    socket.addEventListener("open", () => {
      if (this.session !== session || session.socket !== socket) return;
      clearTimeout(session.deadline);
      const openedAt = performance.now();
      session.lastCapture = openedAt;
      const link = session.link = new MicrophoneLink(socket);
      let lastAcknowledged = openedAt;
      socket.addEventListener("message", ({ data }) => {
        const now = performance.now();
        if (session.socket === socket && link.acknowledge(data, now)) lastAcknowledged = now;
      });
      session.watchdog = setInterval(() => {
        const now = performance.now();
        if (now - session.lastCapture > stallMs) {
          session.context.resume().catch(() => {});
          dropped();
        } else if (now - lastAcknowledged > stallMs) {
          dropped();
        } else if (now - openedAt >= 10000) {
          session.retries = 0;
        }
      }, 1000);
      this.update("active");
    });
  }

  closeConnection(session) {
    session.attempt = undefined;
    clearTimeout(session.deadline);
    clearTimeout(session.retry);
    clearInterval(session.watchdog);
    const socket = session.socket;
    session.socket = null;
    session.link = null;
    socket?.close();
  }

  pauseConnection() {
    const session = this.session;
    if (!session || session.paused) return;
    session.paused = true;
    for (const track of session.stream?.getAudioTracks() ?? []) track.enabled = false;
    this.closeConnection(session);
    this.update("retrying");
  }

  resumeConnection() {
    const session = this.session;
    if (!session?.paused) return;
    session.paused = false;
    session.retries = 0;
    for (const track of session.stream?.getAudioTracks() ?? []) track.enabled = true;
    if (session.node) this.connect(session);
  }

  fail(session, message) {
    if (this.session !== session) return;
    this.stop();
    this.notice(message);
  }

  stop() {
    const session = this.session;
    if (!session) return;
    this.session = null;
    this.closeConnection(session);
    session.stream?.getTracks().forEach((track) => track.stop());
    session.source?.disconnect();
    session.node?.disconnect();
    session.node?.port.close();
    session.context?.close().catch(() => {});
    this.update("off");
  }
}
