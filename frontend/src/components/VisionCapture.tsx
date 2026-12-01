"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { Assistant } from "@/lib/useAssistant";

const SNAPSHOT_MAX = 1280;
const SAMPLE_MAX = 768;
const SAMPLE_EVERY_MS = 2000;

type Facing = "environment" | "user";

/**
 * Live camera viewfinder. Nothing is sent unless the user taps the shutter
 * (one snapshot) or explicitly turns on live sampling (clearly indicated).
 */
export default function VisionCapture({ assistant }: { assistant: Assistant }) {
  const video = useRef<HTMLVideoElement>(null);
  const stream = useRef<MediaStream>(undefined);
  const [on, setOn] = useState(false);
  const [facing, setFacing] = useState<Facing>("environment");
  const [sampling, setSampling] = useState(false);
  const [flash, setFlash] = useState(false);
  const [error, setError] = useState<string>();
  const [canSwitch, setCanSwitch] = useState(false);

  const stop = useCallback(() => {
    stream.current?.getTracks().forEach((t) => t.stop());
    stream.current = undefined;
    if (video.current) video.current.srcObject = null;
    setOn(false);
    setSampling(false);
  }, []);

  const start = useCallback(
    async (mode: Facing) => {
      setError(undefined);
      stream.current?.getTracks().forEach((t) => t.stop());
      try {
        const media = await navigator.mediaDevices.getUserMedia({
          video: { facingMode: { ideal: mode }, width: { ideal: 1920 }, height: { ideal: 1080 } },
          audio: false,
        });
        stream.current = media;
        // Phones stop the camera when the app goes to the background.
        media.getVideoTracks()[0]?.addEventListener("ended", () => {
          if (stream.current !== media) return;
          stop();
          setError("The camera was interrupted. Turn it on again.");
        });
        if (video.current) {
          video.current.srcObject = media;
          await video.current.play().catch(() => undefined);
        }
        setOn(true);
        const devices = await navigator.mediaDevices.enumerateDevices();
        setCanSwitch(devices.filter((d) => d.kind === "videoinput").length > 1);
      } catch (err) {
        const name = (err as DOMException)?.name;
        setError(
          name === "NotAllowedError"
            ? "Camera permission was denied. Allow it in your browser settings."
            : !window.isSecureContext
              ? "The camera needs HTTPS. Open the app through its https:// address."
              : "No camera available.",
        );
        setOn(false);
      }
    },
    [stop],
  );

  useEffect(() => stop, [stop]);

  const grab = useCallback(
    async (maxSide: number, quality: number): Promise<{ base64: string; url: string } | null> => {
      const v = video.current;
      if (!v || !v.videoWidth) return null;
      const scale = Math.min(1, maxSide / Math.max(v.videoWidth, v.videoHeight));
      const canvas = document.createElement("canvas");
      canvas.width = Math.round(v.videoWidth * scale);
      canvas.height = Math.round(v.videoHeight * scale);
      const g = canvas.getContext("2d");
      if (!g) return null;
      if (facing === "user") {
        g.translate(canvas.width, 0); // match the mirrored preview
        g.scale(-1, 1);
      }
      g.drawImage(v, 0, 0, canvas.width, canvas.height);
      const blob = await new Promise<Blob | null>((resolve) => canvas.toBlob(resolve, "image/jpeg", quality));
      if (!blob) return null;
      const base64 = await new Promise<string>((resolve) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result).split(",", 2)[1]);
        reader.readAsDataURL(blob);
      });
      return { base64, url: URL.createObjectURL(blob) };
    },
    [facing],
  );

  const shutter = useCallback(async () => {
    const shot = await grab(SNAPSHOT_MAX, 0.85);
    if (!shot) return;
    setFlash(true);
    setTimeout(() => setFlash(false), 150);
    navigator.vibrate?.(20);
    assistant.sendFrame(shot.base64, "image/jpeg", "snapshot", shot.url);
  }, [assistant, grab]);

  // Live sampling: only while the user has it switched on.
  useEffect(() => {
    if (!sampling || !on) return;
    let cancelled = false;
    const tick = async () => {
      const shot = await grab(SAMPLE_MAX, 0.6);
      if (shot && !cancelled) {
        URL.revokeObjectURL(shot.url);
        assistant.sendFrame(shot.base64, "image/jpeg", "sample");
      }
    };
    void tick();
    const timer = setInterval(tick, SAMPLE_EVERY_MS);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [assistant, grab, on, sampling]);

  const flip = () => {
    const next: Facing = facing === "environment" ? "user" : "environment";
    setFacing(next);
    void start(next);
  };

  return (
    <section className="relative overflow-hidden rounded-2xl border border-line bg-black">
      {/* Compact strip on phones while off, so the conversation keeps the screen. */}
      <div className={on ? "relative aspect-[4/3] max-h-[45dvh] w-full" : "relative w-full lg:aspect-[4/3]"}>
        <video
          ref={video}
          playsInline
          muted
          className={`h-full w-full object-cover ${facing === "user" ? "-scale-x-100" : ""} ${on ? "" : "hidden"}`}
        />
        {!on && (
          <div className="flex items-center justify-between gap-3 px-4 py-3 lg:absolute lg:inset-0 lg:grid lg:place-items-center lg:p-6 lg:text-center">
            <div className="space-y-3">
              <p className="text-sm text-muted">Show the assistant what you&apos;re looking at.</p>
              <button
                type="button"
                onClick={() => void start(facing)}
                className="hidden rounded-lg border border-cyan px-4 py-2 text-sm text-cyan hover:bg-cyan/10 lg:inline-block"
              >
                Turn on camera
              </button>
              {error && <p className="text-xs text-danger">{error}</p>}
            </div>
            <button
              type="button"
              onClick={() => void start(facing)}
              className="shrink-0 rounded-lg border border-cyan px-3 py-1.5 text-sm text-cyan lg:hidden"
            >
              Camera
            </button>
          </div>
        )}
        {flash && <div className="pointer-events-none absolute inset-0 bg-white/70" />}
        {on && sampling && (
          <span className="absolute top-3 left-3 flex items-center gap-1.5 rounded-full bg-black/70 px-2.5 py-1 font-mono text-[11px] text-amber">
            <span className="h-2 w-2 animate-pulse rounded-full bg-amber" /> LIVE · sharing frames
          </span>
        )}
      </div>

      {on && (
        <div className="flex items-center justify-between gap-2 border-t border-line bg-charcoal px-3 py-2">
          <div className="flex gap-2">
            <button type="button" onClick={stop} className="rounded-md px-2 py-1 font-mono text-[11px] text-muted uppercase hover:text-ink">
              Off
            </button>
            {canSwitch && (
              <button type="button" onClick={flip} aria-label="Switch camera" className="rounded-md px-2 py-1 font-mono text-[11px] text-muted uppercase hover:text-ink">
                Flip
              </button>
            )}
          </div>
          <button
            type="button"
            onClick={() => void shutter()}
            aria-label="Take snapshot"
            className="grid h-12 w-12 place-items-center rounded-full border-2 border-ink active:scale-95"
          >
            <span className="h-9 w-9 rounded-full bg-ink" />
          </button>
          <button
            type="button"
            onClick={() => setSampling((s) => !s)}
            aria-pressed={sampling}
            title="Send a frame every 2 seconds so you can ask about what the camera sees"
            className={`rounded-md border px-2 py-1 font-mono text-[11px] uppercase ${
              sampling ? "border-amber text-amber" : "border-line text-muted"
            }`}
          >
            Live
          </button>
        </div>
      )}
    </section>
  );
}
