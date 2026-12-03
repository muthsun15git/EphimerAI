"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import AuthGate from "@/components/AuthGate";
import { ApiError, api } from "@/lib/api";

type Job = {
  id: string;
  args: { network?: string; text?: string };
  run_at: string;
  status: "scheduled" | "running" | "done" | "failed" | "missed" | "cancelled";
  error: string | null;
};

const errorText = (err: unknown) => (err instanceof ApiError ? err.message : "Request failed.");
const STATUS: Record<Job["status"], { text: string; cls: string }> = {
  scheduled: { text: "Waiting", cls: "border-amber/50 text-amber" },
  running: { text: "Publishing", cls: "border-cyan/50 text-cyan" },
  done: { text: "Published", cls: "border-ok/40 text-ok" },
  failed: { text: "Failed", cls: "border-danger/50 text-danger" },
  missed: { text: "Missed", cls: "border-danger/50 text-danger" },
  cancelled: { text: "Cancelled", cls: "border-line text-muted" },
};

function ScheduledPage() {
  const [jobs, setJobs] = useState<Job[]>();
  const [message, setMessage] = useState<string>();
  const load = useCallback(() => {
    api<{ jobs: Job[] }>("/api/scheduled")
      .then((r) => setJobs(r.jobs))
      .catch((e) => setMessage(errorText(e)));
  }, []);
  useEffect(() => {
    load();
    const timer = setInterval(load, 10_000);
    return () => clearInterval(timer);
  }, [load]);

  const cancel = async (id: string) => {
    setMessage(undefined);
    try {
      await api(`/api/scheduled/${id}`, { method: "DELETE" });
    } catch (e) {
      setMessage(errorText(e));
    }
    load();
  };

  return (
    <main className="mx-auto max-w-2xl space-y-5 px-4 py-6 pb-[calc(4rem+env(safe-area-inset-bottom))]">
      <header>
        <Link href="/" className="font-mono text-sm text-muted hover:text-cyan">
          ← Back to assistant
        </Link>
      </header>
      <div>
        <h1 className="text-2xl font-semibold">Scheduled</h1>
        <p className="text-sm text-muted">Posts you approved to go out later. Ask me, for example, “post this to LinkedIn tomorrow at 9”.</p>
      </div>
      {message && <p className="rounded-lg border border-danger/50 p-2 text-sm text-danger">{message}</p>}
      <ul className="space-y-2">
        {(jobs ?? []).map((j) => (
          <li key={j.id} className="space-y-1.5 rounded-xl border border-line bg-charcoal p-3">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-medium capitalize">{j.args.network}</span>
              <span className={`rounded-full border px-2 py-0.5 font-mono text-[10px] uppercase ${STATUS[j.status].cls}`}>{STATUS[j.status].text}</span>
              <span className="ml-auto text-xs text-muted">{new Date(j.run_at).toLocaleString()}</span>
            </div>
            <p className="text-sm whitespace-pre-wrap">{j.args.text}</p>
            {j.error && <p className="text-xs text-danger">{j.error}</p>}
            {j.status === "scheduled" && (
              <button type="button" onClick={() => void cancel(j.id)} className="rounded-lg border border-line px-3 py-1.5 text-sm hover:border-danger hover:text-danger">
                Cancel
              </button>
            )}
          </li>
        ))}
        {jobs?.length === 0 && <p className="text-sm text-muted">Nothing is scheduled.</p>}
      </ul>
    </main>
  );
}

export default function Page() {
  return <AuthGate>{() => <ScheduledPage />}</AuthGate>;
}
