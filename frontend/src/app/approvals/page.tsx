"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import ApprovalCard from "@/components/ApprovalCard";
import AuthGate from "@/components/AuthGate";
import { ApiError, api } from "@/lib/api";

type Item = {
  id: string;
  tool: string;
  label: string;
  summary: string;
  params: Record<string, unknown>;
  status: "pending" | "approved" | "rejected" | "expired" | "cancelled" | "executed" | "failed";
  parked: boolean;
  created_at: string;
  expires_at: string;
  decided_at: string | null;
  executed_at: string | null;
  result: string | null;
  error: string | null;
};
type Listing = { approvals: Item[]; pending_count: number };

const errorText = (err: unknown) => (err instanceof ApiError ? err.message : "Request failed.");
const STATUS: Record<Item["status"], { text: string; cls: string }> = {
  pending: { text: "Waiting", cls: "border-amber/50 text-amber" },
  approved: { text: "Approved", cls: "border-ok/40 text-ok" },
  executed: { text: "Done", cls: "border-ok/40 text-ok" },
  failed: { text: "Failed", cls: "border-danger/50 text-danger" },
  rejected: { text: "Rejected", cls: "border-line text-muted" },
  expired: { text: "Expired", cls: "border-line text-muted" },
  cancelled: { text: "Withdrawn", cls: "border-line text-muted" },
};

function HistoryRow({ item }: { item: Item }) {
  const [open, setOpen] = useState(false);
  const st = STATUS[item.status];
  return (
    <li className="space-y-1.5 rounded-xl border border-line bg-charcoal p-3">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-medium">{item.label}</span>
        <span className={`rounded-full border px-2 py-0.5 font-mono text-[10px] uppercase ${st.cls}`}>{st.text}</span>
        <span className="ml-auto text-xs text-muted">{new Date(item.created_at).toLocaleString()}</span>
      </div>
      {item.summary && <p className="text-sm text-muted">{item.summary}</p>}
      {item.result && <p className="text-sm text-ok">Result: {item.result}</p>}
      {item.error && <p className="text-sm text-danger">{item.error}</p>}
      <button type="button" onClick={() => setOpen((o) => !o)} className="text-xs text-cyan hover:underline">
        {open ? "Hide details" : "Show details"}
      </button>
      {open && <pre className="overflow-x-auto rounded bg-obsidian p-2 font-mono text-xs whitespace-pre-wrap">{JSON.stringify(item.params, null, 2)}</pre>}
    </li>
  );
}

function ApprovalsPage() {
  const [tab, setTab] = useState<"pending" | "history">("pending");
  const [data, setData] = useState<Listing>();
  const [message, setMessage] = useState<{ ok: boolean; text: string }>();

  const load = useCallback(() => {
    api<Listing>(`/api/approvals?scope=${tab}`).then(setData).catch((e) => setMessage({ ok: false, text: errorText(e) }));
  }, [tab]);

  useEffect(() => {
    setData(undefined);
    load();
    const timer = setInterval(load, 5000); // another device may answer, or one may expire
    const onFocus = () => load();
    window.addEventListener("focus", onFocus);
    return () => {
      clearInterval(timer);
      window.removeEventListener("focus", onFocus);
    };
  }, [load]);

  const respond = async (id: string, approved: boolean, params?: Record<string, unknown>) => {
    setMessage(undefined);
    try {
      const r = await api<{ status: string; result?: string; error?: string }>(`/api/approvals/${id}/decision`, {
        method: "POST",
        body: JSON.stringify({ approved, params }),
      });
      setMessage(
        r.status === "executed" ? { ok: true, text: `Done${r.result ? `: ${r.result}` : "."}` }
        : r.status === "failed" ? { ok: false, text: r.error ?? "It couldn't be completed." }
        : { ok: true, text: approved ? "Approved." : "Rejected." },
      );
    } catch (err) {
      setMessage({ ok: false, text: errorText(err) });
    }
    load();
  };

  return (
    <main className="mx-auto max-w-2xl space-y-5 px-4 py-6 pb-[calc(4rem+env(safe-area-inset-bottom))]">
      <header className="flex items-center justify-between">
        <Link href="/" className="font-mono text-sm text-muted hover:text-cyan">
          ← Back to assistant
        </Link>
        <Link href="/activity/" className="font-mono text-sm text-muted hover:text-cyan">
          Activity log
        </Link>
      </header>
      <div>
        <h1 className="text-2xl font-semibold">Approvals</h1>
        <p className="text-sm text-muted">
          Anything I want to send, post or change waits here for your OK. If you didn&apos;t answer in the conversation, it stays here for a while, and you can approve it from any device.
        </p>
      </div>
      <div className="flex gap-2" role="tablist">
        {(["pending", "history"] as const).map((t) => (
          <button
            key={t}
            type="button"
            role="tab"
            aria-selected={tab === t}
            onClick={() => setTab(t)}
            className={`rounded-lg border px-3 py-1.5 text-sm ${tab === t ? "border-cyan text-cyan" : "border-line text-muted hover:border-cyan"}`}
          >
            {t === "pending" ? `Waiting${data && tab === "pending" ? ` (${data.pending_count})` : ""}` : "History"}
          </button>
        ))}
      </div>
      {message && <p className={`rounded-lg border px-3 py-2 text-sm ${message.ok ? "border-ok/40 bg-ok/10 text-ok" : "border-danger/40 bg-danger/10 text-danger"}`}>{message.text}</p>}

      {!data ? (
        <p className="text-sm text-muted">Loading…</p>
      ) : tab === "pending" ? (
        data.approvals.length === 0 ? (
          <p className="rounded-xl border border-line bg-charcoal p-4 text-sm text-muted">Nothing is waiting for you.</p>
        ) : (
          <div className="space-y-4">
            {data.approvals.map((a) => (
              <ApprovalCard key={a.id} id={a.id} label={a.label} summary={a.summary} params={a.params} expiresAt={a.expires_at} state="pending" parked={a.parked} onRespond={(id, ok, p) => void respond(id, ok, p)} />
            ))}
          </div>
        )
      ) : data.approvals.length === 0 ? (
        <p className="rounded-xl border border-line bg-charcoal p-4 text-sm text-muted">No past approvals yet.</p>
      ) : (
        <ul className="space-y-3">{data.approvals.map((a) => <HistoryRow key={a.id} item={a} />)}</ul>
      )}
    </main>
  );
}

export default function Approvals() {
  return <AuthGate>{() => <ApprovalsPage />}</AuthGate>;
}
