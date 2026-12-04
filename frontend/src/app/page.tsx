"use client";

import Link from "next/link";
import { type FormEvent, useCallback, useEffect, useRef, useState } from "react";
import AuthGate from "@/components/AuthGate";
import FeatureMenu from "@/components/FeatureMenu";
import RoleSwitcher from "@/components/RoleSwitcher";
import Feed from "@/components/Feed";
import { HelpPanel } from "@/components/Help";
import Icon from "@/components/Icon";
import Onboarding from "@/components/Onboarding";
import VisionCapture, { CAMERA_EVENT } from "@/components/VisionCapture";
import VoiceOrb from "@/components/VoiceOrb";
import { api, type Me } from "@/lib/api";
import { ASK_KEY, AUTO_CAMERA_KEY } from "@/lib/prefs";
import { useAssistant } from "@/lib/useAssistant";


function useIsDesktop() {
  const [desktop, setDesktop] = useState(false);
  useEffect(() => {
    const query = window.matchMedia("(min-width: 1024px)");
    const update = () => setDesktop(query.matches);
    update();
    query.addEventListener("change", update);
    return () => query.removeEventListener("change", update);
  }, []);
  return desktop;
}

/** A phone-sized screen with a touch pointer. */
const isPhone = () => window.matchMedia("(max-width: 1023px) and (pointer: coarse)").matches;

function Avatar({ me }: { me: Me }) {
  const initial = (me.display_name || "?").trim().charAt(0).toUpperCase();
  return (
    <Link href="/settings/#account" aria-label="My account" className="grid h-9 w-9 shrink-0 place-items-center overflow-hidden rounded-full border border-line bg-charcoal font-mono text-sm text-cyan hover:border-cyan">
      {me.photo ? (
        // eslint-disable-next-line @next/next/no-img-element
        <img src="/api/account/photo" alt="" className="h-full w-full object-cover" />
      ) : (
        initial
      )}
    </Link>
  );
}

function Workspace({ me }: { me: Me }) {
  const assistant = useAssistant();
  const { connection, budget, providers } = assistant;
  const [text, setText] = useState("");
  const [helpOpen, setHelpOpen] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const desktop = useIsDesktop();
  const composer = useRef<HTMLInputElement>(null);
  const welcomed = useRef(false);
  const [waiting, setWaiting] = useState(0);

  // How many approvals are waiting for this person (shown on the Menu button), kept fresh as cards change.
  const approvalSig = assistant.feed.filter((i) => i.kind === "approval").map((i) => `${i.id}${(i as { state: string }).state}`).join(",");
  useEffect(() => {
    const load = () => api<{ pending_count: number }>("/api/approvals").then((r) => setWaiting(r.pending_count)).catch(() => undefined);
    void load();
    const timer = setInterval(load, 20000);
    return () => clearInterval(timer);
  }, [approvalSig]);

  // Once the connection is up: greet the person, show the menu, and (on phones) open the camera in selfie view.
  useEffect(() => {
    if (connection !== "open" || welcomed.current) return;
    welcomed.current = true;
    // A question asked from another screen: answer it, without the greeting, menu or camera in the way.
    let asked: string | null = null;
    try {
      asked = sessionStorage.getItem(ASK_KEY);
      sessionStorage.removeItem(ASK_KEY);
    } catch {
      /* storage unavailable */
    }
    if (asked) {
      void assistant.sendText(asked);
      return;
    }
    assistant.greet();
    setMenuOpen(true);
    let autoCamera = true;
    try {
      autoCamera = localStorage.getItem(AUTO_CAMERA_KEY) !== "off";
    } catch {
      /* default: on */
    }
    if (autoCamera && isPhone()) window.dispatchEvent(new CustomEvent(CAMERA_EVENT, { detail: { action: "start" } }));
  }, [assistant, connection]);

  const compose = useCallback((value: string) => {
    setText(value);
    setTimeout(() => composer.current?.focus(), 50);
  }, []);

  useEffect(() => {
    if (connection === "unauthorized") window.location.reload(); // session expired: show sign-in
  }, [connection]);

  const submit = (e: FormEvent) => {
    e.preventDefault();
    void assistant.sendText(text);
    setText("");
  };

  const dot = { open: "bg-ok", connecting: "bg-amber", reconnecting: "bg-amber animate-pulse", unauthorized: "bg-danger", closed: "bg-danger" }[connection];
  const noText = connection === "open" && providers.text && providers.text.length === 0;
  const noVoice = connection === "open" && providers.stt && providers.stt.length === 0;

  return (
    <div className="mx-auto flex h-[calc(100dvh-env(safe-area-inset-top))] max-w-6xl flex-col">
      <header className="flex items-center justify-between gap-3 border-b border-line px-4 py-3">
        <div className="flex items-center gap-2">
          <span className={`h-2 w-2 rounded-full ${dot}`} title={connection} />
          <h1 className="font-mono text-sm tracking-widest">EphimerAI</h1>
          {connection !== "open" && <span className="font-mono text-[11px] text-amber">{connection}…</span>}
        </div>
        <div className="flex items-center gap-2 sm:gap-3">
          <button
            type="button"
            onClick={() => setMenuOpen(true)}
            className="flex items-center gap-1.5 rounded-full border border-cyan/50 px-3 py-1.5 text-sm text-cyan hover:bg-cyan/10"
          >
            <Icon name="grid" size={18} /> Menu
            {waiting > 0 && (
              <span className="grid h-5 min-w-5 place-items-center rounded-full bg-amber px-1 font-mono text-[11px] font-semibold text-obsidian" title={`${waiting} waiting for your approval`}>
                {waiting}
              </span>
            )}
          </button>
          {budget && (
            <span className="hidden font-mono text-[11px] text-muted sm:inline" title="Session budget">
              ${budget.cost_used_usd.toFixed(3)} / ${budget.cost_limit_usd.toFixed(2)}
            </span>
          )}
          <button type="button" onClick={assistant.clearFeed} className="hidden font-mono text-[11px] text-muted uppercase hover:text-ink sm:inline">
            Clear
          </button>
          <button
            type="button"
            onClick={() => setHelpOpen(true)}
            className="hidden rounded-md border border-line px-2.5 py-1 font-mono text-[11px] uppercase hover:border-cyan hover:text-cyan sm:inline"
          >
            Help
          </button>
          <Link href="/connections/" className="hidden rounded-md border border-line px-2.5 py-1 font-mono text-[11px] uppercase hover:border-cyan hover:text-cyan sm:inline">
            Connect
          </Link>
          <Link href="/settings/" className="hidden rounded-md border border-line px-2.5 py-1 font-mono text-[11px] uppercase hover:border-cyan hover:text-cyan sm:inline">
            Settings
          </Link>
          <Avatar me={me} />
        </div>
      </header>

      {(noText || noVoice) && (
        <p className="border-b border-amber/40 bg-amber/10 px-4 py-2 text-sm text-amber">
          {noText ? "No AI provider is set up yet." : "No speech-to-text provider is set up, so voice won't work."}{" "}
          <Link href="/settings/" className="underline">
            Add an API key in Settings
          </Link>
          .
        </p>
      )}

      <div className="flex min-h-0 flex-1 flex-col lg:grid lg:grid-cols-[minmax(320px,420px)_1fr]">
        <aside className="space-y-4 border-line p-3 sm:p-4 lg:overflow-y-auto lg:border-r">
          <VisionCapture assistant={assistant} />
          {desktop && <VoiceOrb assistant={assistant} />}
        </aside>

        <main className="flex min-h-0 flex-1 flex-col">
          <div className="min-h-0 flex-1 overflow-y-auto">
            <Feed assistant={assistant} />
          </div>
          <div className="border-t border-line bg-obsidian/95 p-3 pb-[max(0.75rem,env(safe-area-inset-bottom))] backdrop-blur">
            {!desktop && (
              <div className="mb-3">
                <VoiceOrb assistant={assistant} />
              </div>
            )}
            <RoleSwitcher assistant={assistant} />
            <form onSubmit={submit} className="flex gap-2">
              <input
                ref={composer}
                value={text}
                onChange={(e) => setText(e.target.value)}
                placeholder="Type a message…"
                enterKeyHint="send"
                className="min-w-0 flex-1 rounded-lg border border-line bg-charcoal px-3 py-2.5 text-sm outline-none focus:border-cyan"
              />
              <button type="submit" disabled={!text.trim()} className="rounded-lg bg-cyan px-4 text-sm font-medium text-obsidian disabled:opacity-40">
                Send
              </button>
            </form>
          </div>
        </main>
      </div>
      <HelpPanel open={helpOpen} onClose={() => setHelpOpen(false)} onAsk={(q) => void assistant.sendText(q)} />
      {menuOpen && (
        <FeatureMenu
          name={me.display_name}
          isAdmin={me.role === "owner" || me.role === "admin"}
          hasTextProvider={!(connection === "open" && providers.text && providers.text.length === 0)}
          onClose={() => setMenuOpen(false)}
          handlers={{
            onTalk: () => void (assistant.vadOn || assistant.toggleVad()),
            onCamera: () => window.dispatchEvent(new CustomEvent(CAMERA_EVENT, { detail: { action: "start" } })),
            onRecord: () => window.dispatchEvent(new CustomEvent(CAMERA_EVENT, { detail: { action: "arm" } })),
            onCompose: compose,
            onHelp: () => setHelpOpen(true),
          }}
        />
      )}
    </div>
  );
}

/** Someone who only entered the setup code: the assistant greets them and walks them through creating an account. */
function GuestOnboarding() {
  const assistant = useAssistant();
  return <Onboarding assistant={assistant} />;
}

export default function Page() {
  return <AuthGate>{(me) => (me.registered ? <Workspace me={me} /> : <GuestOnboarding />)}</AuthGate>;
}
