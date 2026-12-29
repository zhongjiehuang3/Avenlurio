const format = 'audio/webm; codecs="opus"';
const initialBufferMs = 220;
const duplexBufferMs = 285;
const maximumBufferMs = 680;
const maximumQueuedBytes = 192 * 1024;
const stallMs = 6500;

// Increase the safety margin on late bursts and let it decay on stable
// links. Hysteresis avoids repeated rate changes around the target.
export class Playout {
  target = initialBufferMs;
  rate = 1;
  lastBurst = -Infinity;
  lastAdjustment = 0;
  jitter = 0;

  late(now, gap) {
    // Compare successive inter-arrival times, independent of bitrate. A
    // WebM cluster can span several writes, so cap individual observations.
    if (this.previousGap !== undefined) {
      const variation = Math.min(60, Math.abs(gap - this.previousGap));
      this.jitter += (variation - this.jitter) / 8;
    }
    this.previousGap = gap;
    if (gap < 120) return;
    this.target = Math.min(maximumBufferMs, Math.max(this.target, gap * 1.75 + 80));
    this.lastBurst = now;
  }

  adjust(now, ahead, duplex) {
    const floor = duplex ? duplexBufferMs : initialBufferMs;
    if (now - this.lastAdjustment < 250) return this.rate;
    const elapsed = Math.min(1000, now - this.lastAdjustment);
    this.lastAdjustment = now;
    if (now - this.lastBurst > 8000) this.target -= elapsed * 0.018;
    const margin = Math.min(150, Math.max(0, this.jitter - 5) * 12);
    this.target = Math.max(floor + margin, this.target);
    const error = ahead - this.target;
    if (error > 800) this.rate = 1.08;
    else if (error > 180 || (this.rate > 1 && error > 70)) this.rate = 1.04;
    else if (error < -70 || (this.rate < 1 && error < -25)) this.rate = 0.95;
    else this.rate = 1;
    return this.rate;
  }
}

function currentRange(ranges, time) {
  for (let i = 0; i < ranges.length; i++) {
    if (ranges.end(i) > time) return { start: ranges.start(i), end: ranges.end(i) };
  }
  return null;
}

export class RemoteAudio {
  constructor(element, streamUrl, unavailable) {
    this.element = element;
    this.streamUrl = streamUrl;
    this.unavailable = unavailable;
  }

  setDuplex(active) {
    this.duplex = active;
  }

  stats() {
    if (!this.source) return null;
    const time = this.element.currentTime;
    const range = currentRange(this.element.buffered, time);
    const ahead = range && range.start <= time + 0.01 ? range.end - time : 0;
    return { bufferMs: Math.round(ahead * 1000), stalls: this.stalls };
  }

  start() {
    if (this.source) return;
    if (!globalThis.MediaSource?.isTypeSupported(format)) {
      this.unavailable("unsupported");
      return;
    }
    const source = new MediaSource();
    this.stalls = 0;
    this.element.preservesPitch = true;
    this.source = source;
    this.url = URL.createObjectURL(source);
    this.element.src = this.url;
    source.addEventListener("sourceopen", () => this.stream(source), { once: true });
    this.element.play().catch((error) => {
      this.fail(source, error.name === "NotAllowedError" ? "blocked" : undefined);
    });
    this.watchdog = setTimeout(() => this.fail(source), stallMs);
  }

  async stream(source) {
    if (this.source !== source) return;
    try {
      const buffer = source.addSourceBuffer(format);
      const link = this.streamUrl();
      const open = typeof link === "string" ? () => new WebSocket(link, "binary") : await link;
      if (!open || this.source !== source) return;
      const socket = open();
      if (!socket) return this.fail(source);
      const pending = [];
      const playout = new Playout();
      let primed = false;
      let played = false;
      let waiting = false;
      let queuedBytes = 0;
      let lastData = performance.now();
      let lastProgress = lastData;
      let playhead = this.element.currentTime;
      socket.binaryType = "arraybuffer";
      this.socket = socket;
      this.playbackEvents = new AbortController();

      const pump = () => {
        if (this.source !== source || !primed || buffer.updating) return;
        try {
          const ranges = buffer.buffered;
          if (ranges.length) {
            const time = this.element.currentTime;
            const range = currentRange(ranges, time);
            if (range && !this.element.seeking) {
              // Only cross a real timestamp hole. Never seek over speech
              // just because a delayed WebSocket burst arrived together.
              if (range.start > time + 0.01 && (waiting || !played)) {
                this.element.currentTime = range.start;
              } else if (played && !waiting && !pending.length) {
                const rate = playout.adjust(performance.now(), (range.end - time) * 1000, this.duplex);
                if (rate !== this.element.playbackRate) this.element.playbackRate = rate;
              }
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
      const playbackListener = { signal: this.playbackEvents.signal };
      this.element.addEventListener("playing", () => {
        played = true;
        waiting = false;
      }, playbackListener);
      this.element.addEventListener("error", () => this.fail(source), playbackListener);
      this.element.addEventListener("waiting", () => {
        if (!played || waiting || this.element.seeking) return;
        this.stalls++;
        waiting = true;
        playout.late(performance.now(), maximumBufferMs);
        // Let the decoder resume as soon as a late batch arrives.
        pump();
      }, playbackListener);
      socket.onmessage = ({ data }) => {
        if (this.source !== source) return;
        if (!(data instanceof ArrayBuffer) || !data.byteLength ||
            queuedBytes + data.byteLength > maximumQueuedBytes || pending.length >= 256) {
          this.fail(source);
          return;
        }
        const now = performance.now();
        if (pending.length || primed) playout.late(now, now - lastData);
        lastData = now;
        queuedBytes += data.byteLength;
        pending.push(data);
        if (primed) pump();
        else if (this.bufferTimer === undefined) {
          this.bufferTimer = setTimeout(() => {
            this.bufferTimer = undefined;
            primed = true;
            pump();
          }, this.duplex ? duplexBufferMs : initialBufferMs);
        }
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
    this.element.playbackRate = 1;
    this.element.removeAttribute("src");
    this.element.load();
    URL.revokeObjectURL(this.url);
  }
}
