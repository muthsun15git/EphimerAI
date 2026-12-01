"use client";

import { type FormEvent, type ReactNode, useEffect, useState } from "react";
import { ApiError, api, type Me } from "@/lib/api";

type State = { status: "loading" } | { status: "signed-out"; error?: string } | { status: "signed-in"; me: Me };

export default function AuthGate({ children }: { children: (me: Me) => ReactNode }) {
  const [state, setState] = useState<State>({ status: "loading" });
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    api<Me>("/api/auth/me")
      .then((me) => setState({ status: "signed-in", me }))
      .catch((err) =>
        setState({
          status: "signed-out",
          error: err instanceof ApiError && err.status === 401 ? undefined : "Cannot reach the backend.",
        }),
      );
  }, []);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    try {
      const me = await api<Me>("/api/auth/login", { method: "POST", body: JSON.stringify({ code }) });
      setState({ status: "signed-in", me });
    } catch (err) {
      setState({ status: "signed-out", error: err instanceof ApiError ? err.message : "Sign-in failed." });
    } finally {
      setBusy(false);
    }
  }

  if (state.status === "signed-in") return <>{children(state.me)}</>;

  return (
    <main className="flex min-h-[calc(100dvh-env(safe-area-inset-top))] items-center justify-center p-6 pb-[max(1.5rem,env(safe-area-inset-bottom))]">
      <form
        onSubmit={submit}
        className="w-full max-w-sm space-y-4 rounded-2xl border border-line bg-charcoal p-6 shadow-2xl"
      >
        <div className="flex items-center gap-2">
          <span className="h-2 w-2 rounded-full bg-cyan shadow-[0_0_10px] shadow-cyan" />
          <h1 className="font-mono text-sm tracking-widest text-muted uppercase">Claw Assistant</h1>
        </div>
        {state.status === "loading" ? (
          <p className="text-muted">Connecting…</p>
        ) : (
          <>
            <label className="block space-y-2">
              <span className="text-sm text-muted">Access code (printed by setup)</span>
              <input
                value={code}
                onChange={(e) => setCode(e.target.value)}
                autoFocus
                autoComplete="current-password"
                type="password"
                className="w-full rounded-lg border border-line bg-obsidian px-3 py-2 font-mono outline-none focus:border-cyan"
              />
            </label>
            {state.error && <p className="text-sm text-danger">{state.error}</p>}
            <button
              disabled={busy || !code}
              className="w-full rounded-lg bg-cyan px-3 py-2 font-medium text-obsidian disabled:opacity-40"
            >
              {busy ? "Signing in…" : "Sign in"}
            </button>
          </>
        )}
      </form>
    </main>
  );
}
