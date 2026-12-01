"use client";

import { BACKEND_URL } from "@/lib/api";

export function GeneratedMedia({ kind, url, prompt, model }: { kind: "image" | "video"; url: string; prompt?: string; model?: string }) {
  const src = BACKEND_URL + url;
  return (
    <figure className="overflow-hidden rounded-xl border border-line bg-panel">
      {kind === "image" ? (
        <a href={src} target="_blank" rel="noreferrer">
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img src={src} alt={prompt ?? "Generated image"} className="max-h-[480px] w-full object-contain" />
        </a>
      ) : (
        <video src={src} controls playsInline className="max-h-[480px] w-full bg-black" />
      )}
      {(prompt || model) && (
        <figcaption className="flex justify-between gap-2 px-3 py-2 text-xs text-muted">
          <span className="line-clamp-2">{prompt}</span>
          {model && <span className="shrink-0 font-mono">{model}</span>}
        </figcaption>
      )}
    </figure>
  );
}

export function VideoJobStatus({ status, prompt, error }: { status: string; prompt?: string; error?: string }) {
  const failed = status === "failed";
  return (
    <div className={`flex items-center gap-3 rounded-xl border px-3 py-2.5 text-sm ${failed ? "border-danger/50" : "border-line"} bg-panel`}>
      {!failed && status !== "succeeded" && <span className="h-3 w-3 animate-spin rounded-full border-2 border-cyan border-t-transparent" />}
      <div className="min-w-0">
        <p className="font-mono text-[11px] text-muted uppercase">Video · {status}</p>
        {prompt && <p className="truncate">{prompt}</p>}
        {error && <p className="text-xs text-danger">{error}</p>}
      </div>
    </div>
  );
}

type Row = Record<string, unknown>;

/** Renders a tool's JSON output: tables for record lists (ERP, email search), key/value otherwise. */
export function DataResult({ name, content }: { name: string; content: string }) {
  let data: unknown;
  try {
    data = JSON.parse(content);
  } catch {
    return null; // plain-text results are already summarized by the assistant
  }
  const rows = extractRows(data);
  return (
    <details className="group rounded-xl border border-line bg-panel text-sm" open={rows !== null && rows.length <= 8}>
      <summary className="flex cursor-pointer items-center justify-between px-3 py-2 font-mono text-[11px] text-muted uppercase">
        <span>{name.replaceAll("_", " ")}</span>
        <span>{rows ? `${rows.length} row${rows.length === 1 ? "" : "s"}` : "result"}</span>
      </summary>
      <div className="max-h-80 overflow-auto border-t border-line">
        {rows && rows.length ? <Table rows={rows} /> : <KeyValues data={data} />}
      </div>
    </details>
  );
}

function extractRows(data: unknown): Row[] | null {
  if (Array.isArray(data) && data.every(isRow)) return data;
  if (isRow(data)) {
    for (const key of ["records", "messages", "data", "results"]) {
      const value = data[key];
      if (Array.isArray(value) && value.every(isRow)) return value;
    }
  }
  return null;
}

function isRow(value: unknown): value is Row {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function cell(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (Array.isArray(value) && value.length === 2 && typeof value[1] === "string") return value[1]; // Odoo many2one
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}

function Table({ rows }: { rows: Row[] }) {
  const columns = Array.from(new Set(rows.flatMap((r) => Object.keys(r)))).slice(0, 8);
  return (
    <table className="w-full text-left text-xs">
      <thead className="sticky top-0 bg-charcoal">
        <tr>
          {columns.map((c) => (
            <th key={c} className="px-3 py-2 font-mono font-normal whitespace-nowrap text-muted">
              {c}
            </th>
          ))}
        </tr>
      </thead>
      <tbody>
        {rows.map((row, i) => (
          <tr key={i} className="border-t border-line">
            {columns.map((c) => (
              <td key={c} className="max-w-[220px] truncate px-3 py-1.5 font-mono" title={cell(row[c])}>
                {cell(row[c])}
              </td>
            ))}
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function KeyValues({ data }: { data: unknown }) {
  if (!isRow(data)) return <pre className="p-3 font-mono text-xs whitespace-pre-wrap">{JSON.stringify(data, null, 2)}</pre>;
  return (
    <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 p-3 text-xs">
      {Object.entries(data).map(([k, v]) => (
        <div key={k} className="contents">
          <dt className="font-mono text-muted">{k}</dt>
          <dd className="break-words">{cell(v)}</dd>
        </div>
      ))}
    </dl>
  );
}
