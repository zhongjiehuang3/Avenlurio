const format = 'audio/webm; codecs="opus"';
const initialBufferMs = 350;
const maximumBufferMs = 650;
const maximumQueuedBytes = 64 * 1024;
const stallMs = 6500;

export class RemoteAudio {
  constructor(element, streamUrl, unavailable) {
    this.element = element;
    this.streamUrl = streamUrl;
    this.unavailable = unavailable;
  }

  start() {
    if (this.source) return;
    if (!globalThis.MediaSource?.isTypeSupported(format)) {
      this.unavailable("unsupported");
      return;
    }
    const source = new MediaSource();
    this.source = source;
    this.url = URL.createObjectURL(source);
    this.element.src = this.url;
    source.addEventListener("sourceopen", () => this.stream(source), { once: true });
    this.element.play().catch((error) => {
      this.fail(source, error.name === "NotAllowedError" ? "blocked" : undefined);
    });
    this.watchdog = setTimeout(() => this.fail(source), stallMs);
  }

  stream(source) {
    if (this.source !== source) return;
    try {
      const buffer = source.addSourceBuffer(format);
      const socket = new WebSocket(this.streamUrl(), "binary");
      const pending = [];
      let bufferMs = initialBufferMs;
      let buffering = true;
      let played = false;
      let queuedBytes = 0;
      let lastData = performance.now();
      let lastProgress = lastData;
      let playhead = this.element.currentTime;
      socket.binaryType = "arraybuffer";
      this.socket = socket;
      this.playbackEvents = new AbortController();

      const pump = () => {
        if (this.source !== source || buffering || buffer.updating) return;
        try {
          const ranges = buffer.buffered;
          if (ranges.length) {
            const start = ranges.start(ranges.length - 1);
            const end = ranges.end(ranges.length - 1);
            if (this.element.currentTime < start || end - this.element.currentTime > 1.6) {
              this.element.currentTime = Math.max(start, end - bufferMs / 1000);
            }
            if (this.element.currentTime - ranges.start(0) > 7) {
              buffer.remove(0, this.element.currentTime - 3);
              return;
            }
          }
          if (pending.length) {
            const chunk = pending.shift();
            queuedBytes -= chunk.byteLength;
            buffer.appendBuffer(chunk);
          }
        } catch {
          this.fail(source);
        }
      };
      // Hold a few clusters before playback starts or resumes after a stall.
      const prime = () => {
        if (!pending.length || this.bufferTimer !== undefined) return;
        this.bufferTimer = setTimeout(() => {
          this.bufferTimer = undefined;
          buffering = false;
          pump();
        }, bufferMs);
      };
      const playbackListener = { signal: this.playbackEvents.signal };
      this.element.addEventListener("playing", () => { played = true; }, playbackListener);
      this.element.addEventListener("error", () => this.fail(source), playbackListener);
      this.element.addEventListener("waiting", () => {
        if (!played || buffering || this.element.seeking) return;
        bufferMs = Math.min(bufferMs + 100, maximumBufferMs);
        buffering = true;
        prime();
      }, playbackListener);
      socket.onmessage = ({ data }) => {
        if (this.source !== source) return;
        if (!(data instanceof ArrayBuffer) || !data.byteLength ||
            queuedBytes + data.byteLength > maximumQueuedBytes || pending.length >= 64) {
          this.fail(source);
          return;
        }
        lastData = performance.now();
        queuedBytes += data.byteLength;
        pending.push(data);
        if (buffering) prime();
        else pump();
      };
      socket.onerror = socket.onclose = () => this.fail(source);
      buffer.addEventListener("updateend", pump);
      buffer.addEventListener("error", () => this.fail(source));
      clearTimeout(this.watchdog);
      this.watchdog = setInterval(() => {
        const now = performance.now();
        const currentTime = this.element.currentTime;
        if (currentTime !== playhead || document.hidden) {
          playhead = currentTime;
          lastProgress = now;
        }
        if (now - lastData > stallMs || now - lastProgress > stallMs) this.fail(source);
      }, 1000);
    } catch {
      this.fail(source);
    }
  }

  fail(source, reason) {
    if (this.source !== source) return;
    this.stop();
    this.unavailable(reason);
  }

  stop() {
    if (!this.source) return;
    this.source = null;
    clearInterval(this.watchdog);
    clearTimeout(this.bufferTimer);
    this.bufferTimer = undefined;
    this.playbackEvents?.abort();
    this.socket?.close();
    this.socket = null;
    this.element.pause();
    this.element.removeAttribute("src");
    this.element.load();
    URL.revokeObjectURL(this.url);
  }
}
