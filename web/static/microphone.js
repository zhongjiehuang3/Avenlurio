import { t } from "./language.js";
const sampleRate = 16000;
const worklet = new URL("./microphone-worklet.js", import.meta.url);
const reconnectDelays = [500, 1500, 3000, 6000, 8000];
const maximumBufferedBytes = 5 * sampleRate / 50 * 2;
const stallMs = 6000;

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
      const capture = navigator.mediaDevices.getUserMedia({
        audio: { channelCount: { ideal: 1 }, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      }).then(async (stream) => {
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
              echoCancellation: { exact: "all" }, channelCount: { ideal: 1 },
              noiseSuppression: true, autoGainControl: true,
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
        processorOptions: { boundedDelivery: true },
      });
      node.port.onmessage = ({ data }) => {
        if (this.session !== session) return;
        node.port.postMessage(null);
        session.lastCapture = performance.now();
        const socket = session.socket;
        if (!session.paused && socket?.readyState === WebSocket.OPEN &&
            socket.bufferedAmount + data.byteLength <= maximumBufferedBytes) {
          socket.send(data);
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

  connect(session) {
    if (this.session !== session || session.paused || session.socket) return;
    const socket = session.socket = new WebSocket(this.streamUrl(), "binary");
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
      let lastAcknowledged = session.acknowledgements ? openedAt : undefined;
      socket.addEventListener("message", ({ data }) => {
        if (session.socket === socket && data instanceof ArrayBuffer &&
            data.byteLength === 1 && new Uint8Array(data)[0] === 1) {
          session.acknowledgements = true;
          lastAcknowledged = performance.now();
        }
      });
      session.watchdog = setInterval(() => {
        const now = performance.now();
        if (now - session.lastCapture > stallMs) {
          session.context.resume().catch(() => {});
          dropped();
        } else if (lastAcknowledged !== undefined && now - lastAcknowledged > stallMs) {
          dropped();
        } else if (now - openedAt >= 10000) {
          session.retries = 0;
        }
      }, 1000);
      this.update("active");
    });
  }

  closeConnection(session) {
    clearTimeout(session.deadline);
    clearTimeout(session.retry);
    clearInterval(session.watchdog);
    const socket = session.socket;
    session.socket = null;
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
