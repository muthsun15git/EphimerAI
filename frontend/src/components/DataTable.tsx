"use client";

import { useState } from "react";

type Props = { title: string; sql: string; columns: string[]; rows: (string | number | boolean | null)[][]; truncated: boolean };

const fmt = (v: string | number | boolean | null) => (v === null ? "NULL" : typeof v === "number" ? v.toLocaleString(undefined, { maximumFractionDigits: 6 }) : String(v));

/** A query result: the table the user asked for, plus the SQL that produced it so it can be checked. */
export default function DataTable({ title, sql, columns, rows, truncated }: Props) {
  const [showSql, setShowSql] = useState(false);
  return (
    <div className="space-y-2 rounded-lg border border-line bg-charcoal p-3 text-sm">
      <div className="flex items-center justify-between gap-2">
        <p className="font-mono text-[11px] tracking-wide text-muted uppercase">
          {title} · {rows.length} row{rows.length === 1 ? "" : "s"}
        </p>
        <button type="button" onClick={() => setShowSql((s) => !s)} className="text-xs text-cyan hover:underline">
          {showSql ? "Hide SQL" : "Show SQL"}
        </button>
      </div>
      {showSql && <pre className="overflow-x-auto rounded bg-obsidian p-2 font-mono text-xs whitespace-pre-wrap">{sql}</pre>}
      {rows.length === 0 ? (
        <p className="text-xs text-muted">No rows.</p>
      ) : (
        <div className="max-h-80 overflow-auto rounded border border-line">
          <table className="w-full border-collapse text-left text-xs">
            <thead className="sticky top-0 bg-obsidian">
              <tr>
                {columns.map((c) => (
                  <th key={c} className="border-b border-line px-2 py-1.5 font-medium whitespace-nowrap">
                    {c}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((r, i) => (
                <tr key={i} className="odd:bg-white/[0.02]">
                  {r.map((v, j) => (
                    <td key={j} className={`px-2 py-1 whitespace-nowrap ${typeof v === "number" ? "text-right font-mono" : ""} ${v === null ? "text-muted" : ""}`}>
                      {fmt(v)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {truncated && <p className="text-xs text-amber">Showing the first {rows.length} rows; more exist. Ask for totals or a top-N to see the rest.</p>}
    </div>
  );
}
