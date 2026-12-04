"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import AuthGate from "@/components/AuthGate";
import { ApiError, api } from "@/lib/api";

type Totals = { calls: number; input_tokens: number; output_tokens: number; cached_share: number; cost_usd: number; avg_latency_ms: number; errors: number };
type Report = {
  days: number;
  scope: "organisation" | "you";
  totals: Totals & { requests: number };
  by_kind: (Totals & { kind: string; requests: number; cost_per_request_usd: number })[];
  by_model: (Totals & { model: string })[];
};

const money = (n: number) => `$${n.toFixed(n >= 1 ? 2 : 4)}`;
const count = (n: number) => n.toLocaleString();
const percent = (n: number) => `${Math.round(n * 100)}%`;
const seconds = (ms: number) => `${(ms / 1000).toFixed(1)} s`;

function Table({ head, rows }: { head: string[]; rows: string[][] }) {
  return (
    <div className="overflow-x-auto rounded-xl border border-line bg-charcoal">
      <table className="w-full text-sm">
        <thead>
          <tr className="border-b border-line text-left text-xs text-muted">
            {head.map((h, i) => (
              <th key={h} className={`px-3 py-2 font-medium ${i ? "text-right" : ""}`}>
                {h}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r[0]} className="border-b border-line last:border-0">
              {r.map((cell, i) => (
                <td key={head[i]} className={`px-3 py-2 whitespace-nowrap ${i ? "text-right font-mono text-xs" : ""}`}>
                  {cell}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function UsagePage() {
  const [days, setDays] = useState(30);
  const [report, setReport] = useState<Report>();
  const [error, setError] = useState<string>();

  useEffect(() => {
    setError(undefined);
    api<Report>(`/api/usage?days=${days}`)
      .then(setReport)
      .catch((e) => setError(e instanceof ApiError ? e.message : "Request failed."));
  }, [days]);

  return (
    <main className="mx-auto max-w-4xl space-y-5 px-4 py-6 pb-[calc(4rem+env(safe-area-inset-bottom))]">
      <header className="flex items-center justify-between">
        <Link href="/" className="font-mono text-sm text-muted hover:text-cyan">
          ← Back to assistant
        </Link>
        <Link href="/activity/" className="font-mono text-sm text-muted hover:text-cyan">
          Activity
        </Link>
      </header>
      <div>
        <h1 className="text-2xl font-semibold">Usage and cost</h1>
        <p className="text-sm text-muted">
          Calls to language models by {report?.scope === "organisation" ? "everyone in your organisation" : "you"}. Costs are estimates from list prices; speech, images, video and document
          embeddings are not included. No message content is stored here.
        </p>
      </div>
      <select value={days} onChange={(e) => setDays(Number(e.target.value))} aria-label="Period" className="rounded-lg border border-line bg-obsidian px-2 py-1.5 text-sm">
        <option value={1}>Last 24 hours</option>
        <option value={7}>Last 7 days</option>
        <option value={30}>Last 30 days</option>
        <option value={365}>Last year</option>
      </select>

      {error && <p className="rounded-lg border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-danger">{error}</p>}
      {report && report.totals.calls === 0 && <p className="text-sm text-muted">Nothing recorded in this period yet.</p>}
      {report && report.totals.calls > 0 && (
        <>
          <p className="text-sm">
            <strong>{money(report.totals.cost_usd)}</strong> for {count(report.totals.requests)} requests ({count(report.totals.calls)} model calls). {percent(report.totals.cached_share)} of input came from
            the cache. {report.totals.errors > 0 && `${count(report.totals.errors)} calls failed.`}
          </p>
          <h2 className="text-sm font-semibold text-muted">By kind of request</h2>
          <Table
            head={["Kind", "Requests", "Calls", "Cost", "Per request", "Input", "Cached", "Output", "Avg call"]}
            rows={report.by_kind.map((k) => [k.kind, count(k.requests), count(k.calls), money(k.cost_usd), money(k.cost_per_request_usd), count(k.input_tokens), percent(k.cached_share), count(k.output_tokens), seconds(k.avg_latency_ms)])}
          />
          <h2 className="text-sm font-semibold text-muted">By model</h2>
          <Table
            head={["Model", "Calls", "Cost", "Input", "Cached", "Output", "Avg call"]}
            rows={report.by_model.map((m) => [m.model, count(m.calls), money(m.cost_usd), count(m.input_tokens), percent(m.cached_share), count(m.output_tokens), seconds(m.avg_latency_ms)])}
          />
        </>
      )}
    </main>
  );
}

export default function Usage() {
  return <AuthGate>{() => <UsagePage />}</AuthGate>;
}
