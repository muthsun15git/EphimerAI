"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import AuthGate from "@/components/AuthGate";
import { ApiError, api, BACKEND_URL } from "@/lib/api";

type Rec = { id: string; title: string; mime: string; size: number; duration_s: number; has_audio: boolean; created_at: string; url: string };
type Listing = { recordings: Rec[]; max_mb: number; max_seconds: number; used_mb: number; quota_mb: number };

const errorText = (err: unknown) => (err instanceof ApiError ? err.message : "Request failed.");
const clock = (s: number) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;

function RecordingCard({ rec, onChange }: { rec: Rec; onChange: () => void }) {
  const [title, setTitle] = useState(rec.title);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();

  const rename = async () => {
    if (title.trim() === rec.title || !title.trim()) return setTitle(rec.title);
    try {
      await api(`/api/recordings/${rec.id}`, { method: "PATCH", body: JSON.stringify({ title }) });
      onChange();
    } catch (err) {
      setError(errorText(err));
    }
  };
  const remove = async () => {
    if (!window.confirm(`Delete "${rec.title}"? This can't be undone.`)) return;
    setBusy(true);
    try {
      await api(`/api/recordings/${rec.id}`, { method: "DELETE" });
      onChange();
    } catch (err) {
      setError(errorText(err));
      setBusy(false);
    }
  };

  return (
    <article className="space-y-2 rounded-xl border border-line bg-charcoal p-3">
      <video src={`${BACKEND_URL}${rec.url}`} controls playsInline preload="metadata" className="aspect-video w-full rounded-lg bg-black" />
      <input
        value={title}
        onChange={(e) => setTitle(e.target.value)}
        onBlur={() => void rename()}
        onKeyDown={(e) => e.key === "Enter" && (e.target as HTMLInputElement).blur()}
        maxLength={200}
        aria-label="Recording name"
        className="w-full rounded-md border border-transparent bg-transparent px-1 py-0.5 font-medium outline-none hover:border-line focus:border-cyan"
      />
      <p className="text-xs text-muted">
        {new Date(rec.created_at).toLocaleString()} · {clock(rec.duration_s)} · {(rec.size / 1048576).toFixed(1)} MB{rec.has_audio ? "" : " · no sound"}
      </p>
      {error && <p className="text-xs text-danger">{error}</p>}
      <div className="flex gap-4 text-sm">
        <a className="text-cyan underline" href={`${BACKEND_URL}${rec.url}?download=true`}>
          Download
        </a>
        <button type="button" disabled={busy} onClick={() => void remove()} className="text-muted hover:text-danger disabled:opacity-40">
          Delete
        </button>
      </div>
    </article>
  );
}

function RecordingsPage() {
  const [data, setData] = useState<Listing>();
  const [error, setError] = useState<string>();
  const load = useCallback(() => api<Listing>("/api/recordings").then(setData).catch((e) => setError(errorText(e))), []);
  useEffect(() => {
    void load();
  }, [load]);

  return (
    <main className="mx-auto max-w-3xl space-y-6 px-4 py-6 pb-[calc(4rem+env(safe-area-inset-bottom))]">
      <header className="flex items-center justify-between">
        <Link href="/" className="font-mono text-sm text-muted hover:text-cyan">
          ← Back to assistant
        </Link>
      </header>
      <div>
        <h1 className="text-2xl font-semibold">Recordings</h1>
        <p className="text-sm text-muted">Video clips you recorded with the camera. Only you can see them.</p>
        {data && (
          <p className="mt-1 font-mono text-[11px] text-muted">
            {data.used_mb} MB of {data.quota_mb} MB used · up to {data.max_mb} MB per clip
          </p>
        )}
      </div>
      {error && <p className="rounded-lg border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-danger">{error}</p>}
      {data?.recordings.length === 0 && (
        <p className="rounded-xl border border-line bg-charcoal p-4 text-sm text-muted">
          Nothing here yet. Open the camera on the main screen and tap the red button to record, then press Save.
        </p>
      )}
      <div className="grid gap-4 sm:grid-cols-2">
        {data?.recordings.map((r) => <RecordingCard key={r.id} rec={r} onChange={load} />)}
      </div>
    </main>
  );
}

export default function Recordings() {
  return <AuthGate>{() => <RecordingsPage />}</AuthGate>;
}
