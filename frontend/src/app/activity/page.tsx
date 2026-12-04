"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import AuthGate from "@/components/AuthGate";
import { ApiError, api, BACKEND_URL } from "@/lib/api";

type Entry = {
  seq: number | null;
  id: number;
  ts: string;
  action: string;
  decision: string;
  status: string;
  detail: string | null;
  params: Record<string, unknown>;
  approval_id: string | null;
  tokens: number;
  cost_usd: number;
};
type Listing = { entries: Entry[]; next_before_id: number | null; actions: string[] };
type Verify = { ok: boolean; checked: number; legacy_unchained: number; head_hash: string; problems: { seq: number; kind: string; message: string }[]; deep: { compared: number; differs: number[]; missing_from_database: number[]; not_in_copy: number } | null };

const DECISIONS = ["auto", "approved", "rejected", "timeout", "denied"];
const STATUSES = ["ok", "error", "skipped", "parked", "expired"];
const errorText = (err: unknown) => (err instanceof ApiError ? err.message : "Request failed.");
const tone = (e: Entry) => (e.status === "error" || e.decision === "denied" ? "text-danger" : e.decision === "rejected" || e.status === "skipped" || e.status === "parked" || e.status === "expired" ? "text-amber" : "text-ok");
const select = "rounded-lg border border-line bg-obsidian px-2 py-1.5 text-sm outline-none focus:border-cyan";

function ActivityPage() {
  const [filters, setFilters] = useState({ action: "", decision: "", status: "", q: "" });
  const [entries, setEntries] = useState<Entry[]>([]);
  const [actions, setActions] = useState<string[]>([]);
  const [next, setNext] = useState<number | null>(null);
  const [open, setOpen] = useState<number>();
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string>();
  const [verify, setVerify] = useState<Verify>();
  const [verifying, setVerifying] = useState(false);

  const query = useCallback(
    (extra: Record<string, string> = {}) => {
      const p = new URLSearchParams({ ...extra });
      for (const [k, v] of Object.entries(filters)) if (v) p.set(k, v);
      return p;
    },
    [filters],
  );

  const load = useCallback(
    async (more = false) => {
      setLoading(true);
      setError(undefined);
      try {
        const r = await api<Listing>(`/api/audit?${query({ limit: "50", ...(more && next ? { before_id: String(next) } : {}) })}`);
        setEntries((old) => (more ? [...old, ...r.entries] : r.entries));
        setNext(r.next_before_id);
        setActions(r.actions);
      } catch (err) {
        setError(errorText(err));
      } finally {
        setLoading(false);
      }
    },
    [next, query],
  );

  useEffect(() => {
    const t = setTimeout(() => void load(false), filters.q ? 300 : 0);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filters]);

  const runVerify = async (deep: boolean) => {
    setVerifying(true);
    try {
      setVerify(await api<Verify>(`/api/audit/verify?deep=${deep}`));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setVerifying(false);
    }
  };

  return (
    <main className="mx-auto max-w-4xl space-y-5 px-4 py-6 pb-[calc(4rem+env(safe-area-inset-bottom))]">
      <header className="flex items-center justify-between">
        <Link href="/" className="font-mono text-sm text-muted hover:text-cyan">
          ← Back to assistant
        </Link>
        <nav className="flex gap-4">
          <Link href="/usage/" className="font-mono text-sm text-muted hover:text-cyan">
            Usage and cost
          </Link>
          <Link href="/approvals/" className="font-mono text-sm text-muted hover:text-cyan">
            Approvals
          </Link>
        </nav>
      </header>
      <div>
        <h1 className="text-2xl font-semibold">Activity log</h1>
        <p className="text-sm text-muted">Everything the assistant did or tried to do for you, and what you decided. Entries are chained together so any later edit or deletion is detectable.</p>
      </div>

      <section className="flex flex-wrap items-center gap-2 rounded-xl border border-line bg-charcoal p-3">
        <input value={filters.q} onChange={(e) => setFilters({ ...filters, q: e.target.value })} placeholder="Search…" aria-label="Search" className={`${select} min-w-0 flex-1`} />
        <select value={filters.action} onChange={(e) => setFilters({ ...filters, action: e.target.value })} aria-label="Action" className={select}>
          <option value="">All actions</option>
          {actions.map((a) => (
            <option key={a}>{a}</option>
          ))}
        </select>
        <select value={filters.decision} onChange={(e) => setFilters({ ...filters, decision: e.target.value })} aria-label="Decision" className={select}>
          <option value="">Any decision</option>
          {DECISIONS.map((d) => (
            <option key={d}>{d}</option>
          ))}
        </select>
        <select value={filters.status} onChange={(e) => setFilters({ ...filters, status: e.target.value })} aria-label="Outcome" className={select}>
          <option value="">Any outcome</option>
          {STATUSES.map((s) => (
            <option key={s}>{s}</option>
          ))}
        </select>
      </section>

      <div className="flex flex-wrap items-center gap-3 text-sm">
        <a className="text-cyan underline" href={`${BACKEND_URL}/api/audit/export?${query({ format: "csv" })}`}>
          Export CSV
        </a>
        <a className="text-cyan underline" href={`${BACKEND_URL}/api/audit/export?${query({ format: "jsonl" })}`}>
          Export JSONL
        </a>
        <button type="button" disabled={verifying} onClick={() => void runVerify(true)} className="rounded-lg border border-line px-3 py-1.5 hover:border-cyan disabled:opacity-40">
          {verifying ? "Checking…" : "Verify integrity"}
        </button>
      </div>

      {verify && (
        <div className={`space-y-1 rounded-xl border p-3 text-sm ${verify.ok ? "border-ok/40 bg-ok/10" : "border-danger/50 bg-danger/10"}`}>
          <p className={`font-medium ${verify.ok ? "text-ok" : "text-danger"}`}>
            {verify.ok ? `Intact: ${verify.checked} entries chain correctly${verify.deep ? " and match the off-database copy" : ""}.` : "Problems found. The log was changed after it was written."}
          </p>
          {verify.problems.slice(0, 6).map((p) => (
            <p key={`${p.seq}-${p.kind}`} className="text-xs text-danger">
              Entry {p.seq}: {p.message}
            </p>
          ))}
          {verify.deep && verify.deep.missing_from_database.length > 0 && <p className="text-xs text-danger">Entries only in the copy: {verify.deep.missing_from_database.join(", ")}</p>}
          <p className="font-mono text-[11px] text-muted">head {verify.head_hash.slice(0, 16)}…{verify.legacy_unchained ? ` · ${verify.legacy_unchained} earlier entries not yet sealed` : ""}</p>
        </div>
      )}

      {error && <p className="rounded-lg border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-danger">{error}</p>}
      <ul className="divide-y divide-line rounded-xl border border-line bg-charcoal">
        {entries.map((e) => (
          <li key={e.id} className="p-3">
            <button type="button" onClick={() => setOpen(open === e.id ? undefined : e.id)} className="flex w-full flex-wrap items-baseline gap-x-3 gap-y-0.5 text-left">
              <span className="font-mono text-xs text-muted">{new Date(e.ts).toLocaleString()}</span>
              <span className="font-medium">{e.action}</span>
              <span className={`font-mono text-xs uppercase ${tone(e)}`}>
                {e.decision} · {e.status}
              </span>
              {e.approval_id && <span className="rounded border border-line px-1.5 text-[10px] text-muted">approval</span>}
            </button>
            {e.detail && <p className="mt-0.5 text-sm text-muted">{e.detail}</p>}
            {open === e.id && (
              <pre className="mt-2 overflow-x-auto rounded bg-obsidian p-2 font-mono text-xs whitespace-pre-wrap">
                {JSON.stringify({ entry: e.seq, params: e.params, tokens: e.tokens, cost_usd: e.cost_usd }, null, 2)}
              </pre>
            )}
          </li>
        ))}
        {entries.length === 0 && !loading && <li className="p-4 text-sm text-muted">No entries match.</li>}
      </ul>
      {next && (
        <button type="button" disabled={loading} onClick={() => void load(true)} className="w-full rounded-lg border border-line py-2 text-sm hover:border-cyan disabled:opacity-40">
          {loading ? "Loading…" : "Load more"}
        </button>
      )}
    </main>
  );
}

export default function Activity() {
  return <AuthGate>{() => <ActivityPage />}</AuthGate>;
}
