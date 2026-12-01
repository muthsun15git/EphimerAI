"use client";

import { useEffect, useRef } from "react";
import type { Assistant } from "@/lib/useAssistant";

const LABELS: Record<string, string> = {
  idle: "Hold to talk",
  listening: "Listening…",
  transcribing: "Transcribing…",
  thinking: "Thinking…",
  speaking: "Speaking — tap to interrupt",
};

/** Push-to-talk button, continuous VAD toggle and a live waveform. */
export default function VoiceOrb({ assistant }: { assistant: Assistant }) {
  const { state, vadOn, recording, micError, audio } = assistant;
  const canvas = useRef<HTMLCanvasElement>(null);
  const held = useRef(false);

  // Waveform: mic input while listening, assistant output while speaking.
  useEffect(() => {
    let frame = 0;
    const draw = () => {
      frame = requestAnimationFrame(draw);
      const el = canvas.current;
      const g = el?.getContext("2d");
      if (!el || !g) return;
      const { width, height } = el;
      g.clearRect(0, 0, width, height);
      const analyser = audio.playing ? audio.outAnalyser : audio.micAnalyser;
      const data = new Uint8Array(analyser ? analyser.fftSize : 256).fill(128);
      analyser?.getByteTimeDomainData(data);
      g.lineWidth = 2 * devicePixelRatio;
      g.strokeStyle = audio.playing ? "#fbbf24" : recording ? "#22d3ee" : "#1f2937";
      g.beginPath();
      for (let i = 0; i < data.length; i++) {
        const x = (i / (data.length - 1)) * width;
        const y = ((data[i] - 128) / 128) * (height / 2) * 1.6 + height / 2;
        if (i === 0) g.moveTo(x, y);
        else g.lineTo(x, y);
      }
      g.stroke();
    };
    draw();
    return () => cancelAnimationFrame(frame);
  }, [audio, recording]);

  // Space bar = push-to-talk on desktop (when not typing in a field).
  useEffect(() => {
    const typing = (t: EventTarget | null) => t instanceof HTMLElement && (t.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(t.tagName));
    const down = (e: KeyboardEvent) => {
      if (e.code !== "Space" || e.repeat || typing(e.target) || vadOn) return;
      e.preventDefault();
      held.current = true;
      void assistant.startPushToTalk();
    };
    const up = (e: KeyboardEvent) => {
      if (e.code !== "Space" || !held.current) return;
      held.current = false;
      assistant.stopPushToTalk();
    };
    window.addEventListener("keydown", down);
    window.addEventListener("keyup", up);
    return () => {
      window.removeEventListener("keydown", down);
      window.removeEventListener("keyup", up);
    };
  }, [assistant, vadOn]);

  const press = (e: React.PointerEvent) => {
    e.preventDefault();
    if (state === "speaking" || state === "thinking") {
      assistant.interrupt();
      return;
    }
    if (vadOn) return;
    (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
    held.current = true;
    void assistant.startPushToTalk();
  };
  const release = () => {
    if (!held.current) return;
    held.current = false;
    assistant.stopPushToTalk();
  };

  const ring =
    state === "speaking" ? "ring-amber shadow-amber/40" : recording ? "ring-cyan shadow-cyan/50" : state === "thinking" || state === "transcribing" ? "ring-cyan/50 animate-pulse" : "ring-line";

  return (
    <div className="flex flex-col items-center gap-3">
      <canvas ref={canvas} width={560} height={96} className="h-12 w-full max-w-[280px]" aria-hidden />
      <div className="flex items-center gap-4">
        <button
          type="button"
          onClick={() => void assistant.toggleVad()}
          aria-pressed={vadOn}
          className={`rounded-full border px-3 py-1.5 font-mono text-[11px] tracking-wider uppercase ${
            vadOn ? "border-cyan bg-cyan/10 text-cyan" : "border-line text-muted"
          }`}
          title="Continuous listening: speaks when you speak, no button needed"
        >
          {vadOn ? "Auto ●" : "Auto"}
        </button>
        <button
          type="button"
          onPointerDown={press}
          onPointerUp={release}
          onPointerCancel={release}
          onContextMenu={(e) => e.preventDefault()}
          aria-label={LABELS[state] ?? "Talk"}
          className={`grid h-20 w-20 touch-none place-items-center rounded-full bg-charcoal shadow-[0_0_30px] shadow-transparent ring-4 transition select-none ${ring}`}
        >
          <MicIcon active={recording} />
        </button>
        <span className="w-[52px]" aria-hidden />
      </div>
      <p className="font-mono text-xs text-muted" aria-live="polite">
        {vadOn && state === "idle" ? "Auto: just start talking" : LABELS[state]}
      </p>
      {micError && <p className="max-w-xs text-center text-xs text-danger">{micError}</p>}
    </div>
  );
}

function MicIcon({ active }: { active: boolean }) {
  return (
    <svg viewBox="0 0 24 24" className={`h-8 w-8 ${active ? "text-cyan" : "text-ink"}`} fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round">
      <rect x="9" y="3" width="6" height="11" rx="3" fill={active ? "currentColor" : "none"} />
      <path d="M5 11a7 7 0 0 0 14 0M12 18v3M9 21h6" />
    </svg>
  );
}
