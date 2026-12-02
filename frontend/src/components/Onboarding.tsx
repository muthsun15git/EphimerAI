"use client";

import { type FormEvent, useCallback, useEffect, useRef, useState } from "react";
import { REGISTERED_NOTICE } from "@/components/AuthGate";
import Icon from "@/components/Icon";
import VoiceOrb from "@/components/VoiceOrb";
import { ApiError, api } from "@/lib/api";
import type { Assistant } from "@/lib/useAssistant";

const inputCls = "w-full rounded-lg border border-line bg-obsidian px-3 py-2.5 outline-none focus:border-cyan";
const PHOTO_SIDE = 720;

/** A front-camera viewfinder for the profile photo. The parent fires `shutter` (a tap, or the spoken "take photo"). */
function SelfieCamera({ onPhoto, registerShutter, onUnavailable }: { onPhoto: (blob: Blob) => void; registerShutter: (fn: () => void) => void; onUnavailable: (why: string) => void }) {
  const video = useRef<HTMLVideoElement>(null);
  const [ready, setReady] = useState(false);
  const [flash, setFlash] = useState(false);

  useEffect(() => {
    let stream: MediaStream | undefined;
    let cancelled = false;
    navigator.mediaDevices
      .getUserMedia({ video: { facingMode: "user", width: { ideal: 1280 }, height: { ideal: 960 } }, audio: false })
      .then(async (s) => {
        if (cancelled) return s.getTracks().forEach((t) => t.stop());
        stream = s;
        if (video.current) {
          video.current.srcObject = s;
          await video.current.play().catch(() => undefined);
        }
        setReady(true);
      })
      .catch((err: DOMException) =>
        onUnavailable(
          err?.name === "NotAllowedError"
            ? "Camera permission was denied. You can allow it in your browser settings, or continue without a photo."
            : !window.isSecureContext
              ? "The camera needs HTTPS."
              : "No camera was found. You can continue without a photo.",
        ),
      );
    return () => {
      cancelled = true;
      stream?.getTracks().forEach((t) => t.stop());
    };
  }, [onUnavailable]);

  const shutter = useCallback(() => {
    const v = video.current;
    if (!v || !v.videoWidth) return;
    const side = Math.min(v.videoWidth, v.videoHeight);
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = Math.min(PHOTO_SIDE, side);
    canvas.getContext("2d")?.drawImage(v, (v.videoWidth - side) / 2, (v.videoHeight - side) / 2, side, side, 0, 0, canvas.width, canvas.height);
    setFlash(true);
    setTimeout(() => setFlash(false), 150);
    navigator.vibrate?.(20);
    canvas.toBlob((b) => b && onPhoto(b), "image/jpeg", 0.9);
  }, [onPhoto]);

  useEffect(() => registerShutter(shutter), [registerShutter, shutter]);

  return (
    <div className="space-y-3">
      <div className="relative mx-auto aspect-square w-full max-w-[320px] overflow-hidden rounded-full border-2 border-cyan/50 bg-black">
        <video ref={video} playsInline muted className="h-full w-full -scale-x-100 object-cover" />
        {flash && <div className="absolute inset-0 bg-white/80" />}
        {!ready && <p className="absolute inset-0 grid place-items-center text-sm text-muted">Starting camera…</p>}
      </div>
      <button
        type="button"
        onClick={shutter}
        disabled={!ready}
        aria-label="Take photo"
        className="mx-auto grid h-16 w-16 place-items-center rounded-full border-2 border-ink active:scale-95 disabled:opacity-30"
      >
        <span className="h-12 w-12 rounded-full bg-ink" />
      </button>
    </div>
  );
}

type Done = { status: "emailed" | "shown"; emailHint: string; key: string | null };

/**
 * Account setup for someone who signed in with the setup code. The assistant leads the conversation (spoken, with
 * the same answers available as buttons); the photo and the email/phone form are filled in here.
 */
export default function Onboarding({ assistant }: { assistant: Assistant }) {
  const { connection, onboardingStep: step, onboardingCmd, feed, state } = assistant;
  const greeted = useRef(false);
  const shutter = useRef<() => void>(undefined);
  const [photoUrl, setPhotoUrl] = useState<string>();
  const [cameraError, setCameraError] = useState<string>();
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState<string>();
  const [form, setForm] = useState({ name: "", email: "", phone: "" });
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState<Done>();
  const [copied, setCopied] = useState(false);

  // Greet once the connection is up.
  useEffect(() => {
    if (connection === "open" && !greeted.current) {
      greeted.current = true;
      assistant.greet();
    }
  }, [assistant, connection]);

  // "Take photo" spoken to the assistant fires the shutter.
  useEffect(() => {
    if (onboardingCmd?.cmd === "capture") shutter.current?.();
  }, [onboardingCmd]);

  const said = [...feed].reverse().find((i) => i.kind === "assistant");
  const caption = said && said.kind === "assistant" ? said.text : "";
  const speaking = state === "speaking";

  const onPhoto = useCallback(
    async (blob: Blob) => {
      setUploading(true);
      setError(undefined);
      try {
        const body = new FormData();
        body.append("file", blob, "me.jpg");
        await api("/api/account/photo", { method: "POST", body });
        setPhotoUrl((old) => {
          if (old) URL.revokeObjectURL(old);
          return URL.createObjectURL(blob);
        });
        await assistant.onboardingAction("photo_saved");
      } catch (err) {
        setError(err instanceof ApiError ? err.message : "Couldn't save the photo. Try again.");
      } finally {
        setUploading(false);
      }
    },
    [assistant],
  );

  const registerShutter = useCallback((fn: () => void) => {
    shutter.current = fn;
  }, []);
  const onUnavailable = useCallback((why: string) => setCameraError(why), []);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(undefined);
    try {
      const r = await api<{ status: "emailed" | "shown"; email_hint: string; key: string | null }>("/api/account/register", {
        method: "POST",
        body: JSON.stringify({ name: form.name, email: form.email, phone: form.phone || null }),
      });
      try {
        sessionStorage.setItem(REGISTERED_NOTICE, JSON.stringify({ emailHint: r.email_hint, emailed: r.status === "emailed" }));
      } catch {
        /* the sign-in page just won't show the reminder */
      }
      setDone({ status: r.status, emailHint: r.email_hint, key: r.key });
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Couldn't create the account. Please try again.");
    } finally {
      setBusy(false);
    }
  }

  async function signInWithShownKey() {
    if (!done?.key) return;
    setBusy(true);
    try {
      await api("/api/auth/login", { method: "POST", body: JSON.stringify({ code: done.key }) });
      window.location.reload();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Sign-in failed.");
      setBusy(false);
    }
  }

  const startOver = async () => {
    await api("/api/auth/logout", { method: "POST" }).catch(() => undefined);
    window.location.reload();
  };

  const showVoice = !done && (step === "ask" || step === "declined" || step === "photo" || step === "review");

  return (
    <main className="mx-auto flex min-h-[calc(100dvh-env(safe-area-inset-top))] max-w-md flex-col justify-center gap-5 p-5 pb-[max(1.5rem,env(safe-area-inset-bottom))]">
      <header className="flex items-center gap-3">
        <span className={`grid h-12 w-12 place-items-center rounded-full bg-cyan/10 text-cyan ${speaking ? "animate-pulse ring-2 ring-cyan/60" : ""}`}>
          <Icon name="sparkle" size={26} />
        </span>
        <div>
          <p className="font-mono text-[11px] tracking-widest text-muted uppercase">Claw Assistant</p>
          <h1 className="text-xl font-semibold">Let&apos;s set up your account</h1>
        </div>
      </header>

      <p className="min-h-[3.5rem] rounded-2xl border border-line bg-charcoal px-4 py-3 text-sm leading-relaxed" aria-live="polite">
        {caption || (connection === "open" ? "…" : "Connecting…")}
      </p>

      {error && <p className="rounded-lg border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-danger">{error}</p>}

      {done ? (
        <section className="space-y-4 rounded-2xl border border-ok/40 bg-ok/10 p-5 text-center">
          <span className="mx-auto grid h-14 w-14 place-items-center rounded-full bg-ok text-obsidian">
            <Icon name={done.status === "emailed" ? "mail" : "check"} size={30} />
          </span>
          {done.status === "emailed" ? (
            <>
              <h2 className="text-lg font-semibold">Check your email</h2>
              <p className="text-sm">
                I&apos;ve sent your personal access key to <b>{done.emailHint}</b>. Open the email, copy the key, and use it to sign in. From then on I won&apos;t ask you to set up an account again.
              </p>
              <button type="button" onClick={() => window.location.reload()} className="w-full rounded-lg bg-cyan px-4 py-2.5 font-medium text-obsidian">
                Go to sign in
              </button>
            </>
          ) : (
            <>
              <h2 className="text-lg font-semibold">Your access key</h2>
              <p className="rounded-lg bg-obsidian px-3 py-3 font-mono text-lg tracking-wide break-all text-cyan select-all">{done.key}</p>
              <p className="text-sm text-amber">
                This server can&apos;t send email, so this is the only time the key is shown. Copy it somewhere safe. You&apos;ll use it to sign in from now on.
              </p>
              <div className="flex gap-2">
                <button
                  type="button"
                  onClick={() => {
                    void navigator.clipboard?.writeText(done.key ?? "").then(() => setCopied(true));
                  }}
                  className="flex-1 rounded-lg border border-line px-3 py-2.5 text-sm hover:border-cyan"
                >
                  {copied ? "Copied" : "Copy key"}
                </button>
                <button type="button" disabled={busy} onClick={() => void signInWithShownKey()} className="flex-1 rounded-lg bg-cyan px-3 py-2.5 text-sm font-medium text-obsidian disabled:opacity-40">
                  {busy ? "Signing in…" : "Sign in now"}
                </button>
              </div>
            </>
          )}
        </section>
      ) : step === "ask" || step === "declined" ? (
        <section className="space-y-3">
          <button type="button" onClick={() => void assistant.onboardingAction("yes")} className="w-full rounded-xl bg-cyan px-4 py-3.5 text-base font-medium text-obsidian active:scale-[0.99]">
            Yes, set up my account
          </button>
          {step === "ask" && (
            <button type="button" onClick={() => void assistant.onboardingAction("no")} className="w-full rounded-xl border border-line px-4 py-3 text-sm text-muted hover:text-ink">
              Not now
            </button>
          )}
        </section>
      ) : step === "photo" ? (
        <section className="space-y-3">
          {cameraError ? (
            <p className="rounded-lg border border-amber/40 bg-amber/10 px-3 py-2 text-sm text-amber">{cameraError}</p>
          ) : (
            <SelfieCamera onPhoto={(b) => void onPhoto(b)} registerShutter={registerShutter} onUnavailable={onUnavailable} />
          )}
          {uploading && <p className="text-center text-xs text-muted">Saving your photo…</p>}
          <p className="text-center text-xs text-muted">Tap the shutter, or say &ldquo;take photo&rdquo;.</p>
          <button type="button" onClick={() => void assistant.onboardingAction("skip_photo")} className="block w-full text-center text-sm text-muted underline hover:text-cyan">
            {cameraError ? "Continue without a photo" : "Skip the photo"}
          </button>
        </section>
      ) : step === "review" ? (
        <section className="space-y-4 text-center">
          {photoUrl && (
            // eslint-disable-next-line @next/next/no-img-element
            <img src={photoUrl} alt="Your photo" className="mx-auto aspect-square w-full max-w-[260px] rounded-full border-2 border-cyan/50 object-cover" />
          )}
          <div className="flex gap-2">
            <button type="button" onClick={() => void assistant.onboardingAction("retake")} className="flex-1 rounded-xl border border-line px-4 py-3 text-sm hover:border-cyan">
              Retake
            </button>
            <button type="button" onClick={() => void assistant.onboardingAction("use_photo")} className="flex-1 rounded-xl bg-cyan px-4 py-3 text-sm font-medium text-obsidian">
              Use this photo
            </button>
          </div>
        </section>
      ) : (
        <form onSubmit={submit} className="space-y-3 rounded-2xl border border-line bg-charcoal p-4">
          <div className="flex items-center gap-3">
            {photoUrl ? (
              // eslint-disable-next-line @next/next/no-img-element
              <img src={photoUrl} alt="" className="h-14 w-14 rounded-full border border-cyan/50 object-cover" />
            ) : (
              <span className="grid h-14 w-14 place-items-center rounded-full border border-line text-muted">
                <Icon name="user" size={28} />
              </span>
            )}
            <p className="text-sm text-muted">Tell me a little about you.</p>
          </div>
          <label className="block space-y-1">
            <span className="text-xs text-muted">
              Your name <span className="text-amber">*</span>
            </span>
            <input value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} required maxLength={80} autoComplete="name" className={inputCls} />
          </label>
          <label className="block space-y-1">
            <span className="text-xs text-muted">
              Email <span className="text-amber">*</span>
            </span>
            <input value={form.email} onChange={(e) => setForm({ ...form, email: e.target.value })} required type="email" autoComplete="email" inputMode="email" className={inputCls} />
            <span className="block text-[11px] text-muted">Your personal access key is sent here.</span>
          </label>
          <label className="block space-y-1">
            <span className="text-xs text-muted">Phone (optional)</span>
            <input value={form.phone} onChange={(e) => setForm({ ...form, phone: e.target.value })} type="tel" autoComplete="tel" inputMode="tel" className={inputCls} />
          </label>
          <button disabled={busy || !form.name.trim() || !form.email.trim()} className="w-full rounded-xl bg-cyan px-4 py-3 font-medium text-obsidian disabled:opacity-40">
            {busy ? "Creating your account…" : "Create my account"}
          </button>
        </form>
      )}

      {showVoice && assistant.providers.stt?.length !== 0 && (
        <div className="opacity-90">
          <VoiceOrb assistant={assistant} />
        </div>
      )}

      <button type="button" onClick={() => void startOver()} className="mx-auto text-xs text-muted underline hover:text-cyan">
        Start over
      </button>
    </main>
  );
}
