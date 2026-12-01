"use client";

import Link from "next/link";
import { type FormEvent, useEffect, useState } from "react";
import AuthGate from "@/components/AuthGate";
import Feed from "@/components/Feed";
import { HelpPanel } from "@/components/Help";
import VisionCapture from "@/components/VisionCapture";
import VoiceOrb from "@/components/VoiceOrb";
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

function Workspace() {
  const assistant = useAssistant();
  const { connection, budget, providers } = assistant;
  const [text, setText] = useState("");
  const [helpOpen, setHelpOpen] = useState(false);
  const desktop = useIsDesktop();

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
          <h1 className="font-mono text-sm tracking-widest uppercase">Claw</h1>
          {connection !== "open" && <span className="font-mono text-[11px] text-amber">{connection}…</span>}
        </div>
        <div className="flex items-center gap-3">
          {budget && (
            <span className="hidden font-mono text-[11px] text-muted sm:inline" title="Session budget">
              ${budget.cost_used_usd.toFixed(3)} / ${budget.cost_limit_usd.toFixed(2)}
            </span>
          )}
          <button type="button" onClick={assistant.clearFeed} className="font-mono text-[11px] text-muted uppercase hover:text-ink">
            Clear
          </button>
          <button
            type="button"
            onClick={() => setHelpOpen(true)}
            className="rounded-md border border-line px-2.5 py-1 font-mono text-[11px] uppercase hover:border-cyan hover:text-cyan"
          >
            Help
          </button>
          <Link href="/connections/" className="rounded-md border border-line px-2.5 py-1 font-mono text-[11px] uppercase hover:border-cyan hover:text-cyan">
            Connect
          </Link>
          <Link href="/settings/" className="rounded-md border border-line px-2.5 py-1 font-mono text-[11px] uppercase hover:border-cyan hover:text-cyan">
            Settings
          </Link>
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
            <form onSubmit={submit} className="flex gap-2">
              <input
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
    </div>
  );
}

export default function Page() {
  return <AuthGate>{() => <Workspace />}</AuthGate>;
}
