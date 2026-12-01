"use client";

import type { CitationSource } from "@/lib/useAssistant";

/** The passages the assistant used from the user's documents, so every answer can be checked. */
export default function Sources({ query, sources }: { query: string; sources: CitationSource[] }) {
  if (sources.length === 0) {
    return <p className="rounded-lg border border-line px-3 py-2 text-xs text-muted">No matching passages in your documents for “{query}”.</p>;
  }
  return (
    <details className="rounded-lg border border-line bg-charcoal px-3 py-2 text-sm" open>
      <summary className="cursor-pointer font-mono text-[11px] tracking-wide text-muted uppercase">
        Sources · {sources.length} for “{query}”
      </summary>
      <ol className="mt-2 space-y-2">
        {sources.map((s) => (
          <li key={s.n} className="space-y-0.5">
            <p>
              <span className="mr-1.5 font-mono text-xs text-cyan">[{s.n}]</span>
              <a href={`/api/documents/${s.doc_id}/download`} className="font-medium underline-offset-2 hover:underline">
                {s.title}
              </a>
              {s.where && <span className="text-xs text-muted"> · {s.where}</span>}
            </p>
            <p className="line-clamp-3 text-xs text-muted">{s.snippet}</p>
          </li>
        ))}
      </ol>
    </details>
  );
}
