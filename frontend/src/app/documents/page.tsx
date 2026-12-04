"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { type DragEvent, useCallback, useEffect, useRef, useState } from "react";
import AuthGate from "@/components/AuthGate";
import { ApiError, api, BACKEND_URL } from "@/lib/api";
import { ASK_KEY } from "@/lib/prefs";

type Doc = {
  id: string;
  title: string;
  source: string;
  size: number;
  status: "pending" | "indexing" | "ready" | "error";
  error: string | null;
  pages: number;
  chunks: number;
  contextual: boolean;
};
type Passage = { n: number; title: string; where: string; text: string; score: number };
type DocsResponse = { documents: Doc[]; supported: string[]; max_mb: number };

const errorText = (err: unknown) => (err instanceof ApiError ? err.message : "Request failed.");
const sizeText = (n: number) => (n > 1048576 ? `${(n / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round(n / 1024))} KB`);
const sourceText = (s: string) => (s === "upload" ? "Uploaded" : s.split(":")[0].replace("_", " "));

const STATUS: Record<Doc["status"], { text: string; cls: string }> = {
  pending: { text: "Queued", cls: "border-line text-muted" },
  indexing: { text: "Indexing…", cls: "border-amber/50 text-amber" },
  ready: { text: "Ready", cls: "border-ok/40 text-ok" },
  error: { text: "Failed", cls: "border-danger/50 text-danger" },
};

function DocumentsPage() {
  const [data, setData] = useState<DocsResponse>();
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<{ ok: boolean; text: string }>();
  const [over, setOver] = useState(false);
  const [query, setQuery] = useState("");
  const [passages, setPassages] = useState<Passage[]>();
  const [searching, setSearching] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const router = useRouter();

  // The assistant writes the answer, so send the question to the conversation. Session storage rather than the
  // address, so that no outside link can make the assistant act on a message the person didn't send.
  const ask = (question: string) => {
    try {
      sessionStorage.setItem(ASK_KEY, question);
    } catch {
      setMessage({ ok: false, text: "Couldn't pass the question on. Type it on the assistant screen instead." });
      return;
    }
    router.push("/");
  };

  const load = useCallback(() => api<DocsResponse>("/api/documents").then(setData).catch((e) => setMessage({ ok: false, text: errorText(e) })), []);
  useEffect(() => {
    void load();
  }, [load]);

  // Poll while anything is still being indexed.
  const working = data?.documents.some((d) => d.status === "pending" || d.status === "indexing");
  useEffect(() => {
    if (!working) return;
    const t = setInterval(() => void load(), 2000);
    return () => clearInterval(t);
  }, [working, load]);

  const upload = async (files: FileList | File[]) => {
    if (!files.length) return;
    setBusy(true);
    setMessage(undefined);
    const form = new FormData();
    for (const f of Array.from(files)) form.append("files", f);
    try {
      const r = await api<{ documents: Doc[]; rejected: { title: string; error: string }[] }>("/api/documents", { method: "POST", body: form });
      if (r.rejected.length) setMessage({ ok: false, text: r.rejected.map((x) => `${x.title}: ${x.error}`).join(" ") });
      await load();
    } catch (err) {
      setMessage({ ok: false, text: errorText(err) });
    } finally {
      setBusy(false);
      if (input.current) input.current.value = "";
    }
  };

  const onDrop = (e: DragEvent) => {
    e.preventDefault();
    setOver(false);
    void upload(e.dataTransfer.files);
  };

  const act = async (path: string, method: string) => {
    try {
      await api(path, { method });
      await load();
    } catch (err) {
      setMessage({ ok: false, text: errorText(err) });
    }
  };

  const search = async () => {
    if (!query.trim()) return;
    setSearching(true);
    setPassages(undefined);
    try {
      setPassages((await api<{ passages: Passage[] }>("/api/documents/search", { method: "POST", body: JSON.stringify({ query }) })).passages);
    } catch (err) {
      setMessage({ ok: false, text: errorText(err) });
    } finally {
      setSearching(false);
    }
  };

  const ready = data?.documents.filter((d) => d.status === "ready").length ?? 0;

  return (
    <main className="mx-auto max-w-3xl space-y-6 px-4 py-6 pb-[calc(4rem+env(safe-area-inset-bottom))]">
      <header className="flex items-center justify-between">
        <Link href="/" className="font-mono text-sm text-muted hover:text-cyan">
          ← Back to assistant
        </Link>
        <Link href="/connections/" className="font-mono text-sm text-muted hover:text-cyan">
          Connections
        </Link>
      </header>
      <div>
        <h1 className="text-2xl font-semibold">Documents</h1>
        <p className="text-sm text-muted">
          Files the assistant can search and cite. Ask things like “what does our travel policy say about meals?” by voice or text.
        </p>
      </div>

      <div
        onDragOver={(e) => {
          e.preventDefault();
          setOver(true);
        }}
        onDragLeave={() => setOver(false)}
        onDrop={onDrop}
        className={`rounded-xl border-2 border-dashed p-6 text-center ${over ? "border-cyan bg-cyan/5" : "border-line"}`}
      >
        <p className="text-sm">Drop files here, or</p>
        <button
          type="button"
          disabled={busy}
          onClick={() => input.current?.click()}
          className="mt-2 rounded-lg bg-cyan px-4 py-2 text-sm font-medium text-obsidian disabled:opacity-40"
        >
          {busy ? "Uploading…" : "Choose files"}
        </button>
        <input ref={input} type="file" multiple hidden accept={data?.supported.join(",")} onChange={(e) => e.target.files && void upload(e.target.files)} />
        {data && (
          <p className="mt-2 text-[11px] text-muted">
            {data.supported.join(" ")} · up to {data.max_mb} MB each
          </p>
        )}
      </div>

      {message && <p className={`rounded-lg border px-3 py-2 text-sm ${message.ok ? "border-ok/40 text-ok" : "border-danger/40 bg-danger/10 text-danger"}`}>{message.text}</p>}

      <section className="space-y-3">
        <h2 className="text-sm font-semibold text-muted">Your documents {data && `(${data.documents.length})`}</h2>
        {data?.documents.length === 0 && <p className="text-sm text-muted">Nothing here yet. Upload a file to get started.</p>}
        {data?.documents.map((d) => (
          <div key={d.id} className="space-y-1.5 rounded-xl border border-line bg-charcoal p-4">
            <div className="flex flex-wrap items-center gap-2">
              <h3 className="min-w-0 flex-1 truncate font-medium">{d.title}</h3>
              <span className={`rounded-full border px-2 py-0.5 font-mono text-[10px] uppercase ${STATUS[d.status].cls}`}>{STATUS[d.status].text}</span>
            </div>
            <p className="text-xs text-muted">
              {sourceText(d.source)} · {sizeText(d.size)}
              {d.status === "ready" && ` · ${d.chunks} passages${d.pages ? ` · ${d.pages} pages` : ""}${d.contextual ? " · contextual index" : ""}`}
            </p>
            {d.error && <p className="text-xs text-danger">{d.error}</p>}
            <div className="flex gap-3 text-sm">
              {d.status === "ready" && (
                <button type="button" className="font-medium text-cyan hover:underline" onClick={() => ask(`Summarise the document "${d.title}".`)}>
                  Summarise
                </button>
              )}
              <a className="text-cyan underline" href={`${BACKEND_URL}/api/documents/${d.id}/download`}>
                Download
              </a>
              <button type="button" className="text-muted hover:text-cyan" onClick={() => void act(`/api/documents/${d.id}/reindex`, "POST")}>
                Reindex
              </button>
              <button
                type="button"
                className="text-muted hover:text-danger"
                onClick={() => window.confirm(`Remove "${d.title}" from the assistant's knowledge?`) && void act(`/api/documents/${d.id}`, "DELETE")}
              >
                Remove
              </button>
            </div>
          </div>
        ))}
      </section>

      {ready > 0 && (
        <section className="space-y-3">
          <h2 className="text-sm font-semibold text-muted">Ask about your documents</h2>
          <form
            className="flex gap-2"
            onSubmit={(e) => {
              e.preventDefault();
              if (query.trim()) ask(`Using my documents: ${query.trim()}`);
            }}
          >
            <input
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Ask about your documents…"
              className="min-w-0 flex-1 rounded-lg border border-line bg-obsidian px-3 py-2 text-sm outline-none focus:border-cyan"
            />
            <button type="submit" disabled={!query.trim()} className="rounded-lg bg-cyan px-4 py-2 text-sm font-medium text-obsidian disabled:opacity-40">
              Ask
            </button>
            <button type="button" disabled={searching || !query.trim()} onClick={() => void search()} className="rounded-lg border border-line px-3 py-2 text-sm hover:border-cyan disabled:opacity-40">
              {searching ? "Searching…" : "Find passages"}
            </button>
          </form>
          {passages?.length === 0 && <p className="text-sm text-muted">No relevant passages found.</p>}
          {passages?.map((p) => (
            <div key={p.n} className="rounded-xl border border-line bg-charcoal p-3 text-sm">
              <p className="mb-1 text-xs text-muted">
                <span className="font-mono text-cyan">[{p.n}]</span> {p.title}
                {p.where && ` · ${p.where}`}
              </p>
              <p className="line-clamp-6 whitespace-pre-wrap">{p.text}</p>
            </div>
          ))}
        </section>
      )}
    </main>
  );
}

export default function Documents() {
  return <AuthGate>{() => <DocumentsPage />}</AuthGate>;
}
