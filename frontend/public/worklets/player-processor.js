// Plays streamed PCM16 mono chunks (any source rate) through the AudioContext,
// resampling on the fly. Reports "playing" / "idle" transitions.
class PlayerProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.chunks = []; // Float32Array at srcRate
    this.srcRate = 24000;
    this.pos = 0; // fractional position in chunks[0]
    this.playing = false;
    this.port.onmessage = (event) => {
      const msg = event.data;
      if (msg.type === "chunk") {
        this.srcRate = msg.sampleRate || this.srcRate;
        const pcm = new Int16Array(msg.pcm);
        const floats = new Float32Array(pcm.length);
        for (let i = 0; i < pcm.length; i++) floats[i] = pcm[i] / 0x8000;
        this.chunks.push(floats);
      } else if (msg.type === "clear") {
        this.chunks = [];
        this.pos = 0;
        this.setPlaying(false);
      }
    };
  }

  setPlaying(playing) {
    if (playing !== this.playing) {
      this.playing = playing;
      this.port.postMessage({ type: playing ? "playing" : "idle" });
    }
  }

  // Sample at fractional index across chunk boundaries.
  sampleAt(index) {
    let i = index;
    for (const chunk of this.chunks) {
      if (i < chunk.length) return chunk[i];
      i -= chunk.length;
    }
    return 0;
  }

  process(_inputs, outputs) {
    const out = outputs[0][0];
    const step = this.srcRate / sampleRate;
    let written = 0;
    while (written < out.length && this.chunks.length) {
      const head = this.chunks[0];
      if (this.pos >= head.length) {
        this.pos -= head.length;
        this.chunks.shift();
        continue;
      }
      const i = Math.floor(this.pos);
      const frac = this.pos - i;
      out[written++] = head[i] * (1 - frac) + this.sampleAt(i + 1) * frac;
      this.pos += step;
    }
    for (let c = 1; c < outputs[0].length; c++) outputs[0][c].set(out);
    if (written > 0) this.setPlaying(true);
    else if (!this.chunks.length) this.setPlaying(false);
    return true;
  }
}

registerProcessor("player-processor", PlayerProcessor);
