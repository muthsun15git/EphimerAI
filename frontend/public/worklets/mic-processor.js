// Captures microphone audio, resamples to 16 kHz mono PCM16, and posts
// 20 ms frames (320 samples) plus their RMS level to the main thread.
class MicProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    this.targetRate = (options.processorOptions && options.processorOptions.targetRate) || 16000;
    this.step = sampleRate / this.targetRate; // input samples per output sample
    this.pos = 0; // fractional read position into `pending`
    this.pending = new Float32Array(0);
    this.frame = new Int16Array(320);
    this.filled = 0;
    this.sumSquares = 0;
  }

  process(inputs) {
    const input = inputs[0] && inputs[0][0];
    if (!input) return true;

    const merged = new Float32Array(this.pending.length + input.length);
    merged.set(this.pending);
    merged.set(input, this.pending.length);

    let pos = this.pos;
    while (pos + 1 < merged.length) {
      const i = Math.floor(pos);
      const frac = pos - i;
      const sample = merged[i] * (1 - frac) + merged[i + 1] * frac;
      const clamped = Math.max(-1, Math.min(1, sample));
      this.frame[this.filled++] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;
      this.sumSquares += clamped * clamped;
      if (this.filled === this.frame.length) {
        const rms = Math.sqrt(this.sumSquares / this.frame.length);
        const out = this.frame.slice(0);
        this.port.postMessage({ pcm: out, rms }, [out.buffer]);
        this.filled = 0;
        this.sumSquares = 0;
      }
      pos += this.step;
    }
    const keepFrom = Math.floor(pos);
    this.pending = merged.slice(keepFrom);
    this.pos = pos - keepFrom;
    return true;
  }
}

registerProcessor("mic-processor", MicProcessor);
