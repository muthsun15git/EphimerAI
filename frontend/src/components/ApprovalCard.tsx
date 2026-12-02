"use client";

import { useEffect, useState } from "react";
import type { ApprovalState } from "@/lib/useAssistant";

type Props = {
  id: string;
  label: string;
  summary: string;
  params: Record<string, unknown>;
  expiresAt: string;
  state: ApprovalState;
  parked?: boolean;
  result?: string;
  note?: string;
  onRespond: (id: string, approved: boolean, params?: Record<string, unknown>) => void;
};

const LONG_TEXT = new Set(["body", "text", "content", "message"]);

/** Human-in-the-loop gate: the action runs only after Approve. Text fields are editable. */
export default function ApprovalCard({ id, label, summary, params, expiresAt, state, parked, result, note, onRespond }: Props) {
  const [draft, setDraft] = useState<Record<string, string>>(() =>
    Object.fromEntries(Object.entries(params).map(([k, v]) => [k, typeof v === "string" ? v : JSON.stringify(v, null, 2)])),
  );
  const [error, setError] = useState<string>();
  const [remaining, setRemaining] = useState(() => secondsLeft(expiresAt));

  useEffect(() => {
    if (state !== "pending") return;
    const timer = setInterval(() => setRemaining(secondsLeft(expiresAt)), 1000);
    return () => clearInterval(timer);
  }, [expiresAt, state]);

  const approve = () => {
    const edited: Record<string, unknown> = {};
    for (const [key, original] of Object.entries(params)) {
      const value = draft[key];
      if (typeof original === "string") {
        if (value !== original) edited[key] = value;
        continue;
      }
      try {
        const parsed = JSON.parse(value);
        if (JSON.stringify(parsed) !== JSON.stringify(original)) edited[key] = parsed;
      } catch {
        setError(`"${key}" is not valid JSON.`);
        return;
      }
    }
    onRespond(id, true, Object.keys(edited).length ? { ...params, ...edited } : undefined);
  };

  const pending = state === "pending" && remaining > 0;
  const tone = {
    pending: "border-amber", approved: "border-ok", rejected: "border-line", expired: "border-line", executed: "border-ok", failed: "border-danger",
  }[state];
  const until = new Date(expiresAt).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });

  return (
    <article className={`space-y-3 rounded-xl border-2 ${tone} bg-panel p-4`} aria-live="assertive">
      <header className="flex items-start justify-between gap-3">
        <div>
          <p className="font-mono text-[11px] tracking-widest text-amber uppercase">Approval needed</p>
          <h3 className="text-base font-semibold">{label}</h3>
          {summary && <p className="text-sm text-muted">{summary}</p>}
          {parked && pending && (
            <p className="mt-1 text-xs text-amber">
              Nobody answered in time, so this is waiting in your Approvals inbox. You can still approve it until {until}.
            </p>
          )}
        </div>
        <span className="shrink-0 font-mono text-xs text-muted">
          {state === "pending" ? (remaining > 0 ? `${Math.floor(remaining / 60)}:${String(remaining % 60).padStart(2, "0")}` : "expired") : state}
        </span>
      </header>

      <dl className="space-y-2">
        {Object.entries(params).map(([key, original]) => {
          const long = LONG_TEXT.has(key) || typeof original !== "string" || String(original).length > 80;
          return (
            <div key={key} className="space-y-1">
              <dt className="font-mono text-[11px] text-muted uppercase">{key.replaceAll("_", " ")}</dt>
              <dd>
                {pending ? (
                  long ? (
                    <textarea
                      value={draft[key]}
                      onChange={(e) => setDraft({ ...draft, [key]: e.target.value })}
                      rows={Math.min(10, Math.max(3, draft[key].split("\n").length))}
                      className={`w-full rounded-md border border-line bg-obsidian px-2 py-1.5 text-sm outline-none focus:border-cyan ${typeof original === "string" ? "" : "font-mono text-xs"}`}
                    />
                  ) : (
                    <input
                      value={draft[key]}
                      onChange={(e) => setDraft({ ...draft, [key]: e.target.value })}
                      className="w-full rounded-md border border-line bg-obsidian px-2 py-1.5 text-sm outline-none focus:border-cyan"
                    />
                  )
                ) : (
                  <p className="text-sm break-words whitespace-pre-wrap">{draft[key]}</p>
                )}
              </dd>
            </div>
          );
        })}
      </dl>

      {error && <p className="text-xs text-danger">{error}</p>}
      {note && <p className={`text-xs ${state === "failed" ? "text-danger" : "text-amber"}`}>{note}</p>}
      {state === "executed" && <p className="rounded-md bg-ok/10 px-2 py-1.5 text-sm text-ok">Done{result ? `: ${result}` : "."}</p>}
      {pending && (
        <div className="grid grid-cols-2 gap-2">
          <button type="button" onClick={() => onRespond(id, false)} className="rounded-lg border border-line py-2.5 text-sm hover:border-danger hover:text-danger">
            Reject
          </button>
          <button type="button" onClick={approve} className="rounded-lg bg-amber py-2.5 text-sm font-semibold text-obsidian">
            Approve
          </button>
        </div>
      )}
    </article>
  );
}

function secondsLeft(iso: string): number {
  return Math.max(0, Math.round((new Date(iso).getTime() - Date.now()) / 1000));
}
