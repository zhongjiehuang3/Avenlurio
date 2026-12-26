class MicrophoneProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    this.fast = Boolean(options.processorOptions?.shortFrames);
    this.frame = new Float32Array(sampleRate / (this.fast ? 100 : 50));
    this.offset = 0;
    this.credits = Infinity;
    this.lost = 0;
    if (options.processorOptions?.boundedDelivery) {
      // Allow one short UI stall. The sender also checks actual audio age.
      const maximumOutstandingFrames = this.fast ? 8 : 4;
      this.credits = maximumOutstandingFrames;
      this.port.onmessage = () => {
        this.credits = Math.min(this.credits + 1, maximumOutstandingFrames);
      };
    }

    // Second-order Butterworth high-pass removes low-frequency rumble.
    const k = Math.tan(Math.PI * 75 / sampleRate);
    this.b = 1 / (1 + Math.SQRT2 * k + k * k);
    this.a1 = 2 * (k * k - 1) * this.b;
    this.a2 = (1 - Math.SQRT2 * k + k * k) * this.b;
    this.z1 = this.z2 = this.energy = 0;
    this.floor = 0.002;
    this.gain = 1;
    this.hold = 0;
  }

  deliver(endSample) {
    const level = Math.sqrt(this.energy / this.frame.length);
    // Follow quiet surroundings slowly upwards, quickly downwards. A loud
    // reply or a nearby speaker must not raise the threshold for soft speech.
    if (level < 0.007) {
      this.floor += (Math.min(level, 0.004) - this.floor) * (level < this.floor ? 0.12 : 0.012);
    }
    const noise = Math.max(0.0002, this.floor);
    const presence = Math.max(0, Math.min(1, (level / noise - 1.16) / 0.42));
    // Preserve consonants and brief pauses without adding any lookahead.
    if (presence >= 0.95) this.hold = this.fast ? 10 : 5;
    else if (this.hold) this.hold--;
    const target = this.hold || this.floor < 0.0002 ? 1 : 0.4 + 0.6 * presence;
    // Open within the current frame. Never mute the mic or wait for a
    // turn boundary. Silence keeps flowing even while the speaker is on.
    const gain = target >= this.gain ? target : this.gain + (target - this.gain) * 0.35;
    if (this.credits > 0) {
      this.credits--;
      const pcm = new ArrayBuffer(this.frame.length * 2);
      const view = new DataView(pcm);
      const ramp = gain > this.gain ? 16 : this.frame.length;
      for (let i = 0; i < this.frame.length; i++) {
        const scale = this.gain + (gain - this.gain) * Math.min(1, (i + 1) / ramp);
        const sample = Math.max(-1, Math.min(1, this.frame[i] * scale));
        view.setInt16(i * 2, sample * (sample < 0 ? 32768 : 32767), true);
      }
      this.port.postMessage(this.fast ? { pcm, endSample, lost: this.lost } : pcm, [pcm]);
      this.lost = 0;
    } else {
      this.lost++;
    }
    this.gain = gain;
    this.offset = this.energy = 0;
  }

  process(inputs) {
    const channel = inputs[0]?.[0];
    if (!channel) return true;
    for (let i = 0; i < channel.length; i++) {
      const x = channel[i] * this.b;
      const y = x + this.z1;
      this.z1 = this.z2 - 2 * x - this.a1 * y;
      this.z2 = x - this.a2 * y;
      this.frame[this.offset++] = y;
      this.energy += y * y;
      if (this.offset === this.frame.length) this.deliver(currentFrame + i + 1);
    }
    return true;
  }
}

registerProcessor("ave-microphone", MicrophoneProcessor);
