const samplesPerFrame = sampleRate / 50;
const maximumOutstandingFrames = 4;

class MicrophoneProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    this.frame = new DataView(new ArrayBuffer(samplesPerFrame * 2));
    this.offset = 0;
    this.credits = Infinity;
    if (options.processorOptions?.boundedDelivery) {
      this.credits = maximumOutstandingFrames;
      this.port.onmessage = () => {
        this.credits = Math.min(this.credits + 1, maximumOutstandingFrames);
      };
    }
  }

  process(inputs) {
    const channel = inputs[0]?.[0];
    if (!channel) return true;
    for (const sample of channel) {
      const clamped = Math.max(-1, Math.min(1, sample));
      this.frame.setInt16(this.offset * 2, clamped * (clamped < 0 ? 32768 : 32767), true);
      if (++this.offset === samplesPerFrame) {
        if (this.credits > 0) {
          this.credits -= 1;
          const { buffer } = this.frame;
          this.port.postMessage(buffer, [buffer]);
          this.frame = new DataView(new ArrayBuffer(samplesPerFrame * 2));
        }
        this.offset = 0;
      }
    }
    return true;
  }
}

registerProcessor("ave-microphone", MicrophoneProcessor);
