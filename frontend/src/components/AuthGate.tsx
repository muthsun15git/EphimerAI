"use client";

import { type FormEvent, type ReactNode, useEffect, useState } from "react";
import { ApiError, api, BACKEND_URL, type Me } from "@/lib/api";
import { getAudioEngine } from "@/lib/audio";
import LoginIntro from "./LoginIntro";

type State = { status: "loading" } | { status: "signed-out"; error?: string } | { status: "signed-in"; me: Me };

/** Set by the onboarding when an account was just created, so the sign-in page can say what to do next. */
export const REGISTERED_NOTICE = "claw.registeredNotice";

type Notice = { emailHint: string; emailed: boolean };
type Provider = { id: string; label: string };

/** Fixed wording for the codes the server sends back after "Sign in with …" (never text from the provider). */
export const SIGN_IN_ERRORS: Record<string, string> = {
  not_invited: "There's no account for that sign-in. Ask your administrator for an invite code, then create your account.",
  link_required: "An account with that email already exists. Sign in with your access key, then link this sign-in under Settings.",
  email_unverified: "That provider didn't confirm your email address, so it can't be used.",
  suspended: "Your access has been suspended. Please contact your administrator.",
  expired: "That sign-in took too long or was started in another window. Please try again.",
  cancelled: "Sign-in was cancelled.",
  too_many: "Too many attempts. Please wait a few minutes.",
  provider_unreachable: "Couldn't reach the sign-in provider. Please try again.",
  linked_elsewhere: "That sign-in already belongs to another account here.",
};
export const signInError = (code: string) => SIGN_IN_ERRORS[code] ?? "Sign-in with that provider didn't work. Please try again.";

function readNotice(): Notice | undefined {
  try {
    const raw = sessionStorage.getItem(REGISTERED_NOTICE);
    return raw ? (JSON.parse(raw) as Notice) : undefined;
  } catch {
    return undefined;
  }
}

const inputCls = "w-full rounded-lg border border-line bg-obsidian px-3 py-2 outline-none focus:border-cyan";

export default function AuthGate({ children }: { children: (me: Me) => ReactNode }) {
  const [state, setState] = useState<State>({ status: "loading" });
  const [code, setCode] = useState("");
  const [show, setShow] = useState(false);
  const [busy, setBusy] = useState(false);
  const [mode, setMode] = useState<"login" | "recover">("login");
  const [email, setEmail] = useState("");
  const [recovered, setRecovered] = useState(false);
  const [notice, setNotice] = useState<Notice>();
  const [providers, setProviders] = useState<Provider[]>([]);

  useEffect(() => {
    setNotice(readNotice());
    api<{ providers: Provider[] }>("/api/auth/oidc")
      .then((r) => setProviders(r.providers))
      .catch(() => undefined);
    const url = new URL(window.location.href);
    const failed = url.searchParams.get("signin_error");
    if (failed && url.pathname === "/") {
      url.searchParams.delete("signin_error");
      window.history.replaceState(null, "", url);
    }
    api<Me>("/api/auth/me")
      .then((me) => setState({ status: "signed-in", me }))
      .catch((err) =>
        setState({
          status: "signed-out",
          error: failed ? signInError(failed) : err instanceof ApiError && (err.status === 401 || err.status === 403) ? undefined : "Cannot reach the backend.",
        }),
      );
  }, []);

  async function submit(e: FormEvent) {
    e.preventDefault();
    // This tap is the one chance to unlock audio, so the greeting that follows can be spoken (iOS needs a gesture).
    void getAudioEngine().unlock().catch(() => undefined);
    setBusy(true);
    try {
      const me = await api<Me>("/api/auth/login", { method: "POST", body: JSON.stringify({ code }) });
      try {
        sessionStorage.removeItem(REGISTERED_NOTICE);
      } catch {
        /* nothing to clear */
      }
      setState({ status: "signed-in", me });
    } catch (err) {
      setState({ status: "signed-out", error: err instanceof ApiError ? err.message : "Sign-in failed." });
    } finally {
      setBusy(false);
    }
  }

  async function recover(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    try {
      await api("/api/auth/recover", { method: "POST", body: JSON.stringify({ email }) });
      setRecovered(true);
      setState({ status: "signed-out" });
    } catch (err) {
      setState({ status: "signed-out", error: err instanceof ApiError ? err.message : "Couldn't send that request." });
    } finally {
      setBusy(false);
    }
  }

  if (state.status === "signed-in") return <>{children(state.me)}</>;

  return (
    <main className="flex min-h-[calc(100dvh-env(safe-area-inset-top))] flex-col items-center justify-center gap-10 p-6 pb-[max(1.5rem,env(safe-area-inset-bottom))] lg:flex-row-reverse lg:gap-16">
      <form
        onSubmit={mode === "login" ? submit : recover}
        className="w-full max-w-sm space-y-4 rounded-2xl border border-line bg-charcoal p-6 shadow-2xl"
      >
        <div className="flex items-center gap-2">
          <span className="h-2 w-2 rounded-full bg-cyan shadow-[0_0_10px] shadow-cyan" />
          <h1 className="font-mono text-sm tracking-widest text-muted uppercase">Claw Assistant</h1>
        </div>

        {state.status === "loading" ? (
          <p className="text-muted">Connecting…</p>
        ) : mode === "login" ? (
          <>
            {notice && (
              <p className="rounded-lg border border-ok/40 bg-ok/10 px-3 py-2 text-sm text-ok">
                {notice.emailed
                  ? `Your account is ready. We emailed your personal access key to ${notice.emailHint}. Enter it below to sign in.`
                  : "Your account is ready. Enter your personal access key below to sign in."}
              </p>
            )}
            {providers.length > 0 && (
              <div className="space-y-2">
                {providers.map((p) => (
                  // a full page navigation: the server redirects to the provider
                  <a
                    key={p.id}
                    href={`${BACKEND_URL}/api/auth/oidc/${p.id}/start`}
                    className="block w-full rounded-lg border border-line bg-obsidian px-3 py-2 text-center font-medium hover:border-cyan"
                  >
                    Sign in with {p.label}
                  </a>
                ))}
                <p className="text-center text-[11px] tracking-widest text-muted uppercase">or</p>
              </div>
            )}
            <label className="block space-y-2">
              <span className="text-sm text-muted">Access key</span>
              <span className="flex gap-2">
                <input
                  value={code}
                  onChange={(e) => setCode(e.target.value)}
                  autoFocus
                  autoComplete="current-password"
                  autoCapitalize="none"
                  spellCheck={false}
                  type={show ? "text" : "password"}
                  placeholder="claw-XXXXX-XXXXX-XXXXX-XXXXX"
                  className={`${inputCls} font-mono`}
                />
                <button type="button" onClick={() => setShow((s) => !s)} className="shrink-0 rounded-lg border border-line px-3 text-xs text-muted hover:text-ink">
                  {show ? "Hide" : "Show"}
                </button>
              </span>
              <span className="block text-[11px] leading-snug text-muted">
                Already have an account? Enter your personal key. New here? Enter the setup code you were given and I&apos;ll help you create your account.
              </span>
            </label>
            {state.error && <p className="text-sm text-danger">{state.error}</p>}
            <button disabled={busy || !code.trim()} className="w-full rounded-lg bg-cyan px-3 py-2 font-medium text-obsidian disabled:opacity-40">
              {busy ? "Signing in…" : "Sign in"}
            </button>
            <button
              type="button"
              onClick={() => {
                setMode("recover");
                setRecovered(false);
                setState({ status: "signed-out" });
              }}
              className="block w-full text-center text-xs text-muted underline hover:text-cyan"
            >
              Lost your key?
            </button>
          </>
        ) : (
          <>
            {recovered ? (
              <p className="rounded-lg border border-ok/40 bg-ok/10 px-3 py-2 text-sm text-ok">
                If that email has an account, a new key is on its way. The old key stops working once you use the new one.
              </p>
            ) : (
              <>
                <label className="block space-y-2">
                  <span className="text-sm text-muted">Your account email</span>
                  <input value={email} onChange={(e) => setEmail(e.target.value)} type="email" autoFocus autoComplete="email" className={inputCls} />
                  <span className="block text-[11px] text-muted">We&apos;ll email you a new access key.</span>
                </label>
                {state.error && <p className="text-sm text-danger">{state.error}</p>}
                <button disabled={busy || !email.trim()} className="w-full rounded-lg bg-cyan px-3 py-2 font-medium text-obsidian disabled:opacity-40">
                  {busy ? "Sending…" : "Email me a new key"}
                </button>
              </>
            )}
            <button
              type="button"
              onClick={() => {
                setMode("login");
                setState({ status: "signed-out" });
              }}
              className="block w-full text-center text-xs text-muted underline hover:text-cyan"
            >
              Back to sign in
            </button>
          </>
        )}
      </form>
      <LoginIntro />
    </main>
  );
}
