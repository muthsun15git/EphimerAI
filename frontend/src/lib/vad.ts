// Lightweight energy-based voice activity detector over 20 ms frames.
// Tracks an adaptive noise floor, so it works in quiet rooms and noisy ones.

const FRAME_MS = 20;

export type VadEvent = "start" | "end" | null;

export class EnergyVad {
  private floorDb = -60;
  private speaking = false;
  private above = 0;
  private below = 0;
  private frames = 0;

  constructor(
    private readonly opts = {
      marginDb: 14, // speech must be this much louder than the noise floor
      minSpeechMs: 160, // sustained energy needed to start an utterance
      hangoverMs: 800, // silence needed to end it
      maxUtteranceMs: 30_000,
    },
  ) {}

  get active(): boolean {
    return this.speaking;
  }

  /** Feed one frame's RMS; `sensitivityBoostDb` raises the bar (e.g. while the assistant is talking). */
  feed(rms: number, sensitivityBoostDb = 0): VadEvent {
    const db = 20 * Math.log10(rms + 1e-8);
    const threshold = Math.max(this.floorDb + this.opts.marginDb + sensitivityBoostDb, -50);
    const loud = db > threshold;

    if (!this.speaking) {
      // Follow the noise floor down quickly and up slowly.
      this.floorDb = db < this.floorDb ? 0.7 * this.floorDb + 0.3 * db : 0.995 * this.floorDb + 0.005 * db;
      this.floorDb = Math.min(Math.max(this.floorDb, -80), -25);
      this.above = loud ? this.above + 1 : 0;
      if (this.above * FRAME_MS >= this.opts.minSpeechMs) {
        this.speaking = true;
        this.below = 0;
        this.frames = this.above;
        return "start";
      }
      return null;
    }

    this.frames += 1;
    this.below = loud ? 0 : this.below + 1;
    if (this.below * FRAME_MS >= this.opts.hangoverMs || this.frames * FRAME_MS >= this.opts.maxUtteranceMs) {
      this.speaking = false;
      this.above = 0;
      return "end";
    }
    return null;
  }

  reset(): void {
    this.speaking = false;
    this.above = this.below = this.frames = 0;
  }
}
