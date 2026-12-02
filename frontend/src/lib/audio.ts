// Microphone capture (16 kHz PCM16 frames) and streaming TTS playback via
// AudioWorklets. The AudioContext must be created/resumed from a user gesture
// (iOS Safari), so call `unlock()` from a tap handler before anything else.
// Phones interrupt audio (calls, Siri, switching apps): the context is resumed
// when the page is visible again, and a microphone the OS ended is reported via
// `onEnded` so the UI resets instead of waiting on a dead stream.

export type MicFrame = { pcm: Int16Array; rms: number };

export class AudioEngine {
  ctx?: AudioContext;
  micAnalyser?: AnalyserNode;
  outAnalyser?: AnalyserNode;
  playing = false;
  private player?: AudioWorkletNode;
  private micNode?: AudioWorkletNode;
  private micStream?: MediaStream;
  private micSource?: MediaStreamAudioSourceNode;
  private loading?: Promise<void>;
  private playingListeners = new Set<(playing: boolean) => void>();

  async unlock(): Promise<void> {
    if (!this.ctx) {
      const Ctor = window.AudioContext ?? (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
      this.ctx = new Ctor({ latencyHint: "interactive" });
      this.loading = this.setup(this.ctx);
      document.addEventListener("visibilitychange", this.resumeIfVisible);
    }
    if (this.ctx.state !== "running") await this.ctx.resume();
    await this.loading;
  }

  private async setup(ctx: AudioContext): Promise<void> {
    await ctx.audioWorklet.addModule("/worklets/mic-processor.js");
    await ctx.audioWorklet.addModule("/worklets/player-processor.js");
    this.player = new AudioWorkletNode(ctx, "player-processor", { outputChannelCount: [1] });
    this.outAnalyser = ctx.createAnalyser();
    this.outAnalyser.fftSize = 512;
    this.player.connect(this.outAnalyser).connect(ctx.destination);
    this.player.port.onmessage = (e) => {
      this.playing = e.data.type === "playing";
      this.playingListeners.forEach((fn) => fn(this.playing));
    };
  }

  private resumeIfVisible = (): void => {
    if (document.visibilityState === "visible" && this.ctx && this.ctx.state !== "running") {
      void this.ctx.resume().catch(() => undefined); // iOS may still need a tap; unlock() retries then
    }
  };

  onPlaying(fn: (playing: boolean) => void): () => void {
    this.playingListeners.add(fn);
    return () => this.playingListeners.delete(fn);
  }

  get micActive(): boolean {
    return !!this.micStream;
  }

  async startMic(onFrame: (frame: MicFrame) => void, onEnded?: () => void): Promise<void> {
    await this.unlock();
    if (this.micStream) return;
    const ctx = this.ctx!;
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
    });
    this.micStream = stream;
    stream.getAudioTracks()[0]?.addEventListener("ended", () => {
      if (this.micStream !== stream) return;
      this.stopMic();
      onEnded?.();
    });
    this.micSource = ctx.createMediaStreamSource(stream);
    this.micAnalyser = ctx.createAnalyser();
    this.micAnalyser.fftSize = 1024;
    this.micNode = new AudioWorkletNode(ctx, "mic-processor", { processorOptions: { targetRate: 16000 } });
    this.micNode.port.onmessage = (e) => onFrame({ pcm: e.data.pcm as Int16Array, rms: e.data.rms as number });
    this.micSource.connect(this.micAnalyser);
    this.micSource.connect(this.micNode);
    // The worklet must be pulled by the graph; route it to a muted sink.
    const mute = ctx.createGain();
    mute.gain.value = 0;
    this.micNode.connect(mute).connect(ctx.destination);
  }

  stopMic(): void {
    this.micStream?.getTracks().forEach((t) => t.stop());
    this.micSource?.disconnect();
    this.micNode?.disconnect();
    this.micNode?.port.close();
    this.micStream = this.micSource = this.micNode = this.micAnalyser = undefined;
  }

  play(pcm: ArrayBuffer, sampleRate: number): void {
    this.player?.port.postMessage({ type: "chunk", pcm, sampleRate }, [pcm]);
  }

  stopPlayback(): void {
    this.player?.port.postMessage({ type: "clear" });
  }
}

let shared: AudioEngine | undefined;

/** One engine for the whole page. The sign-in button unlocks it with its tap, so the greeting can be spoken. */
export function getAudioEngine(): AudioEngine {
  shared ??= new AudioEngine();
  return shared;
}
